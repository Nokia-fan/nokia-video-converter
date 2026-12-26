import runpy
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class CliTests(unittest.TestCase):
    def test_help_with_tk_installed_does_not_open_window(self):
        class Tk:
            def __init__(self):
                raise AssertionError("命令行参数不应启动图形界面")

        tkinter = SimpleNamespace(Tk=Tk, filedialog=None, messagebox=None, ttk=None)
        script = Path(__file__).with_name("nokia_video_converter.py")
        output = StringIO()
        with patch.dict(sys.modules, tkinter=tkinter), patch.object(sys, "argv", [str(script), "--help"]):
            with redirect_stdout(output), self.assertRaises(SystemExit) as result:
                runpy.run_path(str(script), run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        self.assertIn("--output-dir", output.getvalue())
