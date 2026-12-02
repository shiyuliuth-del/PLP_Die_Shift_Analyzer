"""Exercise Windows source diagnostics through the launcher and entry point."""
import io
import os
from contextlib import redirect_stderr
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class SourceStartupTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows batch launcher")
    def test_debug_launcher_waits_and_propagates_arguments_and_exit_code(self):
        with tempfile.TemporaryDirectory(prefix="dsa source console ") as folder:
            checkout = Path(folder)
            launcher = checkout / "DieShiftAnalyze_RUN.bat"
            shutil.copyfile(ROOT / launcher.name, launcher)
            (checkout / "main.py").write_text(
                "import sys\nprint(sys.argv[1])\nraise SystemExit(7)\n", encoding="utf-8"
            )
            result = subprocess.run(
                [os.environ["COMSPEC"], "/d", "/c", "call", str(launcher), "sample project"],
                cwd=ROOT,
                env={**os.environ, "DIE_SHIFT_PYTHON": sys.executable, "DSA_DEBUG": "1"},
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
            )
            self.assertEqual(result.returncode, 7, result.stderr)
            self.assertIn("sample project", result.stdout.splitlines())

    def test_source_debug_reports_startup_error_in_the_console_and_file(self):
        with tempfile.TemporaryDirectory() as folder:
            console = io.StringIO()
            message = "KLayout startup probe failed"
            with (
                patch.dict(os.environ, {"DSA_DEBUG": "1"}),
                patch.object(sys, "argv", [str(ROOT / "main.py")]),
                patch("die_shift_studio.frozen_support.hide_owned_console") as hide_console,
                patch("die_shift_studio.frozen_support.prepare_runtime"),
                patch("die_shift_studio.jobs.installation_root", return_value=Path(folder)),
                patch("die_shift_studio.dependencies.verify", side_effect=RuntimeError(message)),
                redirect_stderr(console),
                self.assertRaises(SystemExit) as exit_error,
            ):
                runpy.run_path(str(ROOT / "main.py"), run_name="__main__")
            hide_console.assert_not_called()
            self.assertEqual(exit_error.exception.code, 1)
            self.assertIn(message, console.getvalue())
            self.assertIn(message, (Path(folder) / "startup-error.log").read_text(encoding="utf-8"))
