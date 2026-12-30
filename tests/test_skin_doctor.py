"""Unit tests for tools/skin_doctor.py."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import skin_doctor as doctor  # noqa: E402
import validate_community_contributions as vcc  # noqa: E402


def _sample_skin(**overrides):
    skin = {
        "$schema": "./skin.schema.json",
        "schema": 1,
        "schemaVersion": "1.3",
        "minTier": "free",
        "tier": "free",
        "id": "doctor-sample",
        "name": "Doctor Sample",
        "category": "card",
        "author": "Test",
        "description": "Synthetic skin for skin_doctor tests.",
        "lightTokens": {
            "surface": "#F5F6F8FF",
            "surfaceSubtle": "#FFFFFFFF",
            "textPrimary": "#1A1C20FF",
            "accent": "#1F4E9CFF",
        },
        "darkTokens": {
            "surface": "#15171BFF",
            "surfaceSubtle": "#1E2128FF",
            "textPrimary": "#F4F6FAFF",
            "accent": "#7AB3FFFF",
        },
        "canvas": {"padding": 10, "cornerRadius": 14, "background": "$surface", "borderColor": "#FFFFFF22", "borderWidth": 1},
        "layout": {"mode": "vertical", "itemWidth": 220, "itemHeight": 48, "gap": 8, "maxDevices": 2},
        "elements": [
            {"type": "text", "x": 12, "y": 8, "width": 120, "height": 18, "text": "Devices", "fontSize": 12, "bold": True, "color": "$textPrimary"}
        ],
        "deviceTemplate": [
            {"type": "rect", "x": 0, "y": 0, "width": 220, "height": 48, "cornerRadius": 10, "fill": "$surfaceSubtle"},
            {"type": "text", "x": 10, "y": 8, "width": 120, "height": 16, "text": "{name}", "fontSize": 11, "bold": True, "color": "$textPrimary"},
            {"type": "text", "x": 150, "y": 8, "width": 60, "height": 16, "text": "{percentText}", "fontSize": 11, "bold": True, "color": "$accent"}
        ],
    }
    skin.update(overrides)
    return skin


class SkinDoctorTests(unittest.TestCase):
    def test_builtin_skins_lint_without_errors(self):
        results = [doctor.lint_file(p) for p in sorted(doctor.BUILTIN_SKINS_DIR.glob("*.json")) if p.name != doctor.SKIN_SCHEMA_FILE]
        self.assertGreaterEqual(len(results), 24)
        for res in results:
            self.assertEqual(res["errors"], [], f"{res['file']} had errors: {res['errors']}")

    def test_contrast_math_matches_wcag_extremes(self):
        self.assertAlmostEqual(doctor.contrast_ratio((255, 255, 255), (0, 0, 0)), 21.0, places=4)
        self.assertAlmostEqual(doctor.contrast_ratio((120, 120, 120), (120, 120, 120)), 1.0, places=4)
        self.assertEqual(doctor.parse_hex_color("#112233"), (0x11, 0x22, 0x33, 255))
        self.assertEqual(doctor.parse_hex_color("#11223380"), (0x11, 0x22, 0x33, 0x80))
        self.assertIsNone(doctor.parse_hex_color("not-a-color"))
        self.assertEqual(doctor.composite_over((255, 255, 255, 128), (0, 0, 0)), (128, 128, 128))

    def test_sample_skin_is_clean(self):
        res = doctor.lint_document(_sample_skin(), "doctor-sample.json")
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["warnings"], [])

    def test_low_contrast_text_warns_for_each_appearance(self):
        skin = _sample_skin()
        skin["lightTokens"]["textPrimary"] = "#B0B0B0FF"
        skin["darkTokens"]["textPrimary"] = "#101010FF"
        res = doctor.lint_document(skin, "doctor-sample.json")
        self.assertEqual(res["errors"], [])
        joined = "\n".join(res["warnings"])
        self.assertIn("day appearance", joined)
        self.assertIn("night appearance", joined)
        self.assertIn("text color", joined)

    def test_token_missing_in_one_appearance_warns(self):
        skin = _sample_skin()
        del skin["lightTokens"]["accent"]
        res = doctor.lint_document(skin, "doctor-sample.json")
        self.assertEqual(res["errors"], [])
        joined = "\n".join(res["warnings"])
        self.assertIn("$accent", joined)
        self.assertIn("day appearance", joined)

    def test_geometry_outside_tile_and_canvas_warns(self):
        skin = _sample_skin()
        skin["deviceTemplate"].append(
            {"type": "rect", "x": 200, "y": 30, "width": 40, "height": 30, "fill": "#FFFFFF10"}
        )
        skin["elements"].append(
            {"type": "text", "x": 300, "y": 8, "width": 120, "height": 18, "text": "overflow", "fontSize": 12, "color": "$textPrimary"}
        )
        res = doctor.lint_document(skin, "doctor-sample.json")
        self.assertEqual(res["errors"], [])
        joined = "\n".join(res["warnings"])
        self.assertIn("deviceTemplate[3]", joined)
        self.assertIn("tile bounds", joined)
        self.assertIn("elements[1]", joined)
        self.assertIn("canvas bounds", joined)

    def test_supporter_filename_tier_warning(self):
        res = doctor.lint_document(_sample_skin(id="supporter-sample"), "supporter-sample.json")
        self.assertEqual(res["errors"], [])
        self.assertTrue(any("minTier" in w for w in res["warnings"]))
        res2 = doctor.lint_document(_sample_skin(minTier="supporter", id="plain-sample"), "plain-sample.json")
        self.assertTrue(any("supporter- prefix" in w for w in res2["warnings"]))

    def test_schema_errors_are_reported_and_stop_semantic_lint(self):
        skin = _sample_skin()
        skin["elements"][0]["color"] = "javascript:alert(1)"
        res = doctor.lint_document(skin, "doctor-sample.json")
        self.assertTrue(res["errors"])
        self.assertEqual(res["warnings"], [])

    def test_duplicate_ids_across_files_and_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a.json"
            b = Path(tmp) / "b.json"
            bad = _sample_skin()
            bad["lightTokens"]["textPrimary"] = "#B0B0B0FF"
            a.write_text(json.dumps(_sample_skin(), ensure_ascii=False), encoding="utf-8")
            b.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = doctor.main([str(a), str(b)])
            self.assertEqual(code, 1)
            self.assertIn("duplicate skin id", buf.getvalue())

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = doctor.main(["--strict", str(b)])
            self.assertEqual(code, 1)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = doctor.main(["--json", "--builtin"])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["errors"], 0)
            self.assertGreaterEqual(len(payload["files"]), 24)

    def test_missing_file_and_no_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            with contextlib.redirect_stdout(io.StringIO()):
                code = doctor.main([str(missing)])
            self.assertEqual(code, 1)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(doctor.main([]), 2)


if __name__ == "__main__":
    unittest.main()
