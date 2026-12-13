"""可选登录门（服务器部署用，2026-12-09；2026-12-12 加角色）。

设环境变量 ``AUTOCODE_FULL_CREDENTIALS=user:pass[:role],...`` 即启用：
除 ``/login`` 与 ``/api/login`` 外，所有页面与接口都要先登录（会话 cookie
``acf_session``）。不设则完全不启用——本机使用零影响，测试也不用绕。

角色：
- ``admin``（缺省）—— 可新建题库、可增删永久库的题；
- ``user`` —— 只能在默认题库加题，不能建库、不能动永久库。

cookie 形如 ``user|签名``，签名 = HMAC(会话令牌, 用户名) 前 32 位。服务端据此
还原「谁在操作、什么角色」，不再是一个所有人共用的匿名令牌。旧 cookie（纯令牌）
仍然认，视为管理员，避免升级把已登录用户踢下线。

会话令牌持久化在 ``data/auth_token``（首次启动生成、权限 600），重启不失效。
登录校验用 ``hmac.compare_digest``，用户名不存在也跑一次等长比较，避免计时侧信道。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path
from typing import Dict, Optional, Tuple

COOKIE_NAME = "acf_session"
ROLE_ADMIN = "admin"
ROLE_USER = "user"
_SEP = "|"
_TOKEN_FILE: Optional[Path] = None
_token_cache: Optional[str] = None


def _credentials() -> Dict[str, Tuple[str, str]]:
    """凭据表：用户名 → (密码, 角色)。第三段不写或写错一律按管理员。"""
    raw = os.environ.get("AUTOCODE_FULL_CREDENTIALS", "")
    out: Dict[str, Tuple[str, str]] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        fields = part.split(":")
        if len(fields) < 2:
            continue
        user, pwd = fields[0].strip(), fields[1]
        role = fields[2].strip().lower() if len(fields) > 2 else ROLE_ADMIN
        if user and pwd:
            out[user] = (pwd, role if role in (ROLE_ADMIN, ROLE_USER) else ROLE_ADMIN)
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
            except OSError:  # noqa: BLE001 - Windows/特殊文件系统不支持
                pass
    return _token_cache


def _sign(user: str) -> str:
    return hmac.new(
        token_value().encode("utf-8"), user.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:32]


def issue(user: str) -> str:
    """登录成功后写进 cookie 的值：用户名 + 签名。"""
    return f"{user}{_SEP}{_sign(user)}"


def _cookies(handler) -> list:
    return [part.strip() for part in str(handler.headers.get("Cookie") or "").split(";")]


def identity(handler) -> Tuple[str, str]:
    """当前请求的身份：返回 (用户名, 角色)。

    未启用鉴权（本机单机使用）时视为管理员，行为与升级前完全一致。
    旧版 cookie（纯令牌、不含分隔符）也认，按管理员处理。
    """
    if not enabled():
        return ("", ROLE_ADMIN)
    for part in _cookies(handler):
        name, _, value = part.partition("=")
        if name != COOKIE_NAME or not value:
            continue
        if _SEP in value:
            user, _, signature = value.rpartition(_SEP)
            if user and hmac.compare_digest(signature, _sign(user)):
                return (user, _credentials().get(user, ("", ROLE_ADMIN))[1])
            continue
        # 旧 cookie：纯令牌，视为管理员
        if hmac.compare_digest(value, token_value()):
            return ("", ROLE_ADMIN)
    return ("", "")


def cookie_ok(handler) -> bool:
    """是否已登录；未启用时恒 True。"""
    if not enabled():
        return True
    return bool(identity(handler)[1])


def role_of(handler) -> str:
    return identity(handler)[1]


def is_admin(handler) -> bool:
    return role_of(handler) == ROLE_ADMIN


def verify(user: str, password: str) -> bool:
    entry = _credentials().get(user)
    if not entry:
        # 用户名不存在也做一次空比较，抹平"账号是否存在"的计时差
        hmac.compare_digest(password.encode("utf-8"), b"")
        return False
    return hmac.compare_digest(password.encode("utf-8"), entry[0].encode("utf-8"))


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
