"""编译器自动寻找与安装（C/C++，验证代码与对抗数据都依赖）。

能力：
- locate：清缓存重扫（PATH → 常见安装位 → winget 便携包目录），找到就
  持久化到 app_settings 并注入 AUTOCODE_CPP_COMPILER / AUTOCODE_C_COMPILER，
  服务重启后由 apply_saved_env 恢复。
- install：winget 装 WinLibs（便携 zip，用户级、免管理员），后台线程跑，
  进度经 status() 轮询；装完自动 locate。装不上不崩，日志留在状态里。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from ..engine.runner.compilers import (
    invalidate_probe_cache,
    probe_compiler,
)

#: winget 包 ID：WinLibs（GCC + MinGW-w64 便携版，zip 安装到用户目录）
WINGET_PACKAGE_ID = "BrechtSanders.WinLibs.POSIX.UCRT"

#: 安装进程超时（秒）：下载 200MB 级压缩包要留足余量
INSTALL_TIMEOUT_S = 30 * 60

_KEYS = {"g++": "cpp_compiler_path", "gcc": "c_compiler_path"}
_ENV_KEYS = {"g++": "AUTOCODE_CPP_COMPILER", "gcc": "AUTOCODE_C_COMPILER"}

_install_lock = threading.Lock()
_install_state: Dict[str, Any] = {
    "running": False,
    "phase": "",       # installing / done / error
    "log": deque(maxlen=120),
    "started_at": "",
    "error": "",
}


# ── app_settings kv ─────────────────────────────────────────────────────────

def _kv_get(db: Any, key: str) -> str:
    try:
        row = db.query_one("SELECT value FROM app_settings WHERE key=?", (key,))
        return str(row["value"]) if row else ""
    except Exception:  # noqa: BLE001 —— 老库没这张表时静默
        return ""


def _kv_set(db: Any, key: str, value: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value, updated_at) VALUES(?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
            " updated_at=excluded.updated_at",
            (key, value, now),
        )


# ── 环境变量应用 ─────────────────────────────────────────────────────────────

def _apply_env(family: str, path: str) -> None:
    if path and Path(path).exists():
        os.environ[_ENV_KEYS[family]] = path


def apply_saved_env(db: Any) -> None:
    """服务启动时恢复上次保存的编译器路径（不重扫，快）。"""
    for family, key in _KEYS.items():
        saved = _kv_get(db, key)
        if saved:
            _apply_env(family, saved)


def _persist(db: Any, family: str, path: str) -> None:
    _kv_set(db, _KEYS[family], path)
    _apply_env(family, path)


# ── 状态 / 检测 ──────────────────────────────────────────────────────────────

def winget_available() -> bool:
    return bool(
        shutil.which("winget")
        or (Path(os.environ.get("LOCALAPPDATA") or "")
            / "Microsoft" / "WindowsApps" / "winget.exe").exists()
    )


def status(db: Any) -> Dict[str, Any]:
    with _install_lock:
        installing = bool(_install_state["running"])
        phase = str(_install_state["phase"])
        error = str(_install_state["error"])
        log_tail = list(_install_state["log"])[-25:]
    cpp = probe_compiler("g++")
    cc = probe_compiler("gcc")
    return {
        "cpp": cpp.to_dict() if cpp else None,
        "c": cc.to_dict() if cc else None,
        "saved": {f: _kv_get(db, k) for f, k in _KEYS.items() if _kv_get(db, k)},
        "winget": winget_available(),
        "installing": installing,
        "phase": phase,
        "error": error,
        "log_tail": log_tail,
    }


def locate_compiler(db: Any) -> Dict[str, Any]:
    """清缓存重扫全部候选位；找到就持久化并注入环境变量。"""
    invalidate_probe_cache()
    for family in ("g++", "gcc"):
        info = probe_compiler(family)
        if info is not None:
            _persist(db, family, info.path)
    return status(db)


# ── 自动安装 ────────────────────────────────────────────────────────────────

def _log_line(text: str) -> None:
    for line in str(text).splitlines():
        _install_state["log"].append(line.rstrip())


def _install_thread(db_provider) -> None:  # noqa: ANN001 —— 传 _db 闭包
    """winget 安装全程；结束（无论成败）都重扫并落状态。"""
    winget = shutil.which("winget") or str(
        Path(os.environ.get("LOCALAPPDATA") or "")
        / "Microsoft" / "WindowsApps" / "winget.exe"
    )
    argv = [
        winget, "install", "-e", "--id", WINGET_PACKAGE_ID,
        "--accept-package-agreements", "--accept-source-agreements",
        "--disable-interactivity",
    ]
    try:
        creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=creationflags,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            _log_line(line)
        rc = proc.wait(timeout=INSTALL_TIMEOUT_S)
        if rc != 0:
            raise RuntimeError(f"winget 退出码 {rc}")
        result = locate_compiler(db_provider())
        if result["cpp"] is None:
            raise RuntimeError("winget 报成功但没找到 g++（见日志）")
        with _install_lock:
            _install_state["running"] = False
            _install_state["phase"] = "done"
            _log_line("[autocode] 安装完成，编译器已就位")
    except Exception as exc:  # noqa: BLE001 —— 失败信息要给人看
        with _install_lock:
            _install_state["running"] = False
            _install_state["phase"] = "error"
            _install_state["error"] = str(exc)[:200]
            _log_line(f"[autocode] 安装失败：{exc}")


def start_install(db: Any) -> Dict[str, Any]:
    """启动后台安装；已在装或已有编译器时不重复跑（幂等）。"""
    with _install_lock:
        if _install_state["running"]:
            return status(db)
    if probe_compiler("g++") is not None:
        return {**status(db), "error": "编译器已经可用，不需要安装"}
    if not winget_available():
        return {**status(db), "error": "本机没有 winget，请手动安装 MinGW-w64 后点「重新检测」"}
    with _install_lock:
        _install_state.update(
            running=True, phase="installing", error="",
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        _install_state["log"].clear()
        _log_line(f"[autocode] 开始安装 {WINGET_PACKAGE_ID}（约 200MB，视网速几分钟）")
    threading.Thread(
        target=_install_thread, args=(lambda: db,), daemon=True, name="compiler-install"
    ).start()
    return status(db)


def install_started_at() -> str:
    with _install_lock:
        return str(_install_state["started_at"])
