#!/usr/bin/env python3
"""Audit execution-phase use of build123d recognition in an Agy JSON stream."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def _tool_name(step: dict) -> str:
    info = step.get("tool_info", {})
    parameters = info.get("parameters", {}) or {}
    name = parameters.get("ToolName") or step.get("tool_name") or info.get("name") or ""
    return name.removeprefix("mcp_build123d_")


def _arguments(step: dict) -> dict:
    parameters = step.get("tool_info", {}).get("parameters", {}) or {}
    return parameters.get("Arguments", parameters) or {}


def _tool_output(step: dict) -> str:
    output = step.get("tool_info", {}).get("output") or ""
    candidates: list[Path] = []
    match = re.search(r"file at file://([^\s]+output\.txt)", output)
    if match:
        candidates.append(Path("/" + match.group(1).lstrip("/")))
    conversation = step.get("conversation_id")
    index = step.get("step_index")
    if conversation is not None and index is not None:
        candidates.append(
            Path.home()
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / str(conversation)
            / ".system_generated"
            / "steps"
            / str(index)
            / "output.txt"
        )
    for candidate in candidates:
        if candidate.exists():
            return candidate.read_text(errors="replace")
    return output


def _is_step_path_target(arguments: dict) -> bool:
    target = str(arguments.get("target", "")).strip().lower()
    return target.endswith((".step", ".stp"))


def _has_result_hits(result: dict) -> bool:
    if result.get("returned", 0) > 0:
        return True
    surfaces = result.get("surfaces")
    if isinstance(surfaces, list) and len(surfaces) > 0:
        return True
    features = result.get("features")
    if isinstance(features, list) and len(features) > 0:
        return True
    if isinstance(features, dict) and any(bool(v) for v in features.values()):
        return True
    return False


def audit(path: Path) -> dict:
    recognition_calls = 0
    inventory_calls = 0
    targeted_calls = 0
    detail_calls = 0
    targeted_hits = 0
    targeted_misses = 0
    targeted_errors = 0
    targeted_unknown = 0
    select_faces_calls = 0
    legacy_recognition_faces_calls = 0
    diff_step_calls = 0
    imported_part = False
    recognition_after_import = False

    for raw_line in path.read_text(errors="replace").splitlines():
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        step = event.get("step_update", {})
        if step.get("state") != "DONE" or step.get("step_type") != "tool":
            continue

        name = _tool_name(step)
        arguments = _arguments(step)
        if name == "import_cad_file" and arguments.get("name") == "part":
            imported_part = True
        elif name in {"inspect_features", "recognise_features"}:
            recognition_calls += 1
            valid_source = imported_part or (
                name == "inspect_features" and _is_step_path_target(arguments)
            )
            recognition_after_import = recognition_after_import or valid_source
            families = arguments.get("families")
            feature_ids = arguments.get("feature_ids")
            has_families = families not in (None, "", [])
            has_feature_ids = feature_ids not in (None, "", [])
            if has_feature_ids:
                detail_calls += 1
            if not has_families and not has_feature_ids:
                inventory_calls += 1
            elif has_families:
                targeted_calls += 1
                try:
                    result = json.loads(_tool_output(step))
                except (json.JSONDecodeError, OSError):
                    targeted_unknown += 1
                else:
                    if result.get("error"):
                        targeted_errors += 1
                    elif _has_result_hits(result):
                        targeted_hits += 1
                    else:
                        targeted_misses += 1
        elif name == "inspect_surfaces":
            recognition_calls += 1
            valid_source = imported_part or _is_step_path_target(arguments)
            recognition_after_import = recognition_after_import or valid_source
            targeted_calls += 1
            try:
                result = json.loads(_tool_output(step))
            except (json.JSONDecodeError, OSError):
                targeted_unknown += 1
            else:
                if result.get("error"):
                    targeted_errors += 1
                elif _has_result_hits(result):
                    targeted_hits += 1
                else:
                    targeted_misses += 1
        elif name == "diff_step":
            diff_step_calls += 1
        elif name == "execute":
            code = str(arguments.get("code", ""))
            if re.search(r"\bimport_step\s*\(", code):
                imported_part = True
            select_faces_calls += len(re.findall(r"\bselect_faces\s*\(", code))
            legacy_recognition_faces_calls += len(
                re.findall(r"\brecognition_faces\s*\(", code)
            )

    face_resolution_calls = select_faces_calls + legacy_recognition_faces_calls
    recognition_completed = recognition_after_import and inventory_calls > 0
    # A target-specific query must be followed by an attempted resolver call.
    # If the inventory itself failed and no target query was possible, retain a
    # truthful audit without forcing the agent to invent an unsupported family.
    resolution_required = targeted_hits > 0 or targeted_unknown > 0
    resolution_requirement_satisfied = not resolution_required or face_resolution_calls > 0
    return {
        "imported_part": imported_part,
        "recognition_calls": recognition_calls,
        "inventory_calls": inventory_calls,
        "targeted_calls": targeted_calls,
        "detail_calls": detail_calls,
        "targeted_hits": targeted_hits,
        "targeted_misses": targeted_misses,
        "targeted_errors": targeted_errors,
        "targeted_unknown": targeted_unknown,
        "select_faces_calls": select_faces_calls,
        "recognition_faces_calls": legacy_recognition_faces_calls,
        "diff_step_calls": diff_step_calls,
        "recognition_completed": recognition_completed,
        "resolution_requirement_satisfied": resolution_requirement_satisfied,
    }


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {Path(sys.argv[0]).name} <agy-stream.jsonl>", file=sys.stderr)
        return 2
    print(json.dumps(audit(Path(sys.argv[1])), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
