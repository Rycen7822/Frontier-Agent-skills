"""Check the native Antigravity (agy) plugin directory, builder, and isolated CLI lifecycle."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import build_agy_plugin  # noqa: E402
from _bundle_hash import MANUAL_SKILL_IDS  # noqa: E402


FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)
CHECKED_IN_PLUGIN = ROOT / "plugins" / "frontier-engineering"


class AgyPluginTests(unittest.TestCase):
    def _run_agy(self, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(
            ["agy", "plugin", *args],
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        return completed

    def test_manifest_uses_documented_agy_fields_and_binds_source_version(self) -> None:
        source = json.loads((ROOT / "bundle-manifest.json").read_text(encoding="utf-8"))
        manifest = build_agy_plugin.render_manifest(ROOT)
        self.assertEqual("frontier-engineering", manifest["name"])
        self.assertEqual(source["bundle_version"], manifest["version"])
        self.assertLessEqual(set(manifest), build_agy_plugin.DOCUMENTED_FIELDS)
        rendered = build_agy_plugin._rendered_bytes(manifest).decode("utf-8")
        for pattern in build_agy_plugin.LOCAL_PATH_PATTERNS:
            self.assertIsNone(pattern.search(rendered))

    def test_checked_in_plugin_directory_matches_source_bundle(self) -> None:
        summary = build_agy_plugin.build(ROOT, CHECKED_IN_PLUGIN, check=True)
        self.assertTrue(summary["ok"])
        self.assertEqual(16, summary["skill_count"])
        checked_cli = subprocess.run(
            [sys.executable, "-B", "scripts/build_agy_plugin.py", "--check"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(0, checked_cli.returncode, checked_cli.stdout + checked_cli.stderr)

    def test_build_flattens_all_skills_enforces_limits_and_is_deterministic(self) -> None:
        source = json.loads((ROOT / "bundle-manifest.json").read_text(encoding="utf-8"))
        expected_ids = {item["id"] for item in source["skills"]}

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            first_out, first_zip = work / "first" / "frontier-engineering", work / "first.zip"
            second_out, second_zip = work / "second" / "frontier-engineering", work / "second.zip"

            first = build_agy_plugin.build(ROOT, first_out, first_zip)
            second = build_agy_plugin.build(ROOT, second_out, second_zip)

            self.assertEqual(16, first["skill_count"])
            self.assertEqual(first["plugin_tree_hash"], second["plugin_tree_hash"])
            self.assertEqual(first_zip.read_bytes(), second_zip.read_bytes())

            staged_dirs = {entry.name for entry in (first_out / "skills").iterdir()}
            self.assertEqual(expected_ids, staged_dirs)
            self.assertTrue((first_out / "skills" / "improve-docs" / "references" / "humanizer-patterns.md").is_file())

            for skill_id in sorted(expected_ids):
                with self.subTest(skill=skill_id):
                    match = FRONTMATTER.fullmatch((first_out / "skills" / skill_id / "SKILL.md").read_text(encoding="utf-8"))
                    self.assertIsNotNone(match)
                    frontmatter = yaml.safe_load(match.group(1))
                    self.assertLessEqual(len(match.group(2).encode("utf-8")), build_agy_plugin.AGY_MAX_SKILL_BODY_BYTES)
                    self.assertIs(skill_id in MANUAL_SKILL_IDS, frontmatter.get("disable-model-invocation") is True)

            with self.assertRaises(ValueError):
                build_agy_plugin.build(ROOT, first_out)

    @unittest.skipUnless(shutil.which("agy"), "agy CLI is not installed on PATH")
    def test_agy_cli_validates_and_installs_checked_in_plugin_directly(self) -> None:
        source = json.loads((ROOT / "bundle-manifest.json").read_text(encoding="utf-8"))
        expected_ids = sorted(item["id"] for item in source["skills"])

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            fake_home = work / "home"
            fake_home.mkdir()
            env = {**os.environ, "HOME": str(fake_home)}

            checked = build_agy_plugin.build(ROOT, CHECKED_IN_PLUGIN, check=True, validate_cli=True)
            built_zip = build_agy_plugin.build(ROOT, work / "staged", work / "frontier-engineering.zip", validate_cli=True)
            for report in (checked["cli_validation"], built_zip["archive_cli_validation"]):
                self.assertEqual(16, report["components"]["skills"])
                self.assertEqual([], [f for f in report.get("findings", []) if f.get("severity") != "note"], report)

            self._run_agy(["install", str(CHECKED_IN_PLUGIN)], env)
            plugins = json.loads(self._run_agy(["list", "--json"], env).stdout)
            matches = [item for item in plugins if item.get("name") == "frontier-engineering"]
            self.assertEqual(1, len(matches), plugins)
            self.assertTrue(matches[0]["enabled"])
            self.assertEqual(source["bundle_version"], matches[0]["version"])
            self.assertEqual(expected_ids, sorted(matches[0]["skills"]))

            self._run_agy(["uninstall", "frontier-engineering"], env)
            after = json.loads(self._run_agy(["list", "--json"], env).stdout)
            self.assertEqual([], [item for item in after if item.get("name") == "frontier-engineering"])


if __name__ == "__main__":
    unittest.main()
