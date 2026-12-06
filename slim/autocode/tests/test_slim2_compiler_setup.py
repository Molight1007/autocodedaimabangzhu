"""compiler_setup 单测：kv 持久化、环境变量恢复、winget 候选扫描。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from autocode.engine.runner import compilers
from autocode.slim2 import compiler_setup, config
from autocode.store.db import Database


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(Path(self._tmp.name) / "slim2.db")
        self.db.connect().executescript(config.SCHEMA_FILE.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()
        for key in compiler_setup._ENV_KEYS.values():
            os.environ.pop(key, None)
        compilers.invalidate_probe_cache()


class CompilerSetupTests(_Base):
    def test_kv_roundtrip(self) -> None:
        self.assertEqual(compiler_setup._kv_get(self.db, "cpp_compiler_path"), "")
        compiler_setup._kv_set(self.db, "cpp_compiler_path", r"D:\x\g++.exe")
        self.assertEqual(
            compiler_setup._kv_get(self.db, "cpp_compiler_path"), r"D:\x\g++.exe"
        )
        # 覆盖写
        compiler_setup._kv_set(self.db, "cpp_compiler_path", r"D:\y\g++.exe")
        self.assertEqual(
            compiler_setup._kv_get(self.db, "cpp_compiler_path"), r"D:\y\g++.exe"
        )

    def test_apply_saved_env_restores_path(self) -> None:
        exe = Path(self._tmp.name) / "g++.exe"
        exe.write_text("fake")
        compiler_setup._kv_set(self.db, "cpp_compiler_path", str(exe))
        compiler_setup.apply_saved_env(self.db)
        self.assertEqual(os.environ.get("AUTOCODE_CPP_COMPILER"), str(exe))

    def test_apply_saved_env_skips_missing_file(self) -> None:
        compiler_setup._kv_set(
            self.db, "cpp_compiler_path", str(Path(self._tmp.name) / "nope.exe")
        )
        compiler_setup.apply_saved_env(self.db)
        self.assertNotIn("AUTOCODE_CPP_COMPILER", os.environ)

    def test_status_shape(self) -> None:
        result = compiler_setup.status(self.db)
        for key in ("cpp", "c", "saved", "winget", "installing", "phase",
                    "progress", "log_tail"):
            self.assertIn(key, result)

    def test_mirror_urls_default_appends_origin(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AUTOCODE_GH_MIRROR", None)
            urls = compiler_setup._mirror_urls()
        self.assertTrue(urls[-1].startswith("https://github.com/"))
        self.assertTrue(urls[-1].endswith(compiler_setup.WINLIBS_ASSET))
        self.assertGreaterEqual(len(urls), 2)  # 至少一个镜像 + 原链

    def test_mirror_urls_env_override(self) -> None:
        env = {"AUTOCODE_GH_MIRROR": "https://m1.example, https://m2.example/"}
        with mock.patch.dict(os.environ, env):
            urls = compiler_setup._mirror_urls()
        self.assertEqual(len(urls), 3)
        self.assertTrue(urls[0].startswith("https://m1.example/https://github.com/"))
        self.assertTrue(urls[1].startswith("https://m2.example/https://github.com/"))
        self.assertTrue(urls[2].startswith("https://github.com/"))

    def test_locate_persists_when_found(self) -> None:
        exe = Path(self._tmp.name) / "g++.exe"
        exe.write_text("fake")
        info = compilers.CompilerInfo(family="g++", path=str(exe), version="fake 1")
        with mock.patch.object(compilers, "probe_compiler", return_value=info), \
                mock.patch.object(compiler_setup, "probe_compiler", return_value=info):
            result = compiler_setup.locate_compiler(self.db)
        self.assertEqual(result["cpp"]["path"], str(exe))
        self.assertEqual(
            compiler_setup._kv_get(self.db, "cpp_compiler_path"), str(exe)
        )
        self.assertEqual(os.environ.get("AUTOCODE_CPP_COMPILER"), str(exe))

    def test_winget_candidates_scans_packages_dir(self) -> None:
        appdata = Path(self._tmp.name) / "appdata"
        pkg = appdata / "Microsoft" / "WinGet" / "Packages" / "BrechtSanders.WinLibs"
        (pkg / "bin").mkdir(parents=True)
        (pkg / "bin" / "g++.exe").write_text("fake")
        # 干扰项：不含关键词的包不扫
        other = appdata / "Microsoft" / "WinGet" / "Packages" / "SomeApp"
        (other / "bin").mkdir(parents=True)
        (other / "bin" / "g++.exe").write_text("fake")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(appdata)}):
            found = compilers._winget_candidates(("g++.exe",))
        self.assertEqual(found, [str(pkg / "bin" / "g++.exe")])


if __name__ == "__main__":
    unittest.main()
