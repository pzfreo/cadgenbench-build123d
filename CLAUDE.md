# CLAUDE.md — cadgenbench-build123d

Project-specific guidance. Merges with the global `~/.claude/CLAUDE.md`.

**`README.md` is the source of truth for this pipeline** — full sweep/validate/
package walkthrough, argument defaults, layout. Read it first. This file adds
agent-specific behavioral rules and hard-won gotchas on top; it should never
restate README's content in a way that could drift out of sync with it.

This repo is a **reproducible pipeline** for submitting to CADGenBench. The pipeline
(run → package → official-check) *is* the contribution, so provenance must be faithful.
Always drive it with the repo's own scripts (`run_sweep.sh`, `package_submission.py`) —
never hand-rolled loops, which skip the provenance stamping and force error-prone
retrofitting before packaging. See README.md § "Run a sweep" for the full command
signature and defaults, and § "Commit prompt/harness changes before the sweep" for
why a clean commit matters before every reportable run.

## Package + authoritative validity check

See README.md § "Validate / package the submission" for the command and what it writes.

- On Apple Silicon macOS (`arm64`) and Linux, run `package_submission.py` via
  `uv run --python 3.12 --with "git+https://github.com/huggingface/cadgenbench" --with build123d-mcp==0.4.1 --with "build123d==0.12.*" --with trimesh --with scipy python package_submission.py results/<run>`
  so `proxy_gate()` imports and runs `cadgenbench.common.validity.validate_step` directly
  (predicting 81/81 HF validity accurately). Always run `package_submission.py` on
  both candidate sweeps **before** `tools/blind_review.py --list-disagreements` so
  any validity failure is flagged for the 3rd-agent tie-breaker.
- Avoid `--official-sanity-check <path>`: it invokes a subprocess with `sys.executable`
  and fails on `x86_64` macOS where `open3d`/`nlopt` lack wheels.

## Verifying edits actually took (no-op & collateral-damage detection)

The editing benchmark scores a no-op against a baseline, so a valid-but-unchanged output
can mask a failed edit. Audit a sweep's edits with `harness/audit_specify_edits.py`
(`uv run --with "specify-pmi>=0.6,<0.7" python harness/audit_specify_edits.py work/<run> results/<run>`),
which uses `specify-pmi`'s pure-Rust STEP feature recogniser and revision differ plus an
analytic face-signature diff instead of slow OCCT 3D booleans or tessellation Hausdorff.
This catches both pure **tangential moves** (feature/centroid shift at zero volume delta)
and **bare planar wall offsets** (analytic face-signature + volume delta), while flagging
unintended collateral damage via `orphaned` feature counts.
