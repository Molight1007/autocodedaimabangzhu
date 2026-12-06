"""编译器自动寻找与安装（C/C++，验证代码与对抗数据都依赖）。

能力：
- locate：清缓存重扫（PATH → 常见安装位 → winget 便携包目录），找到就
  持久化到 app_settings 并注入 AUTOCODE_CPP_COMPILER / AUTOCODE_C_COMPILER，
  服务重启后由 apply_saved_env 恢复。
- install：**镜像直链优先**——WinLibs 便携 zip 走 gh 加速镜像下载（实测
  ghfast.top ~1MB/s，直连/winget 原链只有几十 KB），sha256 校验后解压到
  `data/compilers/`，自动注册；全部镜像失败才回退 winget（慢，但不用挑网）。
  后台线程跑，进度经 status() 轮询；装不上不崩，日志留在状态里。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import threading
import urllib.request
import zipfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from ..engine.runner.compilers import (
    invalidate_probe_cache,
    probe_compiler,
)
from . import config

#: winget 包 ID（回退路径用）：WinLibs（GCC + MinGW-w64 便携版）
WINGET_PACKAGE_ID = "BrechtSanders.WinLibs.POSIX.UCRT"

#: 镜像直链目标：GCC-only x86_64 UCRT 构建（264MB，无 LLVM，解压 ~1GB）。
#: 资产名与 sha256 来自 release 16.2.0posix-23.1.3-14.0.0-ucrt-r3 官方清单，
#: 换版本时三处（TAG/ASSET/SHA256）要一起改。
WINLIBS_TAG = "16.2.0posix-23.1.3-14.0.0-ucrt-r3"
WINLIBS_ASSET = "winlibs-x86_64-posix-seh-gcc-16.2.0-mingw-w64ucrt-14.0.0-r3.zip"
WINLIBS_SHA256 = "3c69305081e4a647144339a936244fcf7d3d9e558319e1ad7be2cd2886d4b6a1"
WINLIBS_URL = (
    f"https://github.com/brechtsanders/winlibs_mingw/releases/download/"
    f"{WINLIBS_TAG}/{WINLIBS_ASSET}"
)
#: gh 加速镜像，按 2026-12-06 实测速度排序；AUTOCODE_GH_MIRROR 可覆盖。
#: 末尾恒追加 github 原链兜底（用户自己挂了代理时它反而最快）。
DEFAULT_GH_MIRRORS = ("https://ghfast.top", "https://gh-proxy.com")

#: winget 安装进程超时（秒）：留足下载余量
INSTALL_TIMEOUT_S = 30 * 60

_KEYS = {"g++": "cpp_compiler_path", "gcc": "c_compiler_path"}
_ENV_KEYS = {"g++": "AUTOCODE_CPP_COMPILER", "gcc": "AUTOCODE_C_COMPILER"}

_install_lock = threading.Lock()
_install_state: Dict[str, Any] = {
    "running": False,
    "phase": "",        # downloading / installing / winget / done / error
    "progress": 0.0,    # 下载百分比（0-100；非下载阶段无意义）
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
        progress = float(_install_state["progress"])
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
        "progress": progress,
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


# ── 镜像直链下载 ─────────────────────────────────────────────────────────────

def _mirror_urls() -> list:
    raw = os.environ.get("AUTOCODE_GH_MIRROR", "").strip()
    mirrors = [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
    if not mirrors:
        mirrors = list(DEFAULT_GH_MIRRORS)
    urls = [f"{m}/{WINLIBS_URL}" for m in mirrors]
    urls.append(WINLIBS_URL)  # 原链兜底（用户挂了代理时最快）
    return urls


def _log_line(text: str) -> None:
    for line in str(text).splitlines():
        _install_state["log"].append(line.rstrip())


def _download_winlibs(dest: Path) -> None:
    """按镜像顺序下载 zip 到 dest；sha256 校验通过才落盘。全失败抛异常。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(".zip.part")
    last_error = ""
    for url in _mirror_urls():
        host = url.split("/https://", 1)[0] or "github 原链"
        with _install_lock:
            _install_state["phase"] = "downloading"
            _log_line(f"[autocode] 尝试下载：{host}")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "autocode-slim2"})
            with urllib.request.urlopen(req, timeout=60) as resp, \
                    open(part, "wb") as f:
                total = int(resp.headers.get("Content-Length") or 0)
                got = 0
                while True:
                    chunk = resp.read(512 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if total:
                        with _install_lock:
                            _install_state["progress"] = round(got / total * 100, 1)
            size = part.stat().st_size
            if size < 10 * 1024 * 1024:
                raise RuntimeError(f"下载不完整（只有 {size} 字节）")
            digest = hashlib.sha256(part.read_bytes()).hexdigest()
            if digest != WINLIBS_SHA256:
                raise RuntimeError("sha256 不符（下载源可能被篡改），已丢弃")
            part.replace(dest)
            with _install_lock:
                _install_state["progress"] = 100.0
                _log_line(f"[autocode] 下载完成：{size / 1e6:.0f} MB，校验通过")
            return
        except Exception as exc:  # noqa: BLE001 —— 换下一个源
            last_error = str(exc)[:150]
            with _install_lock:
                _log_line(f"[autocode] {host} 失败：{last_error}")
            part.unlink(missing_ok=True)
    raise RuntimeError(f"全部下载源均失败（最后错误：{last_error}）")


def _register_extracted(db: Any) -> bool:
    """解压目录里找 g++/gcc 并注册（持久化 + 注入 env）。"""
    invalidate_probe_cache()
    cpp = probe_compiler("g++")
    if cpp is None:
        return False
    _persist(db, "g++", cpp.path)
    cc = probe_compiler("gcc")
    if cc is not None:
        _persist(db, "gcc", cc.path)
    return True


def _download_install(db: Any) -> None:
    """镜像直链 → 校验 → 解压 → 注册。失败抛异常由上层决定是否回退 winget。"""
    dest = Path(config.COMPILER_DIR) / WINLIBS_ASSET
    if dest.exists():
        with _install_lock:
            _log_line("[autocode] 本地已有安装包，跳过下载")
    else:
        _download_winlibs(dest)
    with _install_lock:
        _install_state["phase"] = "installing"
        _install_state["progress"] = 0.0
        _log_line("[autocode] 正在解压（约 1GB，需要一两分钟）…")
    target = Path(config.COMPILER_DIR) / "winlibs"
    with zipfile.ZipFile(dest) as archive:
        archive.extractall(target)
    if not _register_extracted(db):
        raise RuntimeError("解压完成但没有找到可用的 g++")


# ── winget 回退 ──────────────────────────────────────────────────────────────

def _winget_install() -> None:
    winget = shutil.which("winget") or str(
        Path(os.environ.get("LOCALAPPDATA") or "")
        / "Microsoft" / "WindowsApps" / "winget.exe"
    )
    argv = [
        winget, "install", "-e", "--id", WINGET_PACKAGE_ID,
        "--accept-package-agreements", "--accept-source-agreements",
        "--disable-interactivity",
    ]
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


# ── 安装总入口 ───────────────────────────────────────────────────────────────

def _install_thread(db: Any) -> None:
    try:
        try:
            _download_install(db)
        except Exception as exc:  # noqa: BLE001 —— 镜像全挂才回退 winget
            if not winget_available():
                raise
            with _install_lock:
                _log_line(f"[autocode] 镜像下载失败（{exc}），回退 winget 原链（较慢）")
                _install_state["phase"] = "winget"
            _winget_install()
            invalidate_probe_cache()
            if not _register_extracted(db):
                raise RuntimeError("winget 报成功但没找到 g++（见日志）")
            with _install_lock:
                _install_state["running"] = False
                _install_state["phase"] = "done"
                _log_line("[autocode] winget 安装完成，编译器已就位")
            return
        with _install_lock:
            _install_state["running"] = False
            _install_state["phase"] = "done"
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
    with _install_lock:
        _install_state.update(
            running=True, phase="downloading", error="", progress=0.0,
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        _install_state["log"].clear()
        _log_line(
            f"[autocode] 开始安装 GCC 16.2.0（{WINLIBS_ASSET}，264MB，"
            "走加速镜像，预计 5 分钟左右）"
        )
    threading.Thread(
        target=_install_thread, args=(db,), daemon=True, name="compiler-install"
    ).start()
    return status(db)
