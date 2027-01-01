#!/usr/bin/env python3
"""Blind 2- or 3-candidate reviewer, disagreement scanner, and tie-breaker for cadgenbench-build123d.

Workflow (2 + 1 adaptive tie-break):
  1. Run two independent sweeps (run_a, run_b) and validate both with package_submission.py
     so results/<run>/manifest.json records exact CADGenBench validity verdicts.
  2. Scan material disagreements locally (0 LLM tokens):
       uv run --python 3.12 --with build123d-mcp python tools/blind_review.py \\
           splits/all.txt results/<run_a> results/<run_b> <out_run> \\
           --list-disagreements splits/disagree.txt
  3. Run a 3rd sweep only on splits/disagree.txt (~15-20 fixtures) and validate it with
     package_submission.py.
  4. Run the blind 3-way reviewer:
       uv run --python 3.12 --with build123d-mcp python tools/blind_review.py \\
           splits/all.txt results/<run_a> results/<run_b> <out_run> \\
           --tiebreak-run results/<run_c> --reviewer-model gpt-6.3-astra:xhigh
"""

from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
import package_submission as ps  # noqa: E402


def _load_validity_manifest(run_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Load per-fixture post-hoc validity gate results from results/<run>/manifest.json."""
    if run_dir is None:
        return {}
    mpath = run_dir / "manifest.json"
    if not mpath.is_file():
        return {}
    try:
        data = json.loads(mpath.read_text())
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for fid, entry in (data.get("fixtures") or {}).items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("proxy_status")
        if status in ("PASS", "FAIL", "ERROR"):
            out[str(fid)] = {
                "valid": {"PASS": True, "FAIL": False}.get(status),
                "status": status,
                "error": entry.get("error"),
                "reasons": list(entry.get("proxy_reasons") or []),
                "engine": entry.get("proxy_gate_engine"),
            }
    return out


def validity_check_crashes(fids: list[str], run_dirs: list[Path | None]) -> list[str]:
    """Candidates whose validity check crashed, which says nothing about the part itself."""
    return [
        f"{run_dir.name}/{fid}: {entry.get('error')}"
        for run_dir in run_dirs
        if run_dir is not None
        for fid, entry in _load_validity_manifest(run_dir).items()
        if fid in fids and entry["status"] == "ERROR"
    ]


def extract_session_trace(work_stream: Path) -> str | None:
    """Extract executed build123d Python blocks from a Claude, Codex, or Agy stream.jsonl."""
    if not work_stream.is_file():
        return None
    blocks: list[str] = []
    try:
        for raw_line in work_stream.read_text(errors="replace").splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
            # Claude stream-json tool_use blocks
            msg = ev.get("message")
            if isinstance(msg, dict):
                for item in msg.get("content") or []:
                    if not isinstance(item, dict) or item.get("type") != "tool_use":
                        continue
                    name = str(item.get("name") or "")
                    inp = item.get("input") or {}
                    if name.endswith("execute") and isinstance(inp.get("code"), str):
                        blocks.append(inp["code"].strip())
            # Codex JSONL function_call / mcp_tool_call items
            item = ev.get("item")
            if isinstance(item, dict):
                tname = str(item.get("tool") or item.get("name") or "")
                args = item.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                if tname.endswith("execute") and isinstance(args, dict) and isinstance(args.get("code"), str):
                    blocks.append(args["code"].strip())
            # Agy step_update tool blocks
            su = ev.get("step_update")
            if isinstance(su, dict):
                ti = su.get("tool_info") or {}
                params = ti.get("parameters") or {}
                tname = str(su.get("tool_name") or ti.get("name") or params.get("ToolName") or "")
                if tname.endswith("execute"):
                    code = params.get("code")
                    if not code and isinstance(params.get("Arguments"), str):
                        try:
                            code = json.loads(params["Arguments"]).get("code")
                        except ValueError:
                            code = None
                    if isinstance(code, str):
                        blocks.append(code.strip())
    except Exception:
        return None
    if not blocks:
        return None
    out = ["# Extracted execute() trace (read-only candidate evidence)"]
    for idx, b in enumerate(blocks, 1):
        out.append(f"\n# --- block {idx} ---\n{b}")
    return "\n".join(out) + "\n"


def _step_basic_info(step_path: Path) -> dict[str, Any]:
    """Measure STEP geometry directly with build123d + build123d-mcp."""
    from build123d import import_step

    shp = import_step(str(step_path))
    bb = shp.bounding_box()
    betti: dict[str, Any] = {}
    try:
        from build123d_mcp.tools.measure import _betti

        betti = _betti(shp)
    except Exception:
        pass
    solids = betti.get("solids")
    if solids is None:
        try:
            solids = len(shp.solids())
        except Exception:
            solids = 0
    genus = betti.get("through_openings")
    voids = betti.get("voids")
    return {
        "present": True,
        "dimensions_mm": [round(float(bb.size.X), 4), round(float(bb.size.Y), 4), round(float(bb.size.Z), 4)],
        "bbox_min_mm": [round(float(bb.min.X), 4), round(float(bb.min.Y), 4), round(float(bb.min.Z), 4)],
        "bbox_max_mm": [round(float(bb.max.X), 4), round(float(bb.max.Y), 4), round(float(bb.max.Z), 4)],
        "volume_mm3": round(float(shp.volume), 4),
        "area_mm2": round(float(shp.area), 4),
        "faces": len(shp.faces()),
        "solids": solids,
        "topology": {
            "genus": genus,
            "through_openings": genus,
            "voids": voids,
        },
    }


def _candidate_quality_key(cinfo: dict, step_path: Path, is_edit: bool) -> tuple:
    """Lower tuple is better when tie-breaking two geometrically identical candidates."""
    gate = cinfo.get("gate") or {}
    warn_cnt = len(gate.get("warnings") or [])
    pose_pen = 0
    if not is_edit:
        bmin = cinfo.get("bbox_min_mm")
        dims = cinfo.get("dimensions_mm")
        if isinstance(bmin, list) and len(bmin) == 3 and abs(float(bmin[2])) > 0.05:
            pose_pen += 2
        if isinstance(dims, list) and len(dims) == 3:
            dx, dy, dz = float(dims[0]), float(dims[1]), float(dims[2])
            if dy < 0.75 * min(dx, dz):
                pose_pen += 1
    faces = int(cinfo.get("faces") or 10**9)
    sz = step_path.stat().st_size if step_path.exists() else 10**12
    return (warn_cnt, pose_pen, faces, sz)


def _is_candidate_clean(c: dict) -> bool:
    if not c.get("present") or (c.get("solids") or 0) < 1:
        return False
    if c.get("cgb_valid") is False:
        return False
    gate = c.get("gate")
    if isinstance(gate, dict) and gate.get("passes_gate") is False:
        return False
    return True


def fix_allowed(bundle: dict, slot_map: dict[str, str]) -> bool:
    """A reviewer rebuild is allowed only when every candidate is missing or fails validity."""
    cands = bundle.get("candidates") or {}
    return not any(_is_candidate_clean(cands.get(f"cand_{s.lower()}") or {}) for s in slot_map)


def check_single_valid_fast_pick(
    bundle: dict,
    slot_map: dict[str, str],
) -> tuple[str, str] | None:
    """Auto-pick when at least one candidate failed validity and ONLY ONE candidate is valid."""
    cands = bundle.get("candidates") or {}
    present_slots = [
        (letter, f"cand_{letter.lower()}")
        for letter in ("A", "B", "C")
        if letter in slot_map and (cands.get(f"cand_{letter.lower()}") or {}).get("present")
    ]
    if len(present_slots) < 2:
        return None
    clean_slots = [(letter, label) for letter, label in present_slots if _is_candidate_clean(cands[label])]
    invalid_slots = [
        (letter, label) for letter, label in present_slots if not _is_candidate_clean(cands[label])
    ]
    if len(clean_slots) == 1 and len(invalid_slots) >= 1:
        win_letter, _win_label = clean_slots[0]
        failed_desc = ", ".join(f"Candidate {lt}" for lt, _ in invalid_slots)
        return (
            f"PICK_{win_letter}",
            f"Single-valid rescue: {failed_desc} failed validity/gate checks while "
            f"Candidate {win_letter} passed cleanly.",
        )
    return None


def check_unanimous_fast_pick(
    bundle: dict,
    step_a: Path,
    step_b: Path,
) -> tuple[str, str] | None:
    """Return ('PICK_A'|'PICK_B', reason) when all editing candidates are identical and clean.

    Restricted strictly to editing tasks (where input.step anchors coordinate frame and handedness);
    generation tasks always run visual LLM review against input.png to catch shared chirality flips.
    """
    if bundle.get("task_type") != "editing":
        return None
    cands = bundle.get("candidates") or {}
    ca = cands.get("cand_a") or {}
    cb = cands.get("cand_b") or {}
    cc = cands.get("cand_c") or {}
    if not (_is_candidate_clean(ca) and _is_candidate_clean(cb)):
        return None
    if cc.get("present") and not _is_candidate_clean(cc):
        return None
    ab = bundle.get("diff_a_vs_b") or {}
    if ab.get("unchanged") is not True:
        return None
    if cc.get("present"):
        ac = bundle.get("diff_a_vs_c") or {}
        if ac.get("unchanged") is not True:
            return None
    da = ca.get("diff_from_input") or {}
    if da.get("unchanged") is not False:
        return None

    ka = _candidate_quality_key(ca, step_a, True)
    kb = _candidate_quality_key(cb, step_b, True)
    pick = "PICK_A" if ka <= kb else "PICK_B"
    reason = (
        f"Unanimous editing fast-path: candidates are geometrically identical "
        f"(diff_step unchanged=true, clean validity gate, non-noop edit). Selected {pick} "
        f"by deterministic tie-break (A={ka}, B={kb})."
    )
    return pick, reason


def classify_disagreement(
    info_a: dict,
    info_b: dict,
    diff_ab: dict | None = None,
    *,
    vol_pct_thresh: float = 0.5,
    bbox_mm_thresh: float = 0.5,
) -> tuple[bool, list[str]]:
    """Return (is_material_disagreement, reasons) between two candidate STEP infos + optional diff."""
    if isinstance(diff_ab, dict) and diff_ab.get("unchanged") is True:
        return False, []
    reasons: list[str] = []
    sol_a, sol_b = info_a.get("solids"), info_b.get("solids")
    if sol_a != sol_b or (sol_a or 0) != 1:
        reasons.append(f"solids({sol_a} vs {sol_b})")
    gen_a = (info_a.get("topology") or {}).get("genus")
    gen_b = (info_b.get("topology") or {}).get("genus")
    if gen_a is not None and gen_b is not None and gen_a != gen_b:
        reasons.append(f"genus({gen_a} vs {gen_b})")
    va = float(info_a.get("volume_mm3") or 0.0)
    vb = float(info_b.get("volume_mm3") or 0.0)
    if max(va, vb) > 0:
        vpct = abs(vb - va) / max(va, vb) * 100.0
        if vpct > vol_pct_thresh:
            reasons.append(f"vol({vpct:.2f}%)")
    da = info_a.get("dimensions_mm")
    db = info_b.get("dimensions_mm")
    if isinstance(da, list) and isinstance(db, list) and len(da) == 3 and len(db) == 3:
        max_dim_diff = max(abs(x - y) for x, y in zip(sorted(da), sorted(db)))
        if max_dim_diff > bbox_mm_thresh:
            reasons.append(f"dims({max_dim_diff:.2f}mm)")
    if not reasons and isinstance(diff_ab, dict) and diff_ab.get("unchanged") is False:
        reasons.append("diff_step_changed")
    return bool(reasons), reasons


def compute_tiebreak_consensus(
    bundle: dict,
    *,
    vol_pct_thresh: float = 0.25,
    bbox_mm_thresh: float = 0.5,
) -> dict[str, Any] | None:
    """Summarize 2-of-3 geometric agreement among clean (A, B, C) candidates for the reviewer."""
    cands = bundle.get("candidates") or {}
    cc = cands.get("cand_c") or {}
    if not cc.get("present"):
        return None
    clean = {
        k: cands[k]
        for k in ("cand_a", "cand_b", "cand_c")
        if k in cands and _is_candidate_clean(cands[k])
    }
    pairs = (
        ("cand_a", "cand_b", "A_and_B"),
        ("cand_a", "cand_c", "A_and_C"),
        ("cand_b", "cand_c", "B_and_C"),
    )
    close_pairs: list[str] = []
    pair_metrics: dict[str, dict[str, Any]] = {}
    for k1, k2, tag in pairs:
        if k1 not in clean or k2 not in clean:
            continue
        c1, c2 = clean[k1], clean[k2]
        v1 = float(c1.get("volume_mm3") or 0.0)
        v2 = float(c2.get("volume_mm3") or 0.0)
        if max(v1, v2) <= 0:
            continue
        vpct = abs(v1 - v2) / max(v1, v2) * 100.0
        g1 = (c1.get("topology") or {}).get("genus")
        g2 = (c2.get("topology") or {}).get("genus")
        d1 = c1.get("dimensions_mm")
        d2 = c2.get("dimensions_mm")
        max_dd = (
            max(abs(x - y) for x, y in zip(sorted(d1), sorted(d2)))
            if isinstance(d1, list) and isinstance(d2, list) and len(d1) == 3 and len(d2) == 3
            else 999.0
        )
        pair_metrics[tag] = {
            "vol_diff_pct": round(vpct, 4),
            "max_dim_diff_mm": round(max_dd, 4),
            "same_genus": (g1 == g2),
        }
        if vpct <= vol_pct_thresh and max_dd <= bbox_mm_thresh and g1 == g2:
            close_pairs.append(tag)

    majority = close_pairs[0] if len(close_pairs) == 1 else None
    summary: dict[str, Any] = {
        "clean_candidates": sorted(clean.keys()),
        "close_pairs": close_pairs,
        "majority_pair": majority,
        "pair_metrics": pair_metrics,
    }
    bundle["tiebreak_consensus"] = summary
    return summary


def _compact_diff_step_json(raw: str | dict, png_out: Path | None = None) -> dict[str, Any]:
    """Normalize build123d-mcp diff_step output to a compact summary dict."""
    if isinstance(raw, dict):
        if png_out is not None and isinstance(raw.get("png"), (bytes, bytearray)):
            png_out.write_bytes(raw["png"])
        text = raw.get("report", "{}")
    else:
        text = raw
    try:
        data = json.loads(text)
    except Exception as exc:
        return {"error": f"unparseable diff_step JSON: {exc}"}
    if "error" in data:
        return data
    summary = data.get("summary")
    if not isinstance(summary, dict):
        old_m = (data.get("measures") or {}).get("old") or {}
        new_m = (data.get("measures") or {}).get("new") or {}
        ov, nv = float(old_m.get("volume", 0.0)), float(new_m.get("volume", 0.0))
        dvol = nv - ov
        unclaimed = data.get("unclaimed_face_changes") or {}
        unchanged = (
            int(data.get("feature_changes_count") or 0) == 0
            and int(data.get("planar_deltas_count") or 0) == 0
            and int(data.get("feature_boundary_changes_count") or 0) == 0
            and int(unclaimed.get("modified_count") or 0) == 0
            and int(unclaimed.get("removed_count") or 0) == 0
            and int(unclaimed.get("added_count") or 0) == 0
            and abs(dvol) <= max(1e-3, abs(ov) * 1e-6)
        )
        summary = {
            "unchanged": unchanged,
            "delta_volume_mm3": round(dvol, 6),
            "delta_faces": int(new_m.get("faces", 0)) - int(old_m.get("faces", 0)),
        }
    return {
        "unchanged": bool(summary.get("unchanged")),
        "summary": summary,
        "feature_changes_count": data.get("feature_changes_count", 0),
        "features": (data.get("features") or [])[:8],
        "planar_deltas_count": data.get("planar_deltas_count", 0),
        "planar_deltas": (data.get("planar_deltas") or [])[:8],
        "unclaimed_face_changes": {
            k: (data.get("unclaimed_face_changes") or {}).get(k, 0)
            for k in ("modified_count", "removed_count", "added_count")
        },
    }


def _render_candidate_views(session: Any, obj_name: str, sheet_out: Path, bottom_out: Path) -> None:
    """Render 2x2 sheet + bottom PNGs via build123d-mcp (with automatic legacy 4-view fallback)."""
    from build123d_mcp.tools.render import render_view

    try:
        res = render_view(session, direction="sheet", objects=obj_name, format="png")
        if isinstance(res.get("png"), (bytes, bytearray)):
            sheet_out.write_bytes(res["png"])
    except ValueError:
        # Fallback for build123d-mcp versions prior to direction='sheet'
        from PIL import Image

        quad = Image.new("RGB", (1200, 900), (255, 255, 255))
        for dname, pos in (("top", (0, 0)), ("iso", (600, 0)), ("front", (0, 450)), ("right", (600, 450))):
            r = render_view(session, direction=dname, objects=obj_name, format="png")
            if isinstance(r.get("png"), (bytes, bytearray)):
                tile = Image.open(io.BytesIO(r["png"])).resize((600, 450))
                quad.paste(tile, pos)
        quad.save(sheet_out)

    try:
        bres = render_view(session, direction="bottom", objects=obj_name, format="png")
        if isinstance(bres.get("png"), (bytes, bytearray)):
            bottom_out.write_bytes(bres["png"])
    except Exception:
        pass


def precompute_review_bundle(fid: str, tmp_work: Path, is_edit: bool) -> dict[str, Any]:
    """Pre-compute geometry metrics, renders, surface stacks, and STEP diffs in one warm Session."""
    from build123d import import_step
    from build123d_mcp.session import Session
    from build123d_mcp.tools.diff_step import diff_step
    from build123d_mcp.tools.validate import _gate_report

    try:
        from build123d_mcp.tools.inspect_surfaces import inspect_surfaces_data
    except ImportError:
        inspect_surfaces_data = None

    sess = Session()
    task_type = "editing" if is_edit else "generation"
    bundle: dict[str, Any] = {"fixture": fid, "task_type": task_type, "candidates": {}}

    has_input_step = is_edit and (tmp_work / "input.step").is_file()
    if has_input_step:
        try:
            in_shp = import_step(str(tmp_work / "input.step"))
            sess.register_object("input_baseline", in_shp)
            bundle["input_info"] = _step_basic_info(tmp_work / "input.step")
        except Exception as exc:
            bundle["input_info"] = {"error": str(exc)}

    cand_labels = ["cand_a", "cand_b"]
    if (tmp_work / "cand_c" / "output.step").is_file():
        cand_labels.append("cand_c")

    for label in cand_labels:
        step = tmp_work / label / "output.step"
        if not step.is_file() or step.stat().st_size == 0:
            bundle["candidates"][label] = {"present": False}
            continue
        try:
            info = _step_basic_info(step)
            shp = import_step(str(step))
            sess.register_object(label, shp)
            gate = _gate_report(shp, exact=False, early_exit=True)
            info["gate"] = {
                "passes_gate": gate.get("passes_gate"),
                "brep_valid": gate.get("brep_valid"),
                "watertight_manifold": gate.get("watertight_manifold"),
                "reasons": gate.get("reasons", []),
                "warnings": gate.get("warnings", []),
            }
            if inspect_surfaces_data is not None:
                surf = inspect_surfaces_data(shp, kinds="curved", stacks=True, limit=16)
                info["top_curved_surfaces"] = [
                    {k: v for k, v in s.items() if k != "descriptor"}
                    for s in surf.get("surfaces", [])[:12]
                ]
                if surf.get("coaxial_stacks"):
                    info["coaxial_stacks"] = [
                        {
                            **{k: v for k, v in st.items() if k != "steps"},
                            "steps": [
                                {sk: sv for sk, sv in s.items() if sk != "descriptor"}
                                for s in st.get("steps", [])
                            ],
                        }
                        for st in surf["coaxial_stacks"][:6]
                    ]
            _render_candidate_views(
                sess,
                label,
                tmp_work / f"{label}_sheet.png",
                tmp_work / f"{label}_bottom.png",
            )
            bundle["candidates"][label] = info
        except Exception as exc:
            bundle["candidates"][label] = {
                "present": True,
                "cgb_valid": False,
                "measure_error": f"{type(exc).__name__}: {exc}",
                "gate": {"passes_gate": False, "reasons": [f"{type(exc).__name__}: {exc}"]},
            }

    if "cand_a" in sess.objects and "cand_b" in sess.objects:
        raw_ab = diff_step(sess, str(tmp_work / "cand_a/output.step"), str(tmp_work / "cand_b/output.step"), render=True)
        bundle["diff_a_vs_b"] = _compact_diff_step_json(raw_ab, png_out=tmp_work / "diff_a_vs_b.png")
    if "cand_a" in sess.objects and "cand_c" in sess.objects:
        raw_ac = diff_step(sess, str(tmp_work / "cand_a/output.step"), str(tmp_work / "cand_c/output.step"), render=False)
        bundle["diff_a_vs_c"] = _compact_diff_step_json(raw_ac)

    if has_input_step:
        ab_unchanged = bool((bundle.get("diff_a_vs_b") or {}).get("unchanged"))
        for label in cand_labels:
            step = tmp_work / label / "output.step"
            if label not in sess.objects or not step.is_file():
                continue
            if label == "cand_b" and ab_unchanged and (tmp_work / "cand_a_diff.png").is_file():
                shutil.copy2(tmp_work / "cand_a_diff.png", tmp_work / "cand_b_diff.png")
                bundle["candidates"][label]["diff_from_input"] = (
                    bundle["candidates"].get("cand_a", {}).get("diff_from_input")
                )
                continue
            raw_in = diff_step(sess, str(tmp_work / "input.step"), str(step), render=True)
            bundle["candidates"][label]["diff_from_input"] = _compact_diff_step_json(
                raw_in, png_out=tmp_work / f"{label}_diff.png"
            )

    return bundle


def list_disagreements(
    fids: list[str],
    run_a: Path,
    run_b: Path,
    out_file: Path,
    jobs: int = 4,
) -> int:
    """Scan A vs B locally (0 LLM tokens) and write material-disagreement fixture IDs."""
    from build123d_mcp.session import Session
    from build123d_mcp.tools.diff_step import diff_step

    val_a = _load_validity_manifest(run_a)
    val_b = _load_validity_manifest(run_b)
    if val_a or val_b:
        print(
            f"Loaded post-hoc validity manifests: run_a={len(val_a)} entries, run_b={len(val_b)} entries",
            flush=True,
        )

    def _one(fid: str) -> tuple[str, bool, list[str]]:
        pa = run_a / fid / "output.step"
        pb = run_b / fid / "output.step"
        if not (pa.is_file() and pb.is_file()):
            return fid, True, ["missing_output"]
        val_reasons: list[str] = []
        va_entry = val_a.get(fid)
        vb_entry = val_b.get(fid)
        if va_entry and not va_entry["valid"]:
            val_reasons.append(f"cgb_invalid(A:{va_entry['status']})")
        if vb_entry and not vb_entry["valid"]:
            val_reasons.append(f"cgb_invalid(B:{vb_entry['status']})")
        try:
            ia = _step_basic_info(pa)
            ib = _step_basic_info(pb)
        except Exception as exc:
            return fid, True, [*val_reasons, f"import_error({type(exc).__name__})"]

        diff_ab = None
        if int(fid) >= 200 and not val_reasons:
            try:
                sess = Session()
                diff_ab = _compact_diff_step_json(diff_step(sess, str(pa), str(pb), render=False))
            except Exception:
                diff_ab = None

        is_dis, reasons = classify_disagreement(ia, ib, diff_ab)
        all_reasons = val_reasons + reasons
        return fid, bool(all_reasons) or is_dis, all_reasons

    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        futs = {ex.submit(_one, fid): fid for fid in fids}
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            rows.append(res)
            if res[1]:
                print(f"  [DISAGREE] [{res[0]}] {', '.join(res[2])}", flush=True)
    rows.sort(key=lambda r: int(r[0]))
    dis = [r for r in rows if r[1]]
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text("\n".join(r[0] for r in dis) + ("\n" if dis else ""))
    print(
        f"Disagreement scan ({run_a.name} vs {run_b.name}): "
        f"{len(dis)}/{len(rows)} material disagreements -> {out_file}"
    )
    return 0


def order_fixtures_lpt(fids: list[str], run_a: Path, run_b: Path) -> list[str]:
    def weight(fid: str) -> tuple[int, int, int]:
        is_edit = 1 if int(fid) >= 200 else 0
        max_sz = 0
        for d in (run_a, run_b):
            p = d / fid / "output.step"
            if p.exists():
                max_sz = max(max_sz, p.stat().st_size)
        for in_p in (
            REPO_ROOT / ".fixture_cache" / fid / "input.step",
            REPO_ROOT / "work" / run_a.name / f"{fid}_in" / "input.step",
        ):
            if in_p.exists():
                max_sz = max(max_sz, in_p.stat().st_size)
        return (is_edit, max_sz, int(fid))

    return sorted(fids, key=weight, reverse=True)


def _find_agy() -> Path:
    p = shutil.which("agy")
    if p:
        return Path(p)
    raise RuntimeError("agy binary not found on PATH")


def _parse_agy_model(spec: str) -> tuple[str, str]:
    m = spec.removeprefix("agy/")
    eff = ""
    if ":" in m:
        base, eff = m.split(":", 1)
        m = f"{base}-{eff}"
    else:
        for suf in ("xhigh", "max", "high", "medium", "low"):
            if m.endswith(f"-{suf}"):
                eff = suf
                break
    return m, eff


def _find_codex() -> Path:
    p = shutil.which("codex")
    if p:
        return Path(p)
    raise RuntimeError("codex binary not found on PATH")


def _is_codex_model(spec: str) -> bool:
    return spec.startswith(("gpt-", "o3", "o4", "google/"))


def _find_claude() -> Path:
    p = shutil.which("claude")
    if p:
        return Path(p)
    home_p = Path.home() / ".local" / "bin" / "claude"
    if home_p.is_file() and os.access(home_p, os.X_OK):
        return home_p
    raise RuntimeError("claude binary not found on PATH or ~/.local/bin/claude")


def _stage_candidate_dir(src_run: Path, fid: str, dst_cdir: Path) -> None:
    dst_cdir.mkdir(parents=True, exist_ok=True)
    src_dir = src_run / fid
    if (src_dir / "output.step").is_file():
        shutil.copy2(src_dir / "output.step", dst_cdir / "output.step")
    if (src_dir / "model.py").is_file():
        shutil.copy2(src_dir / "model.py", dst_cdir / "model.py")
    else:
        stream = REPO_ROOT / "work" / src_run.name / f"{fid}_run" / "stream.jsonl"
        trace = extract_session_trace(stream)
        if trace:
            (dst_cdir / "session_trace.py").write_text(trace)


def _persist_fast_decision(
    fid: str,
    dec_code: str,
    reason: str,
    fast_tag: str,
    slot_map: dict[str, str],
    tmp_work: Path,
    res_dir: Path,
    log_dir: Path,
    real_work: Path,
) -> dict[str, Any]:
    slot_letter = dec_code.removeprefix("PICK_")
    chosen_slot = f"cand_{slot_letter.lower()}"
    chosen_source = slot_map[slot_letter]
    shutil.copy2(tmp_work / chosen_slot / "output.step", tmp_work / "output.step")
    for pyf in ("model.py", "session_trace.py"):
        if (tmp_work / chosen_slot / pyf).is_file():
            shutil.copy2(tmp_work / chosen_slot / pyf, tmp_work / pyf)

    decision: dict[str, Any] = {
        "decision": dec_code,
        "reason": reason,
        "flaws_a": [],
        "flaws_b": [],
        "fast_path": fast_tag,
        "slot_map": slot_map,
        "chosen_source": chosen_source,
        "reviewer_exit": 0,
    }
    (log_dir / f"{fid}.log").write_text(
        f"[00:00] {fast_tag} decision={dec_code} chosen_source={chosen_source}\n"
        f"[00:00] {reason}\n"
    )
    for fname in ("output.step", "model.py", "session_trace.py"):
        if (tmp_work / fname).is_file():
            shutil.copy2(tmp_work / fname, res_dir / fname)
    (res_dir / "decision.json").write_text(json.dumps(decision, indent=2) + "\n")
    for p in tmp_work.iterdir():
        dst = real_work / p.name
        if dst.exists():
            shutil.rmtree(dst) if dst.is_dir() else dst.unlink()
        shutil.copytree(p, dst) if p.is_dir() else shutil.copy2(p, dst)
    out_ok = (res_dir / "output.step").is_file() and (res_dir / "output.step").stat().st_size > 0
    print(
        f"[{fid}] FAST-PICK decision={dec_code} -> {chosen_source} "
        f"({fast_tag}; output={'OK' if out_ok else 'MISSING'})",
        flush=True,
    )
    return {"fixture": fid, "ok": out_ok, **decision}


def review_one(
    fid: str,
    run_a: Path,
    run_b: Path,
    out_run: str,
    reviewer_model: str,
    resume: bool = False,
    unanimous_fast_path: bool = True,
    tiebreak_run: Path | None = None,
) -> dict[str, Any]:
    work_root = REPO_ROOT / "work" / out_run
    res_dir = REPO_ROOT / "results" / out_run / fid
    log_dir = REPO_ROOT / "logs" / out_run
    in_dir = work_root / f"{fid}_in"
    real_work = work_root / f"{fid}_run"
    for d in (work_root, res_dir, log_dir, real_work):
        d.mkdir(parents=True, exist_ok=True)

    if (
        resume
        and (res_dir / "decision.json").is_file()
        and (res_dir / "output.step").is_file()
        and (res_dir / "output.step").stat().st_size > 0
    ):
        prev = json.loads((res_dir / "decision.json").read_text())
        print(f"[{fid}] RESUMED decision={prev.get('decision')} -> {prev.get('chosen_source')}", flush=True)
        return {"fixture": fid, "ok": True, **prev}

    existing_in = None
    for cand_in in (
        REPO_ROOT / ".fixture_cache" / fid,
        REPO_ROOT / "work" / run_a.name / f"{fid}_in",
        REPO_ROOT / "work" / run_b.name / f"{fid}_in",
    ):
        if cand_in.is_dir():
            existing_in = cand_in
            break
    if existing_in is not None:
        if in_dir.exists():
            shutil.rmtree(in_dir)
        shutil.copytree(existing_in, in_dir)
    else:
        subprocess.run(
            [
                "uv",
                "run",
                "--with",
                "huggingface_hub",
                "python",
                str(REPO_ROOT / "harness" / "fetch_fixture.py"),
                fid,
                str(in_dir),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    swapped = int(fid) % 2 == 1
    run_slot_a = run_b if swapped else run_a
    run_slot_b = run_a if swapped else run_b
    slot_map = {"A": run_slot_a.name, "B": run_slot_b.name}
    has_cand_c = (
        tiebreak_run is not None
        and (tiebreak_run / fid / "output.step").is_file()
        and (tiebreak_run / fid / "output.step").stat().st_size > 0
    )
    if has_cand_c and tiebreak_run is not None:
        slot_map["C"] = tiebreak_run.name

    tmp_work = Path(tempfile.mkdtemp(prefix=f"cgb_b123d_review_{fid}_"))
    try:
        for p in in_dir.iterdir():
            dst_p = tmp_work / p.name
            shutil.copytree(p, dst_p) if p.is_dir() else shutil.copy2(p, dst_p)

        _stage_candidate_dir(run_slot_a, fid, tmp_work / "cand_a")
        _stage_candidate_dir(run_slot_b, fid, tmp_work / "cand_b")
        if has_cand_c and tiebreak_run is not None:
            _stage_candidate_dir(tiebreak_run, fid, tmp_work / "cand_c")

        is_edit = (tmp_work / "edit_description.txt").is_file()
        task_type = "editing" if is_edit else "generation"
        bundle = precompute_review_bundle(fid, tmp_work, is_edit)

        val_slot_a = _load_validity_manifest(run_slot_a).get(fid)
        val_slot_b = _load_validity_manifest(run_slot_b).get(fid)
        val_slot_c = _load_validity_manifest(tiebreak_run).get(fid) if tiebreak_run is not None else None
        for label, v_entry in (("cand_a", val_slot_a), ("cand_b", val_slot_b), ("cand_c", val_slot_c)):
            if v_entry is not None and label in (bundle.get("candidates") or {}):
                measure_error = bundle["candidates"][label].get("measure_error")
                if v_entry["valid"] and measure_error:
                    raise RuntimeError(f"[{fid}] {label} is valid but could not be measured: {measure_error}")
                bundle["candidates"][label]["cgb_valid"] = v_entry["valid"]
                if v_entry["reasons"]:
                    bundle["candidates"][label]["cgb_validity_reasons"] = v_entry["reasons"]

        compute_tiebreak_consensus(bundle)
        (tmp_work / "review_bundle.json").write_text(json.dumps(bundle, separators=(",", ":")) + "\n")
        (tmp_work / "mcp_config.json").write_text('{"mcpServers":{}}\n')

        # 1. Single-valid candidate rescue (0 LLM tokens)
        single_fast = check_single_valid_fast_pick(bundle, slot_map)
        if single_fast is not None:
            return _persist_fast_decision(
                fid,
                single_fast[0],
                single_fast[1],
                "single_valid_rescue",
                slot_map,
                tmp_work,
                res_dir,
                log_dir,
                real_work,
            )

        # 2. Editing-only unanimous unchanged fast-path (0 LLM tokens)
        if unanimous_fast_path:
            ufast = check_unanimous_fast_pick(
                bundle,
                tmp_work / "cand_a/output.step",
                tmp_work / "cand_b/output.step",
            )
            if ufast is not None:
                return _persist_fast_decision(
                    fid,
                    ufast[0],
                    ufast[1],
                    "unanimous_unchanged",
                    slot_map,
                    tmp_work,
                    res_dir,
                    log_dir,
                    real_work,
                )

        is_codex = _is_codex_model(reviewer_model)
        is_agy = reviewer_model.startswith("agy/") or ((not reviewer_model.startswith("claude-")) and (not is_codex))

        tmpl = (REPO_ROOT / "harness" / "prompt_reviewer.txt").read_text()
        out_path = str(tmp_work / "output.step")
        if is_edit:
            edit_txt = (tmp_work / "edit_description.txt").read_text().strip()
            task_spec = f"Requested edit to `input.step`:\n> {edit_txt}"
            in_summary = "input.step, renders/ (iso, front, top, right), edit_description.txt"
        else:
            imgs = sorted(p.name for p in tmp_work.glob("input*.png"))
            task_spec = f"Reproduce the part accurately from dimensioned drawing(s): {', '.join(imgs)}."
            in_summary = ", ".join(imgs)

        may_fix = fix_allowed(bundle, slot_map)
        fix_policy = (
            "Every candidate is missing or fails the validity gate, so none can score as it stands. Use `FIX`: "
            f"repair or rebuild with Python (`{sys.executable}`), starting from the candidate closest to the "
            "specification, and write a valid STEP to `{OUTPUT}`."
            if may_fix
            else "PICK only. Choose the candidate most likely to score best (`PICK_A`, `PICK_B`, or `PICK_C` when "
            "`cand_c/` is present) and copy its `output.step` unchanged to `{OUTPUT}`. Do NOT repair, modify or "
            "rebuild geometry, even if the best candidate has flaws; list them in `decision.json` instead."
        ).replace("{OUTPUT}", out_path)

        prompt_text = (
            tmpl.replace("{TASK_TYPE}", task_type)
            .replace("{TASK_SPEC}", task_spec)
            .replace("{INPUT_SUMMARY}", in_summary)
            .replace("{OUTPUT}", out_path)
            .replace("{FIX_POLICY}", fix_policy)
        )
        stream_path = tmp_work / "stream.jsonl"
        env = os.environ.copy()
        # Reviews use the CLI subscription logins unless explicitly told otherwise.
        if is_codex and not reviewer_model.startswith("google/"):
            env.pop("OPENAI_API_KEY", None)
            env.pop("CODEX_API_KEY", None)
        elif not is_agy and env.get("CGB_CLAUDE_USE_API_KEY", "0") != "1":
            env.pop("ANTHROPIC_API_KEY", None)
        stdin_bytes: bytes | None = None

        if is_codex:
            codex_bin = _find_codex()
            model_id = reviewer_model
            effort_args: list[str] = []
            if ":" in reviewer_model:
                model_id, eff = reviewer_model.split(":", 1)
                effort_args = ["-c", f'model_reasoning_effort="{eff}"']
            stderr_path = tmp_work / "codex.stderr"
            img_args: list[str] = []
            if is_edit:
                for iname in ("iso.png", "front.png", "top.png", "right.png"):
                    ip = tmp_work / "renders" / iname
                    if ip.exists():
                        img_args.extend(["-i", str(ip)])
            else:
                for ip in sorted(tmp_work.glob("input*.png")):
                    img_args.extend(["-i", str(ip)])
            for rname in ("cand_a_sheet.png", "cand_b_sheet.png", "cand_c_sheet.png", "diff_a_vs_b.png"):
                rp = tmp_work / rname
                if rp.exists():
                    img_args.extend(["-i", str(rp)])
            full_prompt = (
                f"Workspace: {tmp_work}. Input drawings/renders and candidate sheet/diff PNGs are attached and on disk. "
                f"Use view_image for any additional PNGs (bottom/diff), shell/file tools to inspect review_bundle.json and "
                f"cand_*/model.py or session_trace.py, copy the winning output.step to {out_path}, and write decision.json.\n\n"
                + prompt_text
            )
            cmd = [
                str(codex_bin),
                "exec",
                "--ignore-user-config",
                "--ephemeral",
                "--skip-git-repo-check",
                "-m",
                model_id,
                *effort_args,
                "-s",
                "workspace-write",
                "-C",
                str(tmp_work),
                *img_args,
                "--json",
                "-",
            ]
            stdin_bytes = (full_prompt + "\n").encode("utf-8")
            filter_script = REPO_ROOT / "harness" / "stream_filter_codex.py"
        elif is_agy:
            agy_bin = _find_agy()
            model_id, eff = _parse_agy_model(reviewer_model)
            effort_args = ["--effort", eff] if eff else []
            stderr_path = tmp_work / "agy.stderr"
            full_prompt = (
                f"Workspace: {tmp_work}. Use read_file to inspect PNGs, review_bundle.json, and cand_*/ code traces; "
                f"run_command / write_file to copy the winning output.step to {out_path} and write decision.json.\n\n"
                + prompt_text
            )
            cmd = [
                str(agy_bin),
                "--print",
                full_prompt,
                "--mode",
                "accept-edits",
                "--dangerously-skip-permissions",
                "--disable-slash-commands",
                "--no-server",
                "--sandbox",
                "--add-dir",
                str(tmp_work),
                "--model",
                model_id,
                *effort_args,
                "--output-format",
                "stream-json",
                "--print-timeout",
                "25m",
            ]
            filter_script = REPO_ROOT / "harness" / "stream_filter_agy.py"
        else:
            claude_bin = _find_claude()
            model_id = reviewer_model
            effort_args = []
            if ":" in reviewer_model:
                model_id, eff = reviewer_model.split(":", 1)
                effort_args = ["--effort", eff]
            stderr_path = tmp_work / "claude.stderr"
            full_prompt = (
                f"Workspace: {tmp_work}. Use Read to inspect PNGs, review_bundle.json, and cand_*/ code traces; "
                f"Bash/Write to copy the winning output.step to {out_path} and write decision.json.\n\n"
                + prompt_text
            )
            cmd = [
                str(claude_bin),
                "-p",
                full_prompt,
                "--model",
                model_id,
                *effort_args,
                "--dangerously-skip-permissions",
                "--disable-slash-commands",
                "--setting-sources",
                "",
                "--strict-mcp-config",
                "--mcp-config",
                str(tmp_work / "mcp_config.json"),
                "--output-format",
                "stream-json",
                "--verbose",
            ]
            filter_script = REPO_ROOT / "harness" / "stream_filter.py"

        slot_desc = f"slot A={slot_map['A']}, slot B={slot_map['B']}" + (
            f", slot C={slot_map['C']}" if "C" in slot_map else ""
        )
        print(f"[{fid}] blind review start ({reviewer_model}; {slot_desc})", flush=True)
        proc_rc = -1
        with open(stream_path, "wb") as fout, open(stderr_path, "wb") as ferr:
            try:
                proc = subprocess.run(
                    cmd, cwd=tmp_work, env=env, input=stdin_bytes, stdout=fout, stderr=ferr, timeout=1800
                )
                proc_rc = proc.returncode
            except subprocess.TimeoutExpired:
                proc_rc = 124

        if filter_script.is_file() and stream_path.is_file():
            with open(stream_path, "rb") as fin:
                subprocess.run(
                    ["python3", str(filter_script), str(tmp_work)],
                    stdin=fin,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            if (tmp_work / "filtered.log").is_file():
                shutil.copy2(tmp_work / "filtered.log", log_dir / f"{fid}.log")

        decision: dict[str, Any] = {"decision": "UNKNOWN", "reason": "", "flaws_a": [], "flaws_b": []}
        if (tmp_work / "decision.json").is_file():
            try:
                decision = json.loads((tmp_work / "decision.json").read_text())
            except Exception as exc:
                decision["parse_error"] = str(exc)

        dec_code = str(decision.get("decision", "UNKNOWN")).strip().upper()
        if dec_code == "PICK_A":
            chosen_source = slot_map["A"]
        elif dec_code == "PICK_B":
            chosen_source = slot_map["B"]
        elif dec_code == "PICK_C" and "C" in slot_map:
            chosen_source = slot_map["C"]
        elif dec_code == "FIX":
            chosen_source = "REVIEWER_FIX"
        else:
            chosen_source = "UNKNOWN"

        # Enforce the policy in code: a PICK always ships that candidate's own bytes, and
        # anything else is discarded while a valid candidate exists.
        out_step = tmp_work / "output.step"
        pick_slot = dec_code.removeprefix("PICK_") if dec_code.startswith("PICK_") else ""
        picked = tmp_work / f"cand_{pick_slot.lower()}" / "output.step"
        if pick_slot in slot_map and picked.is_file():
            shutil.copy2(picked, out_step)
        elif not (may_fix and dec_code == "FIX"):
            out_step.unlink(missing_ok=True)

        # Hard post-review validity check on FIX outputs: never ship an invalid FIX over a valid PICK!
        need_fallback = (
            not (tmp_work / "output.step").is_file() or (tmp_work / "output.step").stat().st_size == 0
        )
        if not need_fallback and dec_code == "FIX":
            try:
                fix_gate = ps.proxy_gate(tmp_work / "output.step")
                if not fix_gate.get("passes_gate"):
                    need_fallback = True
                    decision["fix_rejected_reasons"] = fix_gate.get("reasons", [])
            except Exception as exc:
                need_fallback = True
                decision["fix_rejected_reasons"] = [str(exc)]

        if need_fallback:
            cands_info = bundle.get("candidates", {})
            scored_fbs: list[tuple[int, str, str, str]] = []
            for slot_letter, label in (("A", "cand_a"), ("B", "cand_b"), ("C", "cand_c")):
                if slot_letter not in slot_map:
                    continue
                ci = cands_info.get(label) or {}
                if not ci.get("present") or not (tmp_work / label / "output.step").is_file():
                    continue
                inv_pen = 0 if _is_candidate_clean(ci) else 1
                scored_fbs.append((inv_pen, label, f"PICK_{slot_letter}", slot_map[slot_letter]))
            if scored_fbs:
                scored_fbs.sort(key=lambda t: t[0])
                _, fb, fb_dec, fb_src = scored_fbs[0]
                shutil.copy2(tmp_work / fb / "output.step", tmp_work / "output.step")
                dec_code = fb_dec
                chosen_source = fb_src
                decision["decision"] = dec_code
                decision["fallback"] = True
                decision["reason"] = (
                    f"Fallback to {fb} after missing or gate-failing reviewer output."
                )

        decision["slot_map"] = slot_map
        decision["chosen_source"] = chosen_source
        decision["reviewer_exit"] = proc_rc

        if (tmp_work / "output.step").is_file():
            shutil.copy2(tmp_work / "output.step", res_dir / "output.step")
        (res_dir / "decision.json").write_text(json.dumps(decision, indent=2) + "\n")

        for p in tmp_work.iterdir():
            dst = real_work / p.name
            if dst.exists():
                shutil.rmtree(dst) if dst.is_dir() else dst.unlink()
            shutil.copytree(p, dst) if p.is_dir() else shutil.copy2(p, dst)

        out_ok = (res_dir / "output.step").is_file() and (res_dir / "output.step").stat().st_size > 0
        print(
            f"[{fid}] DONE decision={dec_code} -> {chosen_source} (output={'OK' if out_ok else 'MISSING'})",
            flush=True,
        )
        return {"fixture": fid, "ok": out_ok, **decision}
    finally:
        shutil.rmtree(tmp_work, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("fixtures_file", type=Path)
    ap.add_argument("run_a", type=Path, help="First candidate results/<run> directory")
    ap.add_argument("run_b", type=Path, help="Second candidate results/<run> directory")
    ap.add_argument("out_run", help="Output run name under results/ and logs/")
    ap.add_argument("--reviewer-model", default="gpt-6.3-astra:xhigh")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--no-unanimous-fast-path", action="store_true")
    ap.add_argument("--no-lpt", action="store_true")
    ap.add_argument(
        "--list-disagreements",
        type=Path,
        default=None,
        help="Local-only scan (0 LLM tokens): write material A-vs-B disagreement fixture IDs and exit",
    )
    ap.add_argument(
        "--tiebreak-run",
        type=Path,
        default=None,
        help="Optional sparse 3rd candidate results/<run> directory for 3-way tie-breaking",
    )
    args = ap.parse_args()

    fids = []
    for line in args.fixtures_file.read_text().splitlines():
        tok = line.split("#", 1)[0].strip()
        if tok.isdigit():
            fids.append(tok)
    if not fids:
        print("ERROR: no fixture IDs", file=sys.stderr)
        return 2

    crashes = validity_check_crashes(fids, [args.run_a, args.run_b, args.tiebreak_run])
    if crashes:
        print(
            "ERROR: the validity check crashed, so these candidates are neither valid nor invalid. "
            "Fix the environment and re-run package_submission.py (see README):\n  " + "\n  ".join(crashes),
            file=sys.stderr,
        )
        return 2

    if args.list_disagreements is not None:
        return list_disagreements(fids, args.run_a, args.run_b, args.list_disagreements, jobs=args.jobs)

    git_commit = subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], text=True).strip()
    git_branch = subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
    git_dirty = bool(subprocess.check_output(["git", "-C", str(REPO_ROOT), "status", "--porcelain"], text=True).strip())

    run_order = fids if args.no_lpt else order_fixtures_lpt(fids, args.run_a, args.run_b)
    unanimous_fast_path = not args.no_unanimous_fast_path

    out_dir = REPO_ROOT / "results" / args.out_run
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = [
            ex.submit(
                review_one,
                fid,
                args.run_a,
                args.run_b,
                args.out_run,
                args.reviewer_model,
                args.resume,
                unanimous_fast_path,
                args.tiebreak_run,
            )
            for fid in run_order
        ]
        for fut in concurrent.futures.as_completed(futs):
            summary.append(fut.result())

    summary.sort(key=lambda r: int(r["fixture"]))

    meta_a = json.loads((args.run_a / "run_meta.json").read_text()) if (args.run_a / "run_meta.json").is_file() else {}
    meta_b = json.loads((args.run_b / "run_meta.json").read_text()) if (args.run_b / "run_meta.json").is_file() else {}

    is_codex = _is_codex_model(args.reviewer_model)
    is_agy = args.reviewer_model.startswith("agy/") or ((not args.reviewer_model.startswith("claude-")) and (not is_codex))
    if is_codex:
        rev_model_id = args.reviewer_model.split(":")[0]
        rev_eff = args.reviewer_model.split(":")[1] if ":" in args.reviewer_model else "config-default"
        rev_driver = "codex-cli"
    elif is_agy:
        rev_model_id, rev_eff = _parse_agy_model(args.reviewer_model)
        rev_driver = "antigravity-cli"
    else:
        rev_model_id = args.reviewer_model.split(":")[0]
        rev_eff = args.reviewer_model.split(":")[1] if ":" in args.reviewer_model else "config-default"
        rev_driver = "claude-code"

    run_meta = {
        "run": args.out_run,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": rev_model_id,
        "reasoning_effort": rev_eff or "config-default",
        "agent_driver": rev_driver,
        "agent_mode": "blind-reviewer",
        "mcp_spec": meta_a.get("mcp_spec", meta_b.get("mcp_spec", "unknown")),
        "mcp_version": meta_a.get("mcp_version", meta_b.get("mcp_version", "unknown")),
        "mcp_git_commit": meta_a.get("mcp_git_commit", "not-applicable"),
        "git_commit": git_commit,
        "git_branch": git_branch,
        "git_dirty": git_dirty,
        "fixture_list": str(args.fixtures_file),
        "fixtures": fids,
        "blind_review": {
            "candidate_run_a": {
                "run": args.run_a.name,
                "model": meta_a.get("model"),
                "effort": meta_a.get("reasoning_effort"),
            },
            "candidate_run_b": {
                "run": args.run_b.name,
                "model": meta_b.get("model"),
                "effort": meta_b.get("reasoning_effort"),
            },
            "reviewer_model": args.reviewer_model,
            "fix_policy": "only-when-every-candidate-fails-validity",
            "unanimous_fast_path": unanimous_fast_path,
            "lpt_scheduling": not args.no_lpt,
            **({"tiebreak_run": args.tiebreak_run.name} if args.tiebreak_run else {}),
            "fast_path_count": sum(1 for r in summary if r.get("fast_path")),
            "decisions": {
                r["fixture"]: {
                    "decision": r.get("decision"),
                    "chosen_source": r.get("chosen_source"),
                    **({"fast_path": r["fast_path"]} if r.get("fast_path") else {}),
                }
                for r in summary
            },
        },
    }
    (out_dir / "run_meta.json").write_text(json.dumps(run_meta, indent=2) + "\n")
    (out_dir / "review_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"\nBlind review complete -> {out_dir}")
    for r in summary:
        print(
            f"  [{r['fixture']}] {str(r.get('decision')):<8s} -> {str(r.get('chosen_source')):<28s} "
            f"| {str(r.get('reason', ''))[:110]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
