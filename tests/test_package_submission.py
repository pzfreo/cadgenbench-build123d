import os
import tempfile
import unittest

from package_submission import (
    MAX_MESH_TRIANGLES,
    MAX_STEP_FILE_BYTES,
    _apply_mesh_ceiling,
    derive_submission_name,
    describe_task_sources,
    proxy_gate,
    resolve_display_name,
    resolve_submission_name,
)


class SubmissionNameTests(unittest.TestCase):
    def manifest(self, model, effort, mcp_version):
        return {
            "run_meta": {
                "model": model,
                "reasoning_effort": effort,
                "mcp_version": mcp_version,
            }
        }

    def test_fable_mcp_name_is_automatic(self):
        manifest = self.manifest("claude-fable-5-1", "medium", "0.3.83")
        self.assertEqual(
            derive_submission_name(manifest),
            "build123d-mcp-0.3.83-fable-5.1-medium",
        )

    def test_agy_effort_suffix_is_not_repeated(self):
        manifest = self.manifest("gemini-3.7-flash-high", "high", "0.3.83")
        self.assertEqual(
            derive_submission_name(manifest),
            "build123d-mcp-0.3.83-gemini-3.7-flash-high",
        )

    def test_no_mcp_run_is_labeled_direct(self):
        manifest = self.manifest("claude-opus-5", "xhigh", "none")
        self.assertEqual(
            derive_submission_name(manifest),
            "build123d-direct-opus-5-xhigh",
        )

    def test_manual_suffix_may_follow_full_identity(self):
        manifest = self.manifest("claude-fable-5-1", "medium", "0.3.83")
        requested = "build123d-mcp-0.3.83-fable-5.1-medium-smoke6"
        self.assertEqual(resolve_submission_name(manifest, requested), requested)

    def test_manual_name_cannot_hide_stack(self):
        manifest = self.manifest("claude-fable-5-1", "medium", "0.3.83")
        with self.assertRaisesRegex(ValueError, "invalid --name"):
            resolve_submission_name(manifest, "pzfreo")

    def test_manual_suffix_must_be_filename_safe(self):
        manifest = self.manifest("claude-fable-5-1", "medium", "0.3.83")
        with self.assertRaisesRegex(ValueError, "lowercase letters"):
            resolve_submission_name(
                manifest,
                "build123d-mcp-0.3.83-fable-5.1-medium/other",
            )

    def test_plain_english_display_name_preserves_identity(self):
        manifest = self.manifest("gpt-6-astra", "high", "0.3.85.dev0")
        requested = "build123d-mcp 0.3.85.dev0 with GPT-6 Astra (High)"
        self.assertEqual(resolve_display_name(manifest, requested), requested)

    def test_display_name_cannot_hide_stack(self):
        manifest = self.manifest("gpt-6-astra", "high", "0.3.85.dev0")
        with self.assertRaisesRegex(ValueError, "missing identity token"):
            resolve_display_name(manifest, "GPT-6 Astra High")

    def test_missing_provenance_cannot_be_packaged(self):
        with self.assertRaisesRegex(ValueError, "run_meta.json"):
            derive_submission_name({})

    def test_fixture_overrides_are_included_in_source_notes(self):
        notes = describe_task_sources(
            {
                "editing": {
                    "fixture_count": 32,
                    "reused": True,
                    "mcp_version": "0.3.84.dev0",
                    "harness_commit": "e7a4cd2c045325091b938e00e2b809f1e30f4c31",
                    "fixture_overrides": [
                        {
                            "fixture_ids": ["202", "240"],
                            "mcp_version": "0.3.84.dev0",
                            "harness_commit": "9276fef1368ecdb869e7ec693298a73803d5aacf",
                            "recognition_policy": "repair-first-then-strict-recognition",
                        }
                    ],
                }
            }
        )
        self.assertEqual(len(notes), 2)
        self.assertIn("Editing fixtures 202,240 overridden", notes[1])
        self.assertIn("repair-first-then-strict-recognition", notes[1])

    def test_proxy_gate_rejects_empty_and_oversized_step_files(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.step"
            empty.write_bytes(b"")
            rep = proxy_gate(empty, engine="build123d-mcp")
            self.assertFalse(rep["passes_gate"])
            self.assertIn("empty", rep["reasons"][0])

            nonempty = Path(tmp) / "big.step"
            nonempty.write_bytes(b"ISO-10303-21;")
            orig_stat = Path.stat

            class FakeStat:
                st_size = MAX_STEP_FILE_BYTES + 1

            with mock.patch.object(
                Path,
                "stat",
                autospec=True,
                side_effect=lambda p: FakeStat() if p == nonempty else orig_stat(p),
            ):
                rep_big = proxy_gate(nonempty, engine="build123d-mcp")
            self.assertFalse(rep_big["passes_gate"])
            self.assertIn("ceiling", rep_big["reasons"][0])


class ProxyGateSizeTests(unittest.TestCase):
    def test_oversize_step_fails_before_geometry_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            step = os.path.join(tmp, "output.step")
            with open(step, "wb") as fh:
                fh.truncate(MAX_STEP_FILE_BYTES + 1)  # sparse; not valid STEP
            report = proxy_gate(step)
        self.assertFalse(report["passes_gate"])
        self.assertIn("ceiling", report["reasons"][0])


class MeshCeilingTests(unittest.TestCase):
    def test_only_a_mesh_over_the_ceiling_fails(self):
        for triangles, passes in ((MAX_MESH_TRIANGLES, True), (MAX_MESH_TRIANGLES + 1, False)):
            report = _apply_mesh_ceiling(
                {"passes_gate": True, "reasons": [], "mesh_triangles": triangles}
            )
            self.assertEqual(report["passes_gate"], passes)
            self.assertEqual(len(report["reasons"]), 0 if passes else 1)


if __name__ == "__main__":
    unittest.main()
