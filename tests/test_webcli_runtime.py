import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import webcli_runtime


class WebcliRuntimeTests(unittest.TestCase):
    def test_build_webcli_env_forces_background_and_strips_node_options(self):
        with patch.dict(os.environ, {"NODE_OPTIONS": "--inspect", "WEBCLI_WINDOW": "foreground"}, clear=False):
            env = webcli_runtime.build_webcli_env()
        self.assertEqual(env["WEBCLI_WINDOW"], "background")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
        self.assertNotIn("NODE_OPTIONS", env)

    def test_domain_session_is_deterministic_and_isolated(self):
        tb = webcli_runtime.domain_session("job 2026/按摩梳", "taobao")
        dy = webcli_runtime.domain_session("job 2026/按摩梳", "douyin")
        rb = webcli_runtime.domain_session("job 2026/按摩梳", "riskbird")
        self.assertNotEqual(tb, dy)
        self.assertNotEqual(tb, rb)
        self.assertRegex(tb, r"^[a-z0-9_-]{6,48}$")
        self.assertEqual(tb, webcli_runtime.domain_session("job 2026/按摩梳", "taobao"))

    def test_resolve_webcli_command_prefers_env_override_and_preload(self):
        with tempfile.TemporaryDirectory() as directory:
            main_js = Path(directory) / "main.js"
            preload = Path(directory) / "webcli-preload.mjs"
            main_js.write_text("// main", encoding="utf-8")
            preload.write_text("// preload", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"WEBCLI_MAIN_JS": str(main_js), "WEBCLI_PRELOAD_MJS": str(preload)},
                clear=False,
            ), patch("webcli_runtime.shutil.which", return_value="/usr/bin/node"):
                cmd = webcli_runtime.resolve_webcli_command(allow_o2_fallback=False)
        self.assertEqual(cmd[0], "/usr/bin/node")
        self.assertEqual(cmd[1], "--import")
        self.assertTrue(cmd[2].startswith("file:///"))
        self.assertEqual(cmd[3], str(main_js))

    def test_resolve_webcli_command_resolves_windows_shim_without_cmd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pkg = root / "node_modules" / "@jd" / "webcli"
            entry = pkg / "dist" / "src" / "main.js"
            entry.parent.mkdir(parents=True)
            entry.write_text("// entry", encoding="utf-8")
            (pkg / "package.json").write_text(
                json.dumps({"name": "@jd/webcli", "bin": {"webcli": "dist/src/main.js"}}),
                encoding="utf-8",
            )
            fake_shim = str(root / "webcli.cmd")

            def fake_which(name):
                if name == "webcli":
                    return fake_shim
                if name == "node":
                    return r"C:\Node\node.exe"
                return None

            with patch.dict(os.environ, {}, clear=False), \
                 patch.object(os, "name", "nt"), \
                 patch("webcli_runtime.shutil.which", side_effect=fake_which), \
                 patch("webcli_runtime.discover_preload_mjs", return_value=None):
                os.environ.pop("WEBCLI_MAIN_JS", None)
                os.environ.pop("WEBCLI_PRELOAD_MJS", None)
                cmd = webcli_runtime.resolve_webcli_command(allow_o2_fallback=False)
        self.assertEqual(cmd, [r"C:\Node\node.exe", str(entry.resolve())])

    def test_resolve_webcli_command_raises_when_missing_and_no_fallback(self):
        with patch.dict(os.environ, {}, clear=False), \
             patch("webcli_runtime.shutil.which", return_value=None):
            os.environ.pop("WEBCLI_MAIN_JS", None)
            with self.assertRaises(webcli_runtime.WebcliUnavailableError):
                webcli_runtime.resolve_webcli_command(allow_o2_fallback=False)
            self.assertEqual(
                webcli_runtime.resolve_webcli_command(allow_o2_fallback=True),
                ["o2", "launch", "webcli"],
            )

    def test_run_webcli_unwraps_session_data_envelope(self):
        fake_completed = Mock(
            returncode=0,
            stdout=json.dumps({"session": "s1", "data": {"ok": True, "count": 3}}),
            stderr="",
        )
        with patch("webcli_runtime.resolve_webcli_command", return_value=["node", "main.js"]), \
             patch("webcli_runtime.subprocess.run", return_value=fake_completed):
            payload = webcli_runtime.run_webcli(["browser", "s1", "eval", "1+1"])
        self.assertEqual(payload, {"ok": True, "count": 3})

    def test_arun_webcli_async_unwraps_envelope(self):
        fake_proc = AsyncMock()
        fake_proc.returncode = 0
        fake_proc.communicate = AsyncMock(
            return_value=(json.dumps({"session": "s1", "data": [1, 2]}).encode("utf-8"), b"")
        )
        with patch("webcli_runtime.resolve_webcli_command", return_value=["node", "main.js"]), \
             patch("webcli_runtime.asyncio.create_subprocess_exec", AsyncMock(return_value=fake_proc)):
            payload = asyncio.run(webcli_runtime.arun_webcli(["browser", "s1", "eval", "[]"]))
        self.assertEqual(payload, [1, 2])


if __name__ == "__main__":
    unittest.main()
