"""Validate and summarize a CADGenBench submission directory.

Walks ``results/<run>/<id>/output.step``, runs the build123d-mcp validity gate on
each candidate, and writes ``manifest.json`` plus a console summary.

IMPORTANT: the build123d-mcp gate here is a PROXY for the official one. The
authoritative gate is CADGenBench's own ``sanity_check_submission.py``; a STEP
that passes the proxy can still be rejected upstream. Pass
``--official-sanity-check <path>`` to also run the official checker and record
its verdict as ``official_status`` — that, not the proxy, decides acceptance.

Usage:
  uv run --with build123d-mcp --with trimesh --with scipy \\
      python package_submission.py results/<run> [--official-sanity-check PATH]
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

CANDIDATE_NAMES = ("output.step", "output.stp", "output.stl", "output.obj", "output.off", "output.3mf", "output.ply")


def _detect_gate_engine(preferred="auto"):
    if preferred in {"cadgenbench", "build123d-mcp"}:
        return preferred
    try:
        import cadgenbench.common.validity  # noqa: F401

        return "cadgenbench"
    except ImportError:
        return "build123d-mcp"


def _mcp_version(manifest):
    """Return the sweep-time MCP version, falling back to package-time metadata."""
    rm = manifest.get("run_meta", {})
    return (
        rm.get("mcp_version")
        or manifest.get("resolved_versions", {}).get("build123d_mcp")
    )


def _model_slug(model, effort):
    """Normalize a provider model ID for a compact leaderboard identity."""
    slug = str(model).strip().lower()
    for prefix in ("anthropic/", "google/", "agy/"):
        if slug.startswith(prefix):
            slug = slug[len(prefix):]
    if slug.startswith("claude-"):
        slug = slug[len("claude-"):]
    slug = re.sub(r"[^a-z0-9.]+", "-", slug).strip("-")

    # Agy model IDs sometimes carry effort as a suffix even though run_meta also
    # records it separately. Keep the generated name canonical and non-repeated.
    if effort and effort != "config-default" and slug.endswith(f"-{effort}"):
        slug = slug[: -(len(effort) + 1)]

    # Anthropic API IDs spell minor versions with a hyphen (fable-5-1), while
    # the public model name is Fable 5.1. Preserve family names and render the
    # version compactly for the leaderboard.
    match = re.fullmatch(r"(fable|opus|sonnet|haiku)-(\d+)-(\d+)", slug)
    if match:
        slug = f"{match.group(1)}-{match.group(2)}.{match.group(3)}"
    return slug


def derive_submission_name(manifest):
    """Derive a truthful leaderboard name from immutable sweep provenance."""
    rm = manifest.get("run_meta")
    if not isinstance(rm, dict):
        raise ValueError("cannot package ZIP without results/<run>/run_meta.json")

    model = rm.get("model")
    if not model or model == "unknown":
        raise ValueError("cannot package ZIP: run_meta.json has no resolved model")
    effort = rm.get("reasoning_effort")
    model_slug = _model_slug(model, effort)
    if not model_slug:
        raise ValueError("cannot package ZIP: model does not produce a valid name slug")

    mcp_version = _mcp_version(manifest)
    if not mcp_version or mcp_version == "unknown":
        raise ValueError("cannot package ZIP: build123d-mcp version is unresolved")
    if mcp_version == "none":
        parts = ["build123d-direct", model_slug]
    else:
        parts = ["build123d-mcp", str(mcp_version), model_slug]
    if effort and effort != "config-default":
        parts.append(re.sub(r"[^a-z0-9.]+", "-", str(effort).lower()).strip("-"))
    return "-".join(parts)


def resolve_submission_name(manifest, requested_name=None):
    """Return the automatic name, rejecting manual names that obscure identity."""
    derived = derive_submission_name(manifest)
    if not requested_name:
        return derived
    if not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", requested_name):
        raise ValueError(
            "invalid --name: use lowercase letters, digits, single hyphens, and dots only"
        )
    if requested_name != derived and not requested_name.startswith(f"{derived}-"):
        raise ValueError(
            f"invalid --name {requested_name!r}; it must be {derived!r} or begin "
            f"with {derived + '-'!r}"
        )
    return requested_name


# CADGenBench's validity gate rejects STEP files above this size outright
# (cadgenbench.common.validity.MAX_STEP_FILE_BYTES), before any geometry check.
# The build123d-mcp gate does not check file size, so mirror it here.
MAX_STEP_FILE_BYTES = 50_000_000
# Likewise its mesh ceiling, which build123d-mcp reports but does not judge.
MAX_MESH_TRIANGLES = 1_000_000


def resolve_display_name(manifest, requested_name=None):
    """Return a free-text leaderboard label while preserving system identity."""
    if requested_name is None:
        return derive_submission_name(manifest)
    name = requested_name.strip()
    if not name or len(name) > 160 or any(ord(char) < 32 for char in name):
        raise ValueError("invalid --display-name: use 1-160 printable characters")

    # The display label may use spaces and punctuation, but it must retain every
    # identifying token from the canonical name so the stack cannot be obscured.
    canonical_tokens = set(re.findall(r"[a-z0-9]+", derive_submission_name(manifest)))
    display_tokens = set(re.findall(r"[a-z0-9]+", name.lower()))
    missing = canonical_tokens - display_tokens
    if missing:
        raise ValueError(
            "invalid --display-name: missing identity token(s): "
            + ", ".join(sorted(missing))
        )
    return name


def _apply_mesh_ceiling(report):
    """Fail a build123d-mcp report whose mesh CADGenBench would reject as too dense."""
    triangles = report.get("mesh_triangles", 0)
    if triangles > MAX_MESH_TRIANGLES:
        report["passes_gate"] = False
        report["reasons"] = [
            *report.get("reasons", []),
            f"mesh has {triangles} triangles, over CADGenBench's {MAX_MESH_TRIANGLES} ceiling",
        ]
    return report


def proxy_gate(step_path, engine="auto"):
    """Run the local STEP validity gate (preferring cadgenbench.validate_step when installed)."""
    step_path = Path(step_path)
    size = step_path.stat().st_size
    resolved = _detect_gate_engine(engine)
    if size == 0:
        return {
            "passes_gate": False,
            "reasons": ["STEP file is empty (0 bytes)"],
            "mesh_check": "skipped",
            "gate_engine": resolved,
            "warnings": [],
        }
    if str(step_path).lower().endswith((".step", ".stp")) and size > MAX_STEP_FILE_BYTES:
        return {
            "passes_gate": False,
            "reasons": [
                f"STEP file is {size} bytes, over CADGenBench's "
                f"{MAX_STEP_FILE_BYTES}-byte ceiling; the grader rejects it unread"
            ],
            "mesh_check": "skipped",
            "gate_engine": resolved,
            "warnings": [],
        }

    if resolved == "cadgenbench" and str(step_path).lower().endswith((".step", ".stp")):
        from cadgenbench.common.validity import validate_step

        res = validate_step(step_path)
        return {
            "passes_gate": bool(res.is_valid),
            "brep_valid": bool(res.is_watertight),
            "reasons": list(res.topology_errors),
            "mesh_check": "cadgenbench-validate_step",
            "gate_engine": "cadgenbench",
            "warnings": [],
        }

    if str(step_path).lower().endswith((".step", ".stp")):
        try:
            from build123d_mcp.tools.validate import validate_step_file
        except ImportError:
            validate_step_file = None
        if validate_step_file is not None:
            rep = validate_step_file(
                str(step_path),
                timeout=180.0,
                max_file_bytes=MAX_STEP_FILE_BYTES,
                require_mesh_verified=True,
            )
            rep["gate_engine"] = "build123d-mcp"
            return _apply_mesh_ceiling(rep)

    from build123d import Compound, import_step
    from build123d_mcp.tools.validate import MeshGateResult, _gate_report, _run_mesh_gate_subprocess

    shp = import_step(str(step_path))
    solids = shp.solids()
    if not solids:
        shape = shp
    elif len(solids) == 1:
        shape = solids[0]
    else:
        shape = Compound(children=list(solids))

    mesh_override = None
    if str(step_path).lower().endswith((".step", ".stp")):
        mesh_override = _run_mesh_gate_subprocess(str(step_path), timeout=180)
        if mesh_override is None:
            return {
                "passes_gate": False,
                "reasons": [
                    "mesh gate subprocess timed out (>180s) — likely degenerate or un-meshable face"
                ],
                "mesh_check": "timeout",
                "gate_engine": "build123d-mcp",
                "warnings": [],
            }
    rep = _gate_report(
        shape,
        exact=True,
        mesh_override=mesh_override if mesh_override is not None else MeshGateResult.unchecked(),
    )
    rep["gate_engine"] = "build123d-mcp"
    return _apply_mesh_ceiling(rep)


def describe_task_sources(task_sources):
    """Render task and fixture-override provenance for submission notes."""
    source_notes = []
    for task_name in ("generation", "editing"):
        source = task_sources.get(task_name)
        if not isinstance(source, dict):
            continue
        count = source.get("fixture_count", "?")
        action = "reused unchanged from" if source.get("reused") else "from"
        source_mcp = source.get("mcp_version", "unknown")
        source_mcp_commit = source.get("mcp_git_commit")
        source_revision = (
            f" @ {source_mcp_commit[:12]}"
            if source_mcp_commit
            and source_mcp_commit not in {"unknown", "not-applicable"}
            else ""
        )
        source_harness = source.get("harness_commit", "unknown")
        source_agent = source.get("agent", "")
        agent_suffix = f", {source_agent}" if source_agent else ""
        source_notes.append(
            f"{task_name.capitalize()}: {count} outputs {action} build123d-mcp "
            f"{source_mcp}{source_revision}, harness {source_harness[:12]}"
            f"{agent_suffix}"
        )

        for override in source.get("fixture_overrides", []):
            if not isinstance(override, dict):
                continue
            fixture_ids = [str(fid) for fid in override.get("fixture_ids", [])]
            if not fixture_ids:
                continue
            override_mcp = override.get("mcp_version", "unknown")
            override_harness = override.get("harness_commit", "unknown")
            override_policy = override.get("recognition_policy")
            policy_suffix = f", policy {override_policy}" if override_policy else ""
            source_notes.append(
                f"{task_name.capitalize()} fixtures {','.join(fixture_ids)} overridden from "
                f"build123d-mcp {override_mcp}, harness {override_harness[:12]}"
                f"{policy_suffix}"
            )
    return source_notes


def build_submission_zip(
    root, manifest, full_set_path, submitter, name=None, display_name=None
):
    """Build the upload-ready zip: meta.json + every fixture dir at the root.

    Pads to the canonical full fixture set (CADGenBench requires every sample dir
    present; missing outputs score 0). Empty fixture directories are written as
    explicit zip directory entries, not placeholder files. meta.json's notes are
    auto-stamped with the exact system from run_meta — model, resolved
    build123d-mcp version, and the cadgenbench-build123d commit (which pins the
    prompts/harness) — so the upload is self-describing. agent_url is the commit
    permalink.
    """
    name = resolve_submission_name(manifest, name)
    display_name = resolve_display_name(manifest, display_name)
    rm = manifest.get("run_meta", {})
    model = rm.get("model", "unknown")
    effort = rm.get("reasoning_effort")
    model_desc = (
        f"{model} (reasoning effort: {effort})"
        if effort and effort != "config-default"
        else model
    )
    provider = rm.get("model_provider")
    driver = rm.get("agent_driver")
    credential = rm.get("credential_source")
    if provider == "vercel-ai-gateway":
        provider_desc = " via Codex CLI + Vercel AI Gateway"
    elif driver == "antigravity-cli":
        agy_version = rm.get("agy_cli_version", "unknown")
        agent_mode = rm.get("agent_mode", "default")
        provider_desc = (
            f" via Google Antigravity CLI {agy_version} "
            f"({agent_mode})"
        )
    else:
        provider_desc = ""
    if driver == "claude-code" and credential:
        provider_desc += f" using {credential}"
    mcp_version = _mcp_version(manifest) or "unknown"
    mcp_commit = rm.get("mcp_git_commit")
    mcp_revision = (
        f" @ {mcp_commit[:12]}"
        if mcp_commit and mcp_commit not in {"unknown", "not-applicable"}
        else ""
    )
    commit = rm.get("git_commit", "unknown")

    ids = []
    for line in Path(full_set_path).read_text().splitlines():
        tok = line.split("#", 1)[0].strip()
        if tok.isdigit():
            ids.append(tok)
    if not ids:
        sys.exit(f"no fixture ids in {full_set_path}")

    n_out = sum(1 for fid in ids if (root / fid / "output.step").exists())
    agent_url = (
        f"https://github.com/pzfreo/cadgenbench-build123d/tree/{commit}"
        if commit and commit != "unknown"
        else "https://github.com/pzfreo/cadgenbench-build123d"
    )
    if mcp_version == "none":
        system_desc = f"Model {model_desc}{provider_desc} + direct build123d/Python (no MCP server)"
    else:
        system_desc = (
            f"Model {model_desc}{provider_desc} + build123d-mcp {mcp_version}{mcp_revision} "
            "(gate-equipped MCP server)"
        )
    task_sources = rm.get("task_sources")
    blind_review = rm.get("blind_review")
    if isinstance(task_sources, dict) and task_sources:
        source_notes = describe_task_sources(task_sources)
        notes = (
            f"Mixed-task package. {'; '.join(source_notes)}. "
            f"Model {model_desc}; {n_out}/{len(ids)} fixtures produced."
        )[:500]
    elif isinstance(blind_review, dict) and blind_review:
        ca = blind_review.get("candidate_run_a", {})
        cb = blind_review.get("candidate_run_b", {})
        tb = blind_review.get("tiebreak_run")
        tb_note = f" + tiebreak {tb}" if tb else ""
        notes = (
            f"Blind-reviewed ({model_desc}) over {ca.get('model', 'A')}:{ca.get('effort', '')} + "
            f"{cb.get('model', 'B')}:{cb.get('effort', '')}{tb_note} with build123d-mcp "
            f"{mcp_version}{mcp_revision}. Harness: cadgenbench-build123d @ {commit[:12]}. "
            f"{n_out}/{len(ids)} fixtures produced."
        )[:500]
    else:
        notes = (
            f"{system_desc}. Harness + prompts: cadgenbench-build123d @ {commit[:12]}. "
            f"{n_out}/{len(ids)} fixtures produced."
        )[:500]
    meta = {
        "submitter_name": submitter,
        "submission_name": display_name,
        "agent_url": agent_url,
        "notes": notes,
        "agree_to_publish": True,
    }

    stage = Path("submit") / root.name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    (stage / "meta.json").write_text(json.dumps(meta, indent=2))
    for fid in ids:
        d = stage / fid
        d.mkdir()
        out = root / fid / "output.step"
        if out.exists() and out.stat().st_size > 0:
            shutil.copy(out, d / "output.step")

    zip_path = Path("submit") / f"{name}.zip"
    legacy_zip_path = Path("submit") / f"{root.name}.zip"
    if legacy_zip_path != zip_path and legacy_zip_path.exists():
        legacy_zip_path.unlink()
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(stage / "meta.json", "meta.json")
        for fid in ids:
            zf.write(stage / fid, f"{fid}/")
            f = stage / fid / "output.step"
            if f.exists():
                zf.write(f, f"{fid}/output.step")
    print(f"\n=== submission zip: {zip_path} ===")
    print(f"  fixtures        : {len(ids)} dirs, {n_out} with output.step")
    print(f"  submitter_name  : {submitter}")
    print(f"  submission_name : {display_name}")
    print(f"  agent_url       : {agent_url}")
    print(f"  notes           : {notes}")
    return zip_path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results_dir", help="a results/<run> directory holding <id>/output.step subdirs")
    ap.add_argument(
        "--official-sanity-check",
        default=None,
        metavar="PATH",
        help="path to cadgenbench sanity_check_submission.py — the authoritative gate",
    )
    ap.add_argument(
        "--zip", action="store_true", help="build the upload-ready submission zip (auto meta.json)"
    )
    ap.add_argument(
        "--full-set", default="splits/all.txt", help="canonical full fixture-id list to pad the zip to"
    )
    ap.add_argument("--submitter", default="pzfreo", help="meta.json submitter_name")
    ap.add_argument(
        "--name",
        default=None,
        help=(
            "optional suffix-bearing submission_name; by default it is derived from "
            "run_meta.json, and any override must retain the complete derived prefix"
        ),
    )
    ap.add_argument(
        "--display-name",
        default=None,
        help=(
            "optional free-text submission_name stored in meta.json; it must retain "
            "the canonical stack, version, model, and effort identity"
        ),
    )
    ap.add_argument(
        "--gate-engine",
        choices=("auto", "cadgenbench", "build123d-mcp"),
        default="auto",
        help="local validity gate engine (default: auto, preferring cadgenbench.common.validity.validate_step when installed)",
    )
    args = ap.parse_args()

    root = Path(args.results_dir)
    if not root.is_dir():
        sys.exit(f"not a directory: {root}")

    fixtures = sorted(
        (d for d in root.iterdir() if d.is_dir() and d.name.isdigit()),
        key=lambda d: int(d.name),
    )
    if not fixtures:
        sys.exit(f"no <id>/ subdirectories under {root}")

    manifest = {"run": root.name, "fixtures": {}}

    # Fold in the sweep-time provenance stamp (git revision, model, mcp_spec) and
    # the package versions resolved here — together they pin the exact system.
    meta_path = root / "run_meta.json"
    if meta_path.exists():
        try:
            manifest["run_meta"] = json.loads(meta_path.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    from importlib.metadata import PackageNotFoundError, version as _pkg_version

    def _ver(name):
        try:
            return _pkg_version(name)
        except PackageNotFoundError:
            return None

    manifest["resolved_versions"] = {
        "build123d_mcp": _ver("build123d-mcp"),
        "build123d": _ver("build123d"),
        "note": "resolved at packaging time; the run logs hold the authoritative sweep-time version",
    }

    n_present = n_valid = n_official_pass = 0

    for d in fixtures:
        step = next((d / name for name in CANDIDATE_NAMES if (d / name).exists()), None)
        entry = {"present": step is not None, "file": step.name if step else None}

        if step is None:
            entry["proxy_status"] = "missing"
        else:
            n_present += 1
            try:
                rep = proxy_gate(step, engine=args.gate_engine)
                entry["proxy_status"] = "PASS" if rep["passes_gate"] else "FAIL"
                entry["proxy_gate_engine"] = rep.get("gate_engine")
                entry["proxy_reasons"] = rep.get("reasons", [])
                entry["proxy_mesh_check"] = rep.get("mesh_check")
                entry["proxy_warnings"] = rep.get("warnings", [])
                if rep["passes_gate"]:
                    n_valid += 1
            except Exception as exc:  # noqa: BLE001 - record and continue
                entry["proxy_status"] = "ERROR"
                entry["error"] = str(exc)

            if args.official_sanity_check and step is not None:
                proc = subprocess.run(
                    [sys.executable, args.official_sanity_check, str(step)],
                    capture_output=True,
                    text=True,
                )
                ok = proc.returncode == 0
                entry["official_status"] = "PASS" if ok else "FAIL"
                entry["official_output"] = (proc.stdout + proc.stderr).strip()[:500]
                if ok:
                    n_official_pass += 1

        manifest["fixtures"][d.name] = entry

    (root / "manifest.json").write_text(json.dumps(manifest, indent=2))

    n = len(fixtures)
    gate_engine = _detect_gate_engine(args.gate_engine)
    print(f"\n=== submission '{root.name}' ===")
    print(f"fixtures listed   : {n}")
    print(f"output present    : {n_present}/{n}  ({n - n_present} missing -> score 0)")
    print(f"local gate ({gate_engine}) PASS : {n_valid}/{n_present} present")
    crashed = {fid: e["error"] for fid, e in manifest["fixtures"].items() if e.get("proxy_status") == "ERROR"}
    if crashed:
        print(f"local gate CRASHED: {len(crashed)}/{n_present} not checked, validity unknown: {next(iter(crashed.values()))}")
    if args.official_sanity_check:
        print(f"official gate PASS: {n_official_pass}/{n_present} present")
    else:
        print("official gate     : not run — pass --official-sanity-check PATH before submitting")
    print(f"manifest          : {root / 'manifest.json'}")
    if args.zip:
        try:
            build_submission_zip(
                root,
                manifest,
                args.full_set,
                args.submitter,
                args.name,
                args.display_name,
            )
        except ValueError as exc:
            sys.exit(f"cannot build submission ZIP: {exc}")

    print("\nnext steps:")
    print("  1. run the official sanity check on every output.step (see CADGenBench docs)")
    print("  2. upload the submission zip at")
    print("     https://huggingface.co/spaces/HuggingAI4Engineering/CADGenBench")


if __name__ == "__main__":
    main()
