"""ocean-sport 单元测试（不依赖硬件串口，可直接 python3 -m unittest 运行）。"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if REPO_SRC not in sys.path:
    sys.path.insert(0, REPO_SRC)

from smon import cli, parsers, symbols  # noqa: E402


class TestParsersAndPlugins(unittest.TestCase):
    def test_fmt_bytes(self):
        self.assertEqual(parsers.fmt_bytes(512), "512 B")
        self.assertEqual(parsers.fmt_bytes(2048), "2.0 KB")
        self.assertEqual(parsers.fmt_bytes(2 * 1024 * 1024), "2.00 MB")

    def test_generic_kv_parser_success_and_fail_closed(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            ok = parsers.render_generic_kv(["+STATUS:temp=28.5,mode=run"], use_color=False)
        self.assertTrue(ok)
        self.assertIn("temp", buf.getvalue())
        self.assertIn("28.5", buf.getvalue())

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            ok2 = parsers.render_generic_kv(["plain text without kv"], use_color=False)
        self.assertFalse(ok2)

    def test_load_external_parser_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_file = os.path.join(tmp, "demo_plugin.py")
            with open(plugin_file, "w", encoding="utf-8") as f:
                f.write(
                    "def _demo(lines, use_color):\n"
                    "    print('DEMO_PARSED')\n"
                    "    return True\n"
                    "PARSERS = {'demo.test': _demo}\n"
                )
            parsers.load_external_parsers([tmp])
            fn = parsers.get_parser("demo.test")
            self.assertIsNotNone(fn)
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertTrue(fn(["hello"], False))
            self.assertIn("DEMO_PARSED", buf.getvalue())


class TestCliHelpers(unittest.TestCase):
    def test_resolve_invocation_with_aliases(self):
        cfg = {
            "aliases": {
                "my-log": {"mode": "mon", "profile": "myboard"},
                "my-at": {"mode": "ctl", "profile": "myboard"},
                "my-ports": {"mode": "ports"},
            }
        }
        self.assertEqual(cli.resolve_invocation("smon", cfg), ("mon", None))
        self.assertEqual(cli.resolve_invocation("sctl", cfg), ("ctl", None))
        self.assertEqual(cli.resolve_invocation("sports", cfg), ("ports", None))
        self.assertEqual(cli.resolve_invocation("my-log", cfg), ("mon", "myboard"))
        self.assertEqual(cli.resolve_invocation("my-at", cfg), ("ctl", "myboard"))
        self.assertEqual(cli.resolve_invocation("my-ports", cfg), ("ports", None))

    def test_format_hex_lines(self):
        lines = cli.format_hex_lines(b"\x01\x02AB", "[12:00:00.000] ")
        self.assertEqual(len(lines), 1)
        self.assertIn("01 02 41 42", lines[0])
        self.assertIn("|..AB|", lines[0])

    def test_humanize_by_id(self):
        name = cli.humanize_by_id(["usb-FTDI_FT232R_USB_UART_TEST0001-if00-port0"])
        self.assertEqual(name, "FTDI FT232R USB UART TEST0001")

    def test_noise_filter(self):
        res = cli.compile_patterns([r"^\s*$", r"^HEARTBEAT\b"])
        self.assertTrue(cli.is_noise_line("   ", res))
        self.assertTrue(cli.is_noise_line("HEARTBEAT 123", res))
        self.assertFalse(cli.is_noise_line("ERROR: timeout", res))

    def test_smon_init_local_and_load(self):
        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    cli.cmd_init(["stm32-test", "--baud", "921600", "--by-id", "CP210", "--local"], use_color=False)
                local_path = os.path.join(tmp, ".smon.json")
                self.assertTrue(os.path.isfile(local_path))
                with open(local_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.assertEqual(data["name"], "stm32-test")
                self.assertEqual(data["baud"], 921600)
                self.assertEqual(data["device_prefer_by_id"], ["CP210"])

                prof = cli.load_active_profile(cli_profile=None, forced_default=None)
                self.assertEqual(prof["name"], "stm32-test")
                self.assertEqual(prof["baud"], 921600)
            finally:
                os.chdir(orig_cwd)


class TestSymbolizer(unittest.TestCase):
    def test_disabled_without_valid_elf(self):
        sym = symbols.Symbolizer("/nonexistent/path/firmware.elf")
        self.assertFalse(sym.enabled)
        self.assertEqual(sym.annotate_line("HardFault pc=0x08001234"), [])

    def test_prefix_filter_and_annotate(self):
        with tempfile.NamedTemporaryFile() as tf:
            with mock.patch.object(symbols, "find_addr2line", return_value="/usr/bin/addr2line"):
                sym = symbols.Symbolizer(tf.name, prefixes=["08"])
                self.assertTrue(sym.enabled)
                with mock.patch.object(sym, "resolve", return_value="main @ src/main.c:42") as m_res:
                    notes = sym.annotate_line("HardFault pc=0x08001234 lr=0x20000100")
                    self.assertEqual(notes, ["↳ 0x08001234 => main @ src/main.c:42"])
                    m_res.assert_called_once_with("08001234")


if __name__ == "__main__":
    unittest.main()
