#!/usr/bin/env python3
"""Pre-sweep STEP round-trip regression gate for build123d + build123d-mcp.

Runs a zero-edit STEP import -> _write_step round-trip across editing fixtures
(>= 200) and checks every exported STEP with ``package_submission.proxy_gate``
(preferring ``cadgenbench.common.validity.validate_step`` when installed, falling
back to ``build123d-mcp``'s exact subprocess mesh gate) plus OCCT volume drift.

Run this (~60-90s) whenever bumping ``build123d`` or ``build123d-mcp`` before
launching an 81-fixture sweep so round-trip regressions are caught upfront.

Usage:
  uv run --python 3.12 --with "git+https://github.com/huggingface/cadgenbench" \\
    --with build123d-mcp --with trimesh --with scipy --with huggingface_hub \\
    python tools/preflight_roundtrip.py [--fixtures splits/all.txt] [--jobs 4]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
import package_submission as ps  # noqa: E402


def _find_cached_input(fid: str) -> Path | None:
    fc = REPO_ROOT / ".fixture_cache" / fid / "input.step"
    if fc.is_file() and fc.stat().st_size > 0:
        return fc
    work_dir = REPO_ROOT / "work"
    if work_dir.is_dir():
        for cand in sorted(work_dir.glob(f"*/{fid}_in/input.step"), reverse=True):
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
    return None


def _ensure_input(fid: str, cache_dir: Path) -> Path:
    cached = _find_cached_input(fid)
    if cached is not None:
        return cached
    dst = cache_dir / f"{fid}_in"
    dst.mkdir(parents=True, exist_ok=True)
    step = dst / "input.step"
    if not (step.is_file() and step.stat().st_size > 0):
        subprocess.run(
            [sys.executable, str(REPO_ROOT / "harness" / "fetch_fixture.py"), fid, str(dst)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    return step


def _check_one(fid: str, cache_dir: Path, vol_tol_pct: float, gate_engine: str) -> dict:
    from build123d import import_step
    from build123d_mcp.tools.export import _write_step

    t0 = time.monotonic()
    tmp = Path(tempfile.mkdtemp(prefix=f"cgb_b123d_rt_{fid}_"))
    try:
        src_step = _ensure_input(fid, cache_dir)
        in_step = tmp / "input.step"
        out_step = tmp / "pass.step"
        shutil.copy2(src_step, in_step)

        t_b0 = time.monotonic()
        in_shape = import_step(str(in_step))
        in_vol = float(in_shape.volume)
        in_faces = len(in_shape.faces())
        _write_step(in_shape, str(out_step))
        build_s = round(time.monotonic() - t_b0, 2)

        if not out_step.is_file() or out_step.stat().st_size == 0:
            return {
                "fixture": fid,
                "status": "WRITE_FAIL",
                "passes_gate": False,
                "build_s": build_s,
                "total_s": round(time.monotonic() - t0, 2),
                "reasons": ["_write_step produced empty/missing STEP"],
            }

        out_shape = import_step(str(out_step))
        out_vol = float(out_shape.volume)
        out_faces = len(out_shape.faces())
        gate = ps.proxy_gate(out_step, engine=gate_engine)
        vol_pct = ((out_vol - in_vol) / in_vol * 100.0) if abs(in_vol) > 1e-9 else 0.0

        reasons = list(gate.get("reasons") or [])
        if abs(vol_pct) > vol_tol_pct:
            reasons.append(f"volume drift {vol_pct:+.3f}% exceeds +/-{vol_tol_pct:.2f}%")

        passed = bool(gate.get("passes_gate")) and abs(vol_pct) <= vol_tol_pct
        return {
            "fixture": fid,
            "status": "PASS" if passed else "FAIL",
            "passes_gate": bool(gate.get("passes_gate")),
            "gate_engine": gate.get("gate_engine"),
            "in_faces": in_faces,
            "out_faces": out_faces,
            "vol_drift_pct": round(vol_pct, 4),
            "build_s": build_s,
            "total_s": round(time.monotonic() - t0, 2),
            "reasons": reasons,
        }
    except Exception as exc:
        return {
            "fixture": fid,
            "status": "ERROR",
            "passes_gate": False,
            "total_s": round(time.monotonic() - t0, 2),
            "reasons": [f"{type(exc).__name__}: {exc}"],
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--fixtures",
        type=Path,
        default=REPO_ROOT / "splits" / "all.txt",
        help="Fixture list file (editing fixtures >= 200 are selected automatically)",
    )
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument(
        "--vol-tol-pct",
        type=float,
        default=0.5,
        help="Max allowed relative volume drift percent on zero-edit passthrough (default 0.5%%)",
    )
    ap.add_argument(
        "--gate-engine",
        choices=("auto", "cadgenbench", "build123d-mcp"),
        default="auto",
    )
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()

    fids = []
    for line in args.fixtures.read_text().splitlines():
        tok = line.split("#", 1)[0].strip()
        if tok.isdigit() and int(tok) >= 200:
            fids.append(tok)
    if not fids:
        print(f"ERROR: no editing fixtures (>=200) in {args.fixtures}", file=sys.stderr)
        return 2

    gate_engine = ps._detect_gate_engine(args.gate_engine)
    print(
        f"=== Pre-sweep STEP round-trip gate ({len(fids)} edit fixtures, jobs={args.jobs}, gate={gate_engine}) ===",
        flush=True,
    )

    cache_dir = Path(tempfile.mkdtemp(prefix="cgb_b123d_rt_cache_"))
    results = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
            futs = [
                ex.submit(_check_one, fid, cache_dir, args.vol_tol_pct, gate_engine)
                for fid in fids
            ]
            for fut in concurrent.futures.as_completed(futs):
                r = fut.result()
                results.append(r)
                mark = "PASS" if r["status"] == "PASS" else r["status"]
                print(
                    f"  [{r['fixture']}] {mark:<10s} faces={r.get('in_faces')}->{r.get('out_faces')} "
                    f"dVol={r.get('vol_drift_pct', 0):+.4f}% ({r.get('build_s', 0)}s)"
                    + (f" | {r['reasons'][0]}" if r.get("reasons") else ""),
                    flush=True,
                )
    finally:
        shutil.rmtree(cache_dir, ignore_errors=True)

    results.sort(key=lambda x: int(x["fixture"]))
    n_pass = sum(1 for r in results if r["status"] == "PASS")
    fails = [r for r in results if r["status"] != "PASS"]
    print(f"\nSummary: {n_pass}/{len(results)} PASS ({len(fails)} failed)")
    if fails:
        print("Failed fixtures:", [r["fixture"] for r in fails])
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps({"gate_engine": gate_engine, "results": results}, indent=2) + "\n"
        )
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
