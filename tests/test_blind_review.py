import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from tools.blind_review import (
    _load_validity_manifest,
    check_single_valid_fast_pick,
    check_unanimous_fast_pick,
    classify_disagreement,
    compute_tiebreak_consensus,
    extract_session_trace,
)
from tools.canonicalize_pose import choose_transform, transform_step_file


class BlindReviewAndPoseTests(unittest.TestCase):
    def test_single_valid_fast_pick_rescues_cgb_valid_candidate(self):
        bundle = {
            "task_type": "generation",
            "candidates": {
                "cand_a": {"present": True, "solids": 1, "cgb_valid": False, "gate": {"passes_gate": True}},
                "cand_b": {"present": True, "solids": 1, "cgb_valid": True, "gate": {"passes_gate": True}},
            },
        }
        res = check_single_valid_fast_pick(bundle, {"A": "run_a", "B": "run_b"})
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res[0], "PICK_B")
        self.assertIn("Candidate A failed", res[1])

    def test_single_valid_fast_pick_rescues_tiebreak_c(self):
        bundle = {
            "task_type": "editing",
            "candidates": {
                "cand_a": {"present": True, "solids": 1, "cgb_valid": False},
                "cand_b": {"present": True, "solids": 1, "gate": {"passes_gate": False}},
                "cand_c": {"present": True, "solids": 1, "cgb_valid": True, "gate": {"passes_gate": True}},
            },
        }
        res = check_single_valid_fast_pick(bundle, {"A": "run_a", "B": "run_b", "C": "run_c"})
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res[0], "PICK_C")

    def test_unanimous_fast_pick_restricted_to_editing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sa = Path(tmp) / "a.step"
            sb = Path(tmp) / "b.step"
            sa.write_bytes(b"step_a")
            sb.write_bytes(b"step_b_longer")

            gen_bundle = {
                "task_type": "generation",
                "diff_a_vs_b": {"unchanged": True},
                "candidates": {
                    "cand_a": {"present": True, "solids": 1, "cgb_valid": True, "faces": 10},
                    "cand_b": {"present": True, "solids": 1, "cgb_valid": True, "faces": 10},
                },
            }
            self.assertIsNone(check_unanimous_fast_pick(gen_bundle, sa, sb))

            edit_bundle = {
                "task_type": "editing",
                "diff_a_vs_b": {"unchanged": True},
                "candidates": {
                    "cand_a": {
                        "present": True,
                        "solids": 1,
                        "cgb_valid": True,
                        "faces": 10,
                        "diff_from_input": {"unchanged": False},
                    },
                    "cand_b": {
                        "present": True,
                        "solids": 1,
                        "cgb_valid": True,
                        "faces": 10,
                        "diff_from_input": {"unchanged": False},
                    },
                },
            }
            pick = check_unanimous_fast_pick(edit_bundle, sa, sb)
            self.assertIsNotNone(pick)
            assert pick is not None
            self.assertEqual(pick[0], "PICK_A")

    def test_classify_disagreement_and_tiebreak_consensus(self):
        ia = {"solids": 1, "volume_mm3": 1000.0, "dimensions_mm": [10.0, 20.0, 5.0], "topology": {"genus": 2}}
        ib = {"solids": 1, "volume_mm3": 1450.0, "dimensions_mm": [10.0, 20.0, 5.0], "topology": {"genus": 2}}
        is_dis, reasons = classify_disagreement(ia, ib)
        self.assertTrue(is_dis)
        self.assertTrue(any(r.startswith("vol(") for r in reasons))

        ic = {"solids": 1, "volume_mm3": 1001.0, "dimensions_mm": [10.0, 20.0, 5.0], "topology": {"genus": 2}}
        bundle = {
            "task_type": "editing",
            "candidates": {
                "cand_a": {"present": True, **ia},
                "cand_b": {"present": True, **ib},
                "cand_c": {"present": True, **ic},
            },
        }
        consensus = compute_tiebreak_consensus(bundle)
        self.assertIsNotNone(consensus)
        assert consensus is not None
        self.assertEqual(consensus["majority_pair"], "A_and_C")

    def test_load_validity_manifest_and_session_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            (rdir / "manifest.json").write_text(
                json.dumps(
                    {
                        "fixtures": {
                            "240": {
                                "proxy_status": "FAIL",
                                "proxy_reasons": ["mesh open edge"],
                                "proxy_gate_engine": "cadgenbench",
                            },
                            "247": {"proxy_status": "PASS", "proxy_reasons": []},
                        }
                    }
                )
            )
            loaded = _load_validity_manifest(rdir)
            self.assertFalse(loaded["240"]["valid"])
            self.assertTrue(loaded["247"]["valid"])

            stream = rdir / "stream.jsonl"
            stream.write_text(
                json.dumps(
                    {
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": "mcp__build123d__execute",
                                    "input": {"code": "part = Box(10, 20, 30)"},
                                }
                            ]
                        }
                    }
                )
                + "\n"
            )
            trace = extract_session_trace(stream)
            self.assertIsNotNone(trace)
            assert trace is not None
            self.assertIn("Box(10, 20, 30)", trace)

    def test_lay_flat_z0_pose_canonicalization(self):
        # Already flat on XY -> None (untouched)
        self.assertIsNone(choose_transform([0, 0, 0], [100, 80, 10], "lay-flat-z0"))
        # Upright thin plate on XZ (dim_Y = 5 << min(100, 80)) -> Rx(-90 deg)
        res = choose_transform([0, 0, 0], [100, 5, 80], "lay-flat-z0")
        self.assertIsNotNone(res)
        assert res is not None
        R, _t = res
        self.assertEqual(R, [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]])

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.step"
            dst = Path(tmp) / "out.step"
            src.write_text(
                "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
                "#1 = ADVANCED_BREP_SHAPE_REPRESENTATION('p',(#2,#10),#20);\n"
                "#2 = AXIS2_PLACEMENT_3D('',#3,#4,#5);\n"
                "#3 = CARTESIAN_POINT('',(0.0,0.0,0.0));\n"
                "#4 = DIRECTION('',(0.0,0.0,1.0));\n"
                "#5 = DIRECTION('',(1.0,0.0,0.0));\n"
                "#6 = CARTESIAN_POINT('',(10.0,2.0,40.0));\n"
                "ENDSEC;\nEND-ISO-10303-21;\n"
            )
            stats = transform_step_file(src, dst, R, [0.0, 0.0, 0.0])
            self.assertEqual(stats["points_transformed"], 2)
            out_txt = dst.read_text()
            # (10, 2, 40) under Rx(-90) -> (10, 40, -2)
            self.assertIn("#6 = CARTESIAN_POINT('',(10.0,40.0,-2.0));", out_txt)


class PromptsHoldNoAnswersTests(unittest.TestCase):
    """Prompts must not repeat benchmark edit values or phrases (set CGB_INPUTS or populate .fixture_cache/)."""

    def test_prompts_share_no_values_or_phrases_with_requests(self):
        repo_root = Path(__file__).resolve().parent.parent
        inputs = Path(os.environ.get("CGB_INPUTS") or repo_root / ".fixture_cache")
        requests = {p.parent.name: p.read_text() for p in inputs.glob("2*/edit_description.txt")}
        if not requests:
            self.skipTest("no fetched edit requests")
        change_mm = re.compile(r"(\d+(?:\.\d+)?)\s*mm\b[^.\d]{0,40}?\bto\s+(\d+(?:\.\d+)?)\s*mm")
        change_bare = re.compile(r"\bfrom\s+(\d+(?:\.\d+)?)(?:\s*mm)?\s+to\s+(\d+(?:\.\d+)?)(?:\s*mm)?\b", re.I)
        for prompt in sorted((repo_root / "harness").glob("prompt_*.txt")):
            text = prompt.read_text()
            vals = set(change_mm.findall(text)) | set(change_bare.findall(text))
            phrases = self._phrases(text)
            for fid, request in requests.items():
                req_vals = set(change_mm.findall(request)) | set(change_bare.findall(request))
                self.assertFalse(vals & req_vals, f"{prompt.name} shares values with {fid}: {vals & req_vals}")
                self.assertFalse(phrases & self._phrases(request), f"{prompt.name} shares phrase with {fid}")

    @staticmethod
    def _phrases(text: str, n: int = 5) -> set[tuple[str, ...]]:
        words = re.findall(r"[a-z0-9]+", text.lower())
        return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


if __name__ == "__main__":
    unittest.main()
