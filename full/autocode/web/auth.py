"""可选登录门（服务器部署用，2026-12-09）。

设环境变量 ``AUTOCODE_FULL_CREDENTIALS=user:pass``（多组用逗号分隔）即启用：
除 ``/login`` 与 ``/api/login`` 外，所有页面与接口都要先登录（会话 cookie
``acf_session``）。不设则完全不启用——本机使用零影响，测试也不用绕。

会话令牌持久化在 ``data/auth_token``（首次启动生成、权限 600），重启不失效。
登录校验用 ``hmac.compare_digest``，用户名不存在也跑一次等长比较，避免计时侧信道。
"""

from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path
from typing import Dict, Optional

COOKIE_NAME = "acf_session"
_TOKEN_FILE: Optional[Path] = None
_token_cache: Optional[str] = None


def _credentials() -> Dict[str, str]:
    raw = os.environ.get("AUTOCODE_FULL_CREDENTIALS", "")
    out: Dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if ":" in part:
            user, _, pwd = part.partition(":")
            if user and pwd:
                out[user] = pwd
    return out


def enabled() -> bool:
    return bool(_credentials())


def bind_token_dir(data_dir: Path) -> None:
    """serve() 启动时调用：令牌落到 data 目录下，重启不失效。"""
    global _TOKEN_FILE, _token_cache
    _TOKEN_FILE = Path(data_dir) / "auth_token"
    _token_cache = None


def token_value() -> str:
    global _token_cache
    if _token_cache:
        return _token_cache
    if _TOKEN_FILE is not None and _TOKEN_FILE.exists():
        _token_cache = _TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not _token_cache:
        _token_cache = secrets.token_hex(32)
        if _TOKEN_FILE is not None:
            _TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            _TOKEN_FILE.write_text(_token_cache, encoding="utf-8")
            try:
                os.chmod(_TOKEN_FILE, 0o600)
            except OSError:  # noqa: BLE001 - Windows/特殊文件系统可能不支持
                pass
    return _token_cache


def cookie_ok(handler) -> bool:
    """Cookie 里的会话令牌与服务端一致才算登录；未启用时恒 True。"""
    if not enabled():
        return True
    for part in str(handler.headers.get("Cookie") or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME and value and hmac.compare_digest(value, token_value()):
            return True
    return False


def verify(user: str, password: str) -> bool:
    expected = _credentials().get(user)
    if not expected:
        # 用户名不存在也做一次空比较，抹平"账号是否存在"的计时差
        hmac.compare_digest(password.encode("utf-8"), b"")
        return False
    return hmac.compare_digest(password.encode("utf-8"), expected.encode("utf-8"))


def login_page() -> str:
    return LOGIN_HTML


LOGIN_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · autoCode</title><style>
body{margin:0;font-family:system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
  background:#F5F7FB;display:flex;align-items:center;justify-content:center;min-height:100vh}
.card{background:#fff;border:1px solid #D4D7E0;border-radius:12px;padding:40px 36px;width:340px;box-shadow:0 2px 12px rgba(8,31,92,.06)}
h1{font-size:22px;color:#081F5C;margin:0 0 4px}
.sub{font-size:13px;color:#737FA1;margin:0 0 24px}
label{display:block;font-size:13px;color:#425C86;margin:12px 0 4px}
input{width:100%;box-sizing:border-box;padding:9px 12px;border:1px solid #C5CFE8;border-radius:8px;font-size:15px}
input:focus{outline:none;border-color:#334EAC}
button{width:100%;margin-top:20px;padding:10px;background:#334EAC;color:#fff;border:0;border-radius:8px;font-size:16px;font-weight:bold;cursor:pointer}
button:hover{background:#2A3F8F}
#msg{color:#b91c1c;font-size:13px;margin-top:12px;min-height:18px;text-align:center}
</style></head><body><div class="card">
<h1>autoCode</h1><p class="sub">题库工作台 · 请登录</p>
<form onsubmit="return go()">
<label>账号</label><input id="u" autocomplete="username">
<label>密码</label><input id="p" type="password" autocomplete="current-password">
<button type="submit">登 录</button><div id="msg"></div></form></div>
<script>
async function go(){
  const msg=document.getElementById('msg'); msg.textContent='';
  try{
    const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({user:document.getElementById('u').value.trim(),password:document.getElementById('p').value})});
    if(r.ok){location.href='/';return;}
    msg.textContent=(await r.json()).error||'登录失败';
  }catch(e){msg.textContent='网络错误：'+e.message;}
  return false;
}
</script></body></html>
"""
