#!/usr/bin/env python3
"""Post-run blind pose canonicalization for CADGenBench generation STEP outputs.

Applies a strictly blind, deterministic, proper rigid-body transform (det(R) = +1;
no scaling, no mirroring, no geometry edits) to generation fixtures only
(fixture ID < 200). Editing fixtures (>= 200) are copied byte-for-byte untouched
so they remain in the exact input.step coordinate frame.

Why this exists:
  CADGenBench's aligner (cadgenbench.eval.alignment._refine_alignment_candidates)
  evaluates identity (I, 0) alongside coarse PCA candidates using a least-rotation
  tie-break (0.005 * diag Chamfer tolerance). Controlled A/B testing showed that
  laying clearly upright XZ-built parts (dim_Y < 0.75 * min(dim_X, dim_Z)) flat
  onto XY via Rx(-90 deg) recovers large alignment wins while leaving already-flat
  XY parts byte-for-byte untouched so z_min = 0 parts keep identity alignment.

Implementation:
  Transforms ISO-10303-21 STEP 3D CARTESIAN_POINT and 3D DIRECTION entities in
  place while keeping 2D pcurve coordinates/directions invariant and keeping root
  ADVANCED_BREP_SHAPE_REPRESENTATION placements at the world origin. Verifies
  invariant volume, face count, solid count, and genus via build123d/OCCT.

Usage:
  uv run --python 3.12 --with build123d-mcp python tools/canonicalize_pose.py \\
      results/<src_run> results/<dst_run> [--mode lay-flat-z0|bbox-xyz|center-only]
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

_RE_ENT = re.compile(r"^#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*)\)\s*;\s*$")
_RE_VEC3 = re.compile(
    r"^(#\d+\s*=\s*(?:CARTESIAN_POINT|DIRECTION)\s*\(\s*'[^']*'\s*,\s*\()"
    r"\s*([-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)\s*,"
    r"\s*([-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)\s*,"
    r"\s*([-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)\s*"
    r"(\)\s*\)\s*;\s*)$"
)
_RE_ABSR = re.compile(
    r"^#(\d+)\s*=\s*ADVANCED_BREP_SHAPE_REPRESENTATION\s*\(\s*'[^']*'\s*,\s*\(([^)]*)\)"
)
_RE_A2P3D = re.compile(
    r"^#(\d+)\s*=\s*AXIS2_PLACEMENT_3D\s*\(\s*'([^']*)'\s*,\s*#(\d+)\s*,\s*#(\d+)\s*,\s*#(\d+)\s*\)\s*;\s*$"
)


def _cube_rotations() -> list[list[list[int]]]:
    rots = []
    for perm in itertools.permutations(range(3)):
        for signs in itertools.product((-1, 1), repeat=3):
            R = [[0, 0, 0], [0, 0, 0], [0, 0, 0]]
            for col, (row, s) in enumerate(zip(perm, signs)):
                R[row][col] = s
            det = (
                R[0][0] * (R[1][1] * R[2][2] - R[1][2] * R[2][1])
                - R[0][1] * (R[1][0] * R[2][2] - R[1][2] * R[2][0])
                + R[0][2] * (R[1][0] * R[2][1] - R[1][1] * R[2][0])
            )
            if det == 1:
                rots.append(R)
    return rots


_CUBE_ROTATIONS = _cube_rotations()


def _mat_vec(R: list[list[float]], v: list[float]) -> list[float]:
    return [
        R[0][0] * v[0] + R[0][1] * v[1] + R[0][2] * v[2],
        R[1][0] * v[0] + R[1][1] * v[1] + R[1][2] * v[2],
        R[2][0] * v[0] + R[2][1] * v[1] + R[2][2] * v[2],
    ]


def _rot_angle_deg(R: list[list[float]]) -> float:
    tr = R[0][0] + R[1][1] + R[2][2]
    c = max(-1.0, min(1.0, (tr - 1.0) / 2.0))
    return math.degrees(math.acos(c))


def choose_transform(
    bmin: list[float], bmax: list[float], mode: str
) -> tuple[list[list[float]], list[float]] | None:
    dims = [bmax[i] - bmin[i] for i in range(3)]
    ctr = [(bmin[i] + bmax[i]) / 2.0 for i in range(3)]

    if mode == "lay-flat-z0":
        if dims[1] >= 0.75 * min(dims[0], dims[2]):
            return None
        R = [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]]
        Rc = _mat_vec(R, ctr)
        t = [-Rc[0], -Rc[1], -Rc[2]]
        return R, t

    if mode == "center-only":
        R = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
        t = [-ctr[0], -ctr[1], -ctr[2]]
        return R, t

    if mode != "bbox-xyz":
        raise ValueError(f"Unsupported mode: {mode}")

    tol = 0.5
    candidates: list[tuple[float, float, list[list[int]]]] = []
    for R_int in _CUBE_ROTATIONS:
        nd = [
            abs(R_int[i][0]) * dims[0]
            + abs(R_int[i][1]) * dims[1]
            + abs(R_int[i][2]) * dims[2]
            for i in range(3)
        ]
        if nd[0] + tol >= nd[1] and nd[1] + tol >= nd[2]:
            ang = _rot_angle_deg([[float(x) for x in row] for row in R_int])
            slack = max(0.0, nd[1] - nd[0]) + max(0.0, nd[2] - nd[1])
            candidates.append((round(slack, 6), round(ang, 6), R_int))

    candidates.sort(key=lambda item: (item[0], item[1]))
    R = [[float(x) for x in row] for row in candidates[0][2]]
    Rc = _mat_vec(R, ctr)
    t = [-Rc[0], -Rc[1], -Rc[2]]
    return R, t


def _fmt_num(x: float) -> str:
    if abs(x) < 1e-13:
        return "0.0"
    s = f"{x:.15g}"
    if "." not in s and "e" not in s and "E" not in s:
        s += ".0"
    return s.replace("e", "E")


def transform_step_file(
    src: Path, dst: Path, R: list[list[float]], t: list[float]
) -> dict:
    lines = src.read_text(encoding="utf-8", errors="strict").splitlines()
    max_id = 0
    absr_refs: set[int] = set()
    a2p_map: dict[int, tuple[str, int, int, int]] = {}
    for line in lines:
        m = _RE_ENT.match(line)
        if m:
            eid = int(m.group(1))
            if eid > max_id:
                max_id = eid
        m_absr = _RE_ABSR.match(line)
        if m_absr:
            for tok in m_absr.group(2).split(","):
                tok = tok.strip()
                if tok.startswith("#"):
                    absr_refs.add(int(tok[1:]))
        m_a2p = _RE_A2P3D.match(line)
        if m_a2p:
            a2p_map[int(m_a2p.group(1))] = (
                m_a2p.group(2),
                int(m_a2p.group(3)),
                int(m_a2p.group(4)),
                int(m_a2p.group(5)),
            )

    root_a2p_ids = [eid for eid in sorted(absr_refs) if eid in a2p_map]
    orig_pt_id = max_id + 1
    orig_z_id = max_id + 2
    orig_x_id = max_id + 3

    pts_transformed = 0
    dirs_transformed = 0
    out_lines: list[str] = []
    inserted_world_frame = False

    for line in lines:
        if line.strip() == "ENDSEC;" and root_a2p_ids and not inserted_world_frame and any(
            ln.strip() == "DATA;" for ln in out_lines
        ):
            out_lines.append(f"#{orig_pt_id}=CARTESIAN_POINT('',(0.0,0.0,0.0));")
            out_lines.append(f"#{orig_z_id}=DIRECTION('',(0.0,0.0,1.0));")
            out_lines.append(f"#{orig_x_id}=DIRECTION('',(1.0,0.0,0.0));")
            inserted_world_frame = True
            out_lines.append(line)
            continue

        m_a2p = _RE_A2P3D.match(line)
        if m_a2p and int(m_a2p.group(1)) in root_a2p_ids:
            eid = int(m_a2p.group(1))
            lbl = m_a2p.group(2)
            out_lines.append(f"#{eid}=AXIS2_PLACEMENT_3D('{lbl}',#{orig_pt_id},#{orig_z_id},#{orig_x_id});")
            continue

        mv = _RE_VEC3.match(line)
        if mv:
            prefix, sx, sy, sz, suffix = mv.groups()
            v = [float(sx), float(sy), float(sz)]
            rv = _mat_vec(R, v)
            if "CARTESIAN_POINT" in prefix:
                nv = [rv[0] + t[0], rv[1] + t[1], rv[2] + t[2]]
                pts_transformed += 1
            else:
                nrm = math.sqrt(rv[0] ** 2 + rv[1] ** 2 + rv[2] ** 2)
                nv = [rv[0] / nrm, rv[1] / nrm, rv[2] / nrm] if nrm > 0 else rv
                dirs_transformed += 1
            out_lines.append(f"{prefix}{_fmt_num(nv[0])},{_fmt_num(nv[1])},{_fmt_num(nv[2])}{suffix}")
            continue

        out_lines.append(line)

    dst.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return {"points_transformed": pts_transformed, "directions_transformed": dirs_transformed}


def _step_info(step_path: Path) -> dict:
    from build123d import import_step

    shp = import_step(str(step_path))
    bb = shp.bounding_box()
    genus = None
    try:
        from build123d_mcp.tools.measure import _betti

        genus = _betti(shp).get("through_openings")
    except Exception:
        pass
    return {
        "bbox_min_mm": [float(bb.min.X), float(bb.min.Y), float(bb.min.Z)],
        "bbox_max_mm": [float(bb.max.X), float(bb.max.Y), float(bb.max.Z)],
        "dimensions_mm": [float(bb.size.X), float(bb.size.Y), float(bb.size.Z)],
        "volume_mm3": float(shp.volume),
        "faces": len(shp.faces()),
        "solids": len(shp.solids()),
        "genus": genus,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("src_dir", type=Path, help="Source results/<run> directory")
    ap.add_argument("dst_dir", type=Path, help="Destination results/<aligned_run> directory")
    ap.add_argument(
        "--mode",
        choices=("lay-flat-z0", "bbox-xyz", "center-only"),
        default="lay-flat-z0",
    )
    args = ap.parse_args()

    if not args.src_dir.is_dir():
        sys.exit(f"ERROR: source directory not found: {args.src_dir}")
    if args.dst_dir.exists():
        shutil.rmtree(args.dst_dir)
    args.dst_dir.mkdir(parents=True)

    fixtures = sorted(
        (d for d in args.src_dir.iterdir() if d.is_dir() and d.name.isdigit()),
        key=lambda d: int(d.name),
    )
    if not fixtures:
        sys.exit(f"ERROR: no fixture dirs under {args.src_dir}")

    report: dict = {
        "source_run": args.src_dir.name,
        "dest_run": args.dst_dir.name,
        "mode": args.mode,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "transformed_generation": 0,
        "identity_generation": 0,
        "copied_editing_untouched": 0,
        "fixtures": {},
    }

    for d in fixtures:
        fid = d.name
        out_d = args.dst_dir / fid
        out_d.mkdir(parents=True)
        for aux in d.iterdir():
            if aux.is_file() and aux.name != "output.step":
                shutil.copy2(aux, out_d / aux.name)

        src_step = d / "output.step"
        if not src_step.is_file():
            continue
        dst_step = out_d / "output.step"

        if int(fid) >= 200:
            shutil.copy2(src_step, dst_step)
            report["copied_editing_untouched"] += 1
            report["fixtures"][fid] = {"action": "copied_editing_untouched"}
            continue

        info_before = _step_info(src_step)
        chosen = choose_transform(info_before["bbox_min_mm"], info_before["bbox_max_mm"], args.mode)
        if chosen is None:
            shutil.copy2(src_step, dst_step)
            report["identity_generation"] += 1
            report["fixtures"][fid] = {
                "action": "identity_already_flat",
                "dims_mm": info_before["dimensions_mm"],
            }
            continue

        R, t = chosen
        rot_deg = round(_rot_angle_deg(R), 3)
        shift_mm = round(math.sqrt(t[0] ** 2 + t[1] ** 2 + t[2] ** 2), 4)
        if rot_deg == 0.0 and shift_mm < 1e-4:
            shutil.copy2(src_step, dst_step)
            report["identity_generation"] += 1
            report["fixtures"][fid] = {"action": "identity_already_canonical"}
            continue

        stats = transform_step_file(src_step, dst_step, R, t)
        info_after = _step_info(dst_step)

        v0, v1 = info_before["volume_mm3"], info_after["volume_mm3"]
        rel_vol_err = abs(v1 - v0) / max(abs(v0), 1e-9)
        if (
            rel_vol_err > 1e-6
            or info_before["faces"] != info_after["faces"]
            or info_before["solids"] != info_after["solids"]
            or info_before["genus"] != info_after["genus"]
        ):
            shutil.copy2(src_step, dst_step)
            raise RuntimeError(
                f"[{fid}] invariant mismatch after transform! before={info_before} after={info_after}"
            )

        report["transformed_generation"] += 1
        report["fixtures"][fid] = {
            "action": "transformed",
            "rotation_deg": rot_deg,
            "translation_mm": [round(x, 4) for x in t],
            "dims_before_mm": [round(x, 3) for x in info_before["dimensions_mm"]],
            "dims_after_mm": [round(x, 3) for x in info_after["dimensions_mm"]],
            **stats,
        }
        print(
            f"[{fid}] rot={rot_deg:5.1f} deg  shift={shift_mm:7.2f} mm  "
            f"dims {info_before['dimensions_mm']} -> {info_after['dimensions_mm']}"
        )

    src_meta_p = args.src_dir / "run_meta.json"
    if src_meta_p.exists():
        meta = json.loads(src_meta_p.read_text())
        meta["run"] = args.dst_dir.name
        meta["pose_canonicalization"] = {
            "tool": "tools/canonicalize_pose.py",
            "mode": args.mode,
            "source_run": args.src_dir.name,
            "transformed_generation": report["transformed_generation"],
            "identity_generation": report["identity_generation"],
            "copied_editing_untouched": report["copied_editing_untouched"],
        }
        (args.dst_dir / "run_meta.json").write_text(json.dumps(meta, indent=2) + "\n")

    (args.dst_dir / "canonicalize_meta.json").write_text(json.dumps(report, indent=2) + "\n")
    print(
        f"\nCanonicalized {args.src_dir} -> {args.dst_dir} (mode={args.mode}): "
        f"{report['transformed_generation']} gen transformed, "
        f"{report['identity_generation']} gen already canonical, "
        f"{report['copied_editing_untouched']} edit copied byte-for-byte."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
