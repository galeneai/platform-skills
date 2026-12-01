"""The skill version and its Core release agree everywhere they are written."""

from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SKILL_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_ROOT.parents[1]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

import validate  # noqa: E402
from _support import CORE_BASELINE, baseline_drift, load_json  # noqa: E402

LOCK = load_json(SKILL_ROOT / "references" / "contracts" / "snapshot-lock.json")
MANIFESTS = ("plugin.json", ".codex-plugin/plugin.json", "package.json")


class VersionReferences(unittest.TestCase):
    def test_every_manifest_and_document_names_the_same_versions(self):
        skill, core = LOCK["skill_version"], LOCK["core_release"]
        frontmatter = (SKILL_ROOT / "SKILL.md").read_text().split("---")[1]
        self.assertIn(f'version: "{skill}"', frontmatter)
        self.assertIn(f'core-release: "{core}"', frontmatter)
        for name in MANIFESTS:
            with self.subTest(manifest=name):
                self.assertEqual(json.loads((REPO_ROOT / name).read_text())["version"], skill)
        claude = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text())["plugins"][0]
        codex = json.loads((REPO_ROOT / ".codex-plugin" / "plugin.json").read_text())
        pi = json.loads((REPO_ROOT / "package.json").read_text())["pi"]
        self.assertEqual(claude["version"], skill)
        # Each plugin ships this skill only: another skill under skills/ needs its own plugin entry.
        self.assertEqual((claude["skills"], codex["skills"], pi["skills"]),
                         (["./skills/galeneai-faber"], "./skills/galeneai-faber", ["./skills/galeneai-faber"]))
        table = (SKILL_ROOT / "references" / "core-compatibility.md").read_text()
        first_row = re.search(r"^\| (\d+\.\d+\.\d+) \| (\S+) and later \d+\.x \| `(\w+)` .*tag `(\S+)` \|$", table, re.M)
        self.assertEqual(first_row.groups(), (skill, core, LOCK["source"]["commit"][:10], f"v{skill}"))
        self.assertIn(f"The current skill version is **{skill}**, written for Core **{core}**", (REPO_ROOT / "README.md").read_text())

    def test_only_an_older_or_later_major_target_core_is_a_warning(self):
        for target, expected in (("2.0.7", None), ("2.0.7rc2", None), ("2.0.12", None), ("2.3.0", None),
                                 ("0.0.0+dev", None), ("unknown", None),
                                 ("2.0.6", "is older"), ("1.4.0", "is older"), ("3.0.0", "is a later major")):
            with self.subTest(target=target):
                warning = baseline_drift(target)
                if expected is None:
                    self.assertIsNone(warning)
                else:
                    self.assertIn(f"target Core {target} {expected}", warning)
                    self.assertIn(f"Faber {LOCK['skill_version']} is written for Core {LOCK['core_release']}", warning)

    def test_validate_target_url_warns_on_an_older_core_and_is_silent_on_a_newer_one(self):
        manifest = load_json(SKILL_ROOT / "references" / "contracts" / "examples" / "team-notes-manifest.json")
        manifest["app"]["requires_core"] = CORE_BASELINE
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "galene-app.json"
            path.write_text(json.dumps(manifest))
            for target, warned in (("2.0.12", False), ("2.0.6", True)):
                stderr = io.StringIO()
                with self.subTest(target=target), \
                     patch("sys.argv", ["validate.py", str(path), "--target-url", "https://core.example"]), \
                     patch("install.request_json", return_value={"openapi": "3.1.0", "info": {"version": target}}), \
                     patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", stderr):
                    self.assertEqual(validate.main(), 0)
                self.assertEqual("WARN: target Core" in stderr.getvalue(), warned)


if __name__ == "__main__":
    unittest.main()
