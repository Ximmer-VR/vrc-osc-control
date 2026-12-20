# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import ast
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "set_build_version.py"


class BuildVersionTests(unittest.TestCase):
    def run_generator(self, source, ref_type, ref_name="", sha=""):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "osc_control_app.py"
            path.write_text(source, encoding="utf-8")
            env = os.environ.copy()
            env.update(GITHUB_REF_TYPE=ref_type, GITHUB_REF_NAME=ref_name, GITHUB_SHA=sha)
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(path)],
                env=env,
                capture_output=True,
                text=True,
            )
            return result, path.read_text(encoding="utf-8")

    def test_tag_is_embedded_as_a_python_string(self):
        result, source = self.run_generator(
            'APP_VERSION = "development"\n', "tag", "v1.2.3-rc.1"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ast.literal_eval(ast.parse(source).body[0].value), "1.2.3-rc.1")

    def test_branch_build_uses_commit_sha(self):
        result, source = self.run_generator(
            'APP_VERSION = "development"\n', "branch", "main", "0123456789abcdef" * 2 + "01234567"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ast.literal_eval(ast.parse(source).body[0].value), "development-0123456")

    def test_application_module_version_can_be_stamped(self):
        app_module = Path(__file__).resolve().parents[1] / "src" / "osc_control_app.py"
        result, source = self.run_generator(
            app_module.read_text(encoding="utf-8"), "tag", "v1.2.3"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        version = next(
            node for node in ast.parse(source).body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "APP_VERSION" for target in node.targets)
        )
        self.assertEqual(ast.literal_eval(version.value), "1.2.3")

    def test_invalid_input_fails_without_modifying_source(self):
        for source, ref_type, ref_name, sha in (
            ('APP_VERSION = "development"\n', "tag", "v", ""),
            ('APP_VERSION = "development"\n', "branch", "main", ""),
            ("pass\n", "tag", "v1.2.3", ""),
            ('APP_VERSION = "a"\nAPP_VERSION = "b"\n', "tag", "v1.2.3", ""),
        ):
            with self.subTest(source=source, ref_type=ref_type):
                result, updated = self.run_generator(source, ref_type, ref_name, sha)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(updated, source)


if __name__ == "__main__":
    unittest.main()
