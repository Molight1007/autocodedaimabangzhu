"""本地工作台 HTTP 适配层（契约 §1）：**只有路由、状态码、二进制下载**。

安全边界（B1，审查阻断项）：本服务只监听 127.0.0.1，但浏览器里的**任意网页**都能向
`http://127.0.0.1:8765` 发请求（CSRF / DNS rebinding），所以适配层必须自己立门：

1. **Host 白名单**：只接受 127.0.0.1 / localhost / [::1]（可带端口），否则 403。
   这一条挡 DNS rebinding（攻击者把自己的域名解析到 127.0.0.1 来读全量题库）。
2. **POST 强制 `application/json`**：否则 415。`text/plain`、`application/x-www-form-urlencoded`
   属于 CORS 简单请求、不触发预检，攻击者靠它绕开浏览器保护——直接按类型拒掉。
   唯一例外：`/api/import/pdf/upload` 收 `application/pdf` 原始字节（该类型同样触发预检）。
3. **Origin 同源校验**：请求带 Origin 且 host 不在白名单 → 403（不带 Origin 的 curl/脚本放行）。
4. **请求体上限 2MB**：否则 413（防打满内存）；PDF 上传路由单独放宽到 64MB。
5. **重活限并发**：`/api/run`、`/api/diagnose` 会编译并执行代码，`Semaphore(2)`，
   拿不到就 429（不排队，避免请求堆积把服务器拖死）。

业务一律在 `autocode/web/api.py`，桌面版 `desktop/app.py` 调用同一份。
启动：python -m autocode.cli ui --port 8765
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import api, auth

STATIC = Path(__file__).resolve().parent / "static"


def contest_mode() -> bool:
    """参赛版开关：设 AUTOCODE_CONTEST_MODE=1 即为免登录、只读模型设置的参赛模式。"""
    return str(os.environ.get("AUTOCODE_CONTEST_MODE") or "").strip().lower() in (
        "1", "true", "yes", "on"
    )


# ── 安全策略常量（测试直接引用，改这里就是改策略）─────────────────────────
# 本机默认只认回环；serve(host=...) 绑非回环地址时会把该地址追加进来（公网部署用）。
ALLOWED_HOSTS = ["127.0.0.1", "localhost", "::1"]
MAX_BODY_BYTES = 2 * 1024 * 1024
REQUIRED_POST_CONTENT_TYPE = "application/json"
HEAVY_ROUTES = ("/api/run", "/api/diagnose", "/api/tutor/guide", "/api/tutor/answer")
HEAVY_CONCURRENCY = 2

# PDF 上传专用路由：浏览器选文件走 raw 字节（不是 JSON）。application/pdf 不属于
# CORS 简单请求类型（会触发预检），CSRF 面与 JSON 路由一致；上限单独放宽到 64MB。
PDF_UPLOAD_ROUTE = "/api/import/pdf/upload"
PDF_UPLOAD_MAX_BYTES = 64 * 1024 * 1024
UPLOADS_DIR = Path(__file__).resolve().parents[2] / "data" / "uploads"

_HEAVY_SLOTS = threading.Semaphore(HEAVY_CONCURRENCY)


def split_host_port(host_header: Optional[str]) -> tuple[str, Optional[int]]:
    """把 Host 头拆成 (host, port)。`[::1]:8765` / `127.0.0.1:8765` / `localhost` 都支持。"""
    raw = str(host_header or "").strip()
    if not raw:
        return "", None
    if raw.startswith("["):  # IPv6 字面量
        end = raw.find("]")
        host = raw[1:end] if end > 0 else raw
        rest = raw[end + 1 :] if end > 0 else ""
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else None
        return host.lower(), port
    if raw.count(":") == 1:  # host:port（裸 IPv6 有多个冒号，落到下面的兜底分支）
        host, _, port_text = raw.partition(":")
        return host.strip().lower(), (int(port_text) if port_text.isdigit() else None)
    return raw.lower(), None


def host_allowed(host_header: Optional[str]) -> bool:
    """Host 头是否指向本机。允许 `127.0.0.1:8765`、`[::1]:8765`、`localhost`（大小写不敏感）。"""
    host, _port = split_host_port(host_header)
    return bool(host) and host in ALLOWED_HOSTS


def origin_allowed(origin: Optional[str], host_header: Optional[str] = None) -> bool:
    """Origin 同源校验：空 Origin 放行（非浏览器客户端），否则要求与 `http://{Host}` 完全一致。

    只比 hostname 会放过 `Origin: http://127.0.0.1:6666`（本机另一个 dev server 上的页面）
    和 `https://127.0.0.1:8765`。这里按"scheme + host + port 全等"判定：
    - 本服务是纯 http，所以只接受 scheme=http；
    - Host 带端口时要求 Origin 端口与之相同；
    - Host 不带端口（默认 80 场景）时退化为 host 白名单比对。
    """
    raw = str(origin or "").strip().rstrip("/")
    if not raw:
        return True
    parsed = urlparse(raw)
    if not parsed.hostname:
        return False
    if host_header is None:  # 兼容只传 origin 的调用
        return parsed.hostname.lower() in ALLOWED_HOSTS
    host, host_port = split_host_port(host_header)
    if host not in ALLOWED_HOSTS:
        return False
    if (parsed.scheme or "").lower() != "http":
        return False
    if host_port is None:
        return parsed.hostname.lower() == host
    origin_port = parsed.port or 80
    return parsed.hostname.lower() == host and origin_port == host_port


def content_type_ok(value: Optional[str]) -> bool:
    """POST 必须是 JSON（允许 `application/json; charset=utf-8`）。"""
    main = str(value or "").split(";")[0].strip().lower()
    return main == REQUIRED_POST_CONTENT_TYPE


class Handler(BaseHTTPRequestHandler):
    server_version = "autoCodeUI/2.1"

    def log_message(self, *_args: Any) -> None:  # 静默
        return

    # ── 响应工具 ────────────────────────────────────────────────────────────
    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _reject(self, status: int, message: str) -> None:
        """安全拒绝：不读 body，直接回错并关连接。"""
        self.close_connection = True
        self._json({"error": message}, status)

    # ── 安全门 ──────────────────────────────────────────────────────────────
    def _guard(self) -> Optional[int]:
        """返回 None 表示放行；否则返回要回的 HTTP 状态码（已自行响应）。"""
        if not host_allowed(self.headers.get("Host")):
            self._reject(403, "forbidden host")
            return 403
        if self.command == "POST":
            route = urlparse(self.path).path
            ctype = str(self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if route == PDF_UPLOAD_ROUTE:
                if ctype != "application/pdf":
                    self._reject(415, "PDF 上传必须是 application/pdf")
                    return 415
            elif not content_type_ok(self.headers.get("Content-Type")):
                self._reject(415, "POST 必须是 application/json")
                return 415
            if not origin_allowed(self.headers.get("Origin"), self.headers.get("Host")):
                self._reject(403, "forbidden origin")
                return 403
            raw_length = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_length)
            except ValueError:
                self._reject(400, "invalid content-length")
                return 400
            body_limit = PDF_UPLOAD_MAX_BYTES if route == PDF_UPLOAD_ROUTE else MAX_BODY_BYTES
            if length > body_limit:
                self._reject(413, f"请求体超过 {body_limit} 字节")
                return 413
        return None

    def _read_payload(self) -> Optional[dict]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._json({"error": "invalid content-length"}, 400)
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._json({"error": "请求体过大或长度非法"}, 413)
            return None
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json({"error": "invalid json"}, 400)
            return None
        return payload if isinstance(payload, dict) else {}

    def _serve_export(self, pid: int) -> None:
        """浏览器下载：业务在 api，本层只负责把 zip 流回去。"""
        result = api.export_problem(pid)
        if result.get("error"):
            return self._json(result, 404)
        data = Path(result["path"]).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Disposition", f"attachment; filename*=UTF-8''{quote(result['filename'])}"
        )
        self.end_headers()
        self.wfile.write(data)

    # ── GET ────────────────────────────────────────────────────────────────
    def do_GET(self) -> None:  # noqa: N802
        if self._guard() is not None:
            return
        path = urlparse(self.path).path
        # 登录门：启用后除 /login 外都要会话 cookie；页面 302 到 /login，接口 401
        if auth.enabled() and not auth.cookie_ok(self):
            if path == "/login":
                return self._send(200, auth.login_page().encode("utf-8"), "text/html; charset=utf-8")
            if path.startswith("/api/"):
                return self._json({"error": "未登录", "need_login": True}, 401)
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            if path in ("/", "/index.html"):
                body = (STATIC / "index.html").read_bytes()
                if contest_mode():
                    # 前端据此隐藏设置入口、去掉「默认语言取设置」的提示文案。
                    body = body.replace(
                        b"</head>",
                        b"<style>#settings{display:none!important}</style>"
                        b"<script>window.AC_CONTEST=true;</script></head>", 1,
                    )
                return self._send(200, body, "text/html; charset=utf-8")
            if path == "/api/overview":
                query = parse_qs(urlparse(self.path).query)
                raw_bank = (query.get("bank") or [""])[0]
                return self._json(
                    api.overview(int(raw_bank) if str(raw_bank).isdigit() else 0)
                )
            if path == "/api/problems":
                query = parse_qs(urlparse(self.path).query)
                raw_bank = (query.get("bank") or [""])[0]
                return self._json(
                    api.problem_list(int(raw_bank) if str(raw_bank).isdigit() else 0)
                )
            if path == "/api/banks":
                return self._json(api.list_banks(auth.role_of(self)))
            if path == "/api/quality":
                return self._json(api.quality())
            if path == "/api/settings":
                return self._json(api.settings_view())
            if path.startswith("/api/export/"):
                return self._serve_export(int(path.rsplit("/", 1)[-1]))
            if path.startswith("/assets/"):
                return self._serve_asset(path)
            if path == "/api/tutor/problems":
                return self._json(api.tutor_problems())
            if path.startswith("/api/tutor/guide/"):
                return self._json(api.tutor_guide(int(path.rsplit("/", 1)[-1])))
            if path.startswith("/api/tutor/session/"):
                return self._json(api.tutor_session(int(path.rsplit("/", 1)[-1])))
            if path.startswith("/api/problems/"):
                return self._get_problem_sub(path)
            return self._json({"error": "not found"}, 404)
        except KeyError:
            return self._json({"error": "problem not found"}, 404)
        except ValueError:
            return self._json({"error": "invalid id"}, 400)
        except Exception as exc:  # noqa: BLE001
            return self._json({"error": str(exc)}, 500)

    def _serve_asset(self, path: str) -> None:
        """题目插图：只读 data/assets 下的文件，`is_relative_to` 防目录穿越。"""
        from ..app.ingest_pdf import ASSETS_ROOT

        root = Path(ASSETS_ROOT).resolve()
        # urlparse 不解码百分号转义；中文目录名（本卷取自 PDF 文件名）必须先 unquote
        target = (root / unquote(path[len("/assets/") :])).resolve()
        if not target.is_relative_to(root):
            return self._json({"error": "forbidden"}, 403)
        if not target.is_file():
            return self._json({"error": "not found"}, 404)
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".svg": "image/svg+xml",
        }.get(target.suffix.lower(), "application/octet-stream")
        return self._send(200, target.read_bytes(), mime)

    def _get_problem_sub(self, path: str) -> None:
        """`/api/problems/{id}` 及其子资源（quality / exports / job）。"""
        parts = [item for item in path.split("/") if item]
        pid = int(parts[2])
        if len(parts) == 3:
            return self._json(api.problem_detail(pid))
        sub = parts[3]
        if sub == "quality":
            return self._json(api.problem_quality(pid))
        if sub == "exports":
            return self._json(api.list_exports(pid))
        if sub == "job":
            return self._json(api.job_status(pid))
        if sub == "ta-history":
            return self._json(api.ta_history(pid))
        return self._json({"error": "not found"}, 404)

    # ── POST ───────────────────────────────────────────────────────────────
    def do_POST(self) -> None:  # noqa: N802
        if self._guard() is not None:
            return
        path = urlparse(self.path).path
        # 登录门：/api/login 发会话 cookie；其余接口未登录一律 401
        if auth.enabled():
            if path == "/api/login":
                return self._handle_login()
            if not auth.cookie_ok(self):
                return self._json({"error": "未登录", "need_login": True}, 401)
        if path == PDF_UPLOAD_ROUTE:
            return self._handle_pdf_upload()
        if contest_mode() and path in ("/api/settings", "/api/settings/test"):
            # 参赛版复用管理员的 API Key，禁止访客改配置（也不该有输入 Key 的入口）。
            return self._json({"error": "参赛版不允许修改模型设置"}, 403)
        payload = self._read_payload()
        if payload is None:
            return
        # 补语言 = LLM 盲写 + 代码试跑，与 /api/run 同级重活；带题号的子路径用后缀判定。
        heavy = path in HEAVY_ROUTES or path.endswith("/add-lang")
        acquired = False
        if heavy:
            acquired = _HEAVY_SLOTS.acquire(blocking=False)
            if not acquired:
                self.send_response(429)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Retry-After", "1")
                body = json.dumps({"error": "并发已满，稍后重试"}, ensure_ascii=False).encode("utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        try:
            self._dispatch_post(path, payload)
        except ValueError:
            self._json({"error": "invalid id"}, 400)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, 500)
        finally:
            if acquired:
                _HEAVY_SLOTS.release()

    def _handle_login(self) -> None:
        """校验账号密码 → Set-Cookie 带身份的会话（14 天，HttpOnly）。

        cookie 值不是所有人共用一个令牌，而是「用户名|签名」：服务端据此知道
        当前是谁、什么角色，题库权限才有依据。旧 cookie（纯令牌）也认。
        """
        payload = self._read_payload()
        user = str((payload or {}).get("user") or "").strip() if isinstance(payload, dict) else ""
        if not isinstance(payload, dict) or not auth.verify(
            user, str(payload.get("password") or "")
        ):
            return self._json({"error": "账号或密码不对"}, 401)
        role = auth._credentials().get(user, ("", auth.ROLE_ADMIN))[1]
        body = json.dumps(
            {"ok": True, "user": user, "role": role}, ensure_ascii=False
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header(
            "Set-Cookie",
            f"{auth.COOKIE_NAME}={auth.issue(user)}; Path=/; HttpOnly; SameSite=Lax; Max-Age=1209600",
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_pdf_upload(self) -> None:
        """浏览器选 PDF 上传（raw 字节）→ 落盘 data/uploads → 复用 import_pdf 流水线。

        路径参数只有 `?name=<文件名>`；文件名走 Path.name 剥目录，防穿越；
        内容必须是 `%PDF` 开头（application/pdf 的 Content-Type 可伪造）。
        """
        acquired = False
        try:
            acquired = _HEAVY_SLOTS.acquire(blocking=False)
            if not acquired:
                body = json.dumps({"error": "并发已满，稍后重试"}, ensure_ascii=False).encode("utf-8")
                self.send_response(429)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Retry-After", "1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._json({"error": "invalid content-length"}, 400)
                return
            if length <= 0 or length > PDF_UPLOAD_MAX_BYTES:
                self._json({"error": f"PDF 大小需在 1 ~ {PDF_UPLOAD_MAX_BYTES} 字节之间"}, 413)
                return
            data = self.rfile.read(length)
            if not data.startswith(b"%PDF"):
                self._json({"error": "不是有效的 PDF 文件（缺少 %PDF 头）"}, 400)
                return
            qs = parse_qs(urlparse(self.path).query)
            safe = Path(str(qs.get("name", ["题卷.pdf"])[0])).name.strip() or "题卷.pdf"
            if not safe.lower().endswith(".pdf"):
                safe += ".pdf"
            UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            target = UPLOADS_DIR / f"{stamp}_{safe}"
            n = 1
            while target.exists():
                target = UPLOADS_DIR / f"{stamp}_{n}_{safe}"
                n += 1
            target.write_bytes(data)
            self._result(api.import_pdf({"path": str(target)}))
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, 500)
        finally:
            if acquired:
                _HEAVY_SLOTS.release()

    def _dispatch_post(self, path: str, body: dict) -> None:
        # 身份注入：业务层靠 `_role` 判题库权限，靠 `_user` 记「谁建的库」。
        # 未启用登录（本机）时 identity() 返回管理员，与升级前行为一致。
        current_user, current_role = auth.identity(self)
        body["_role"] = current_role
        body["_user"] = current_user
        if path == "/api/run":
            return self._json(api.run_student_code(body))
        if path == "/api/diagnose":
            return self._json(api.diagnose_student_code(body))
        if path == "/api/adversarial":
            return self._result(api.generate_adversarial(body))
        if path == "/api/generate":
            return self._result(api.start_generate(body))
        if path == "/api/generate/batch":
            return self._result(api.start_generate_batch(body))
        if path == "/api/import":
            return self._result(api.import_problem(body))
        if path == "/api/import/pdf":
            return self._result(api.import_pdf(body))
        if path == "/api/import/batch":
            return self._result(api.import_batch(body))
        if path == "/api/settings":
            try:
                api.update_fields(body)
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            return self._json(api.settings_view())
        if path == "/api/settings/test":
            return self._json(api.test_connection())
        if path == "/api/export":
            return self._result(api.export_problem(int(body.get("id") or 0)))
        if path == "/api/tutor/guide":
            return self._result(api.tutor_generate_guide(body))
        if path == "/api/tutor/guide/save":
            return self._result(api.tutor_guide_save(body))
        if path == "/api/tutor/start":
            return self._result(api.tutor_start(body))
        if path == "/api/tutor/answer":
            return self._result(api.tutor_answer(body))
        if path.startswith("/api/problems/") and path.endswith("/cases"):
            pid = int([item for item in path.split("/") if item][2])
            return self._result(api.merge_cases({**body, "problem_id": pid}))
        if path.startswith("/api/problems/") and path.endswith("/ta-ask"):
            pid = int([item for item in path.split("/") if item][2])
            return self._result(api.ta_ask({**body, "problem_id": pid}))
        if path.startswith("/api/problems/") and path.endswith("/ta-clear"):
            pid = int([item for item in path.split("/") if item][2])
            return self._result(api.ta_clear({**body, "problem_id": pid}))
        if path.startswith("/api/problems/") and path.endswith("/delete"):
            pid = int([item for item in path.split("/") if item][2])
            return self._result(api.delete_problem(pid, body.get("_role") or "admin"))
        if path.startswith("/api/problems/") and path.endswith("/solution"):
            pid = int([item for item in path.split("/") if item][2])
            return self._result(api.set_reference_solution(pid, body))
        if path.startswith("/api/problems/") and path.endswith("/add-lang"):
            pid = int([item for item in path.split("/") if item][2])
            return self._result(api.add_problem_language(pid, body))
        if path == "/api/banks":
            return self._json(api.create_bank(body))
        if path == "/api/banks/move":
            return self._json(api.move_problem_bank(body))
        return self._json({"error": "not found"}, 404)

    def _result(self, payload: dict) -> None:
        """业务返回 `{"error": ...}` 一律 400，其余 200。"""
        self._json(payload, 400 if payload.get("error") else 200)


def serve(port: int = 8765, open_browser: bool = True, host: str = "127.0.0.1") -> None:
    import webbrowser

    httpd = ThreadingHTTPServer((host, port), Handler)
    # 绑非回环地址（服务器部署）：把绑定地址、本机所有网卡 IP 与
    # AUTOCODE_FULL_EXTRA_HOSTS 追加进 Host 白名单，否则公网访问会被 host_allowed 403。
    if host not in ("127.0.0.1", "localhost", "::1"):
        if host not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(host)
        try:
            import socket

            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip and ip not in ALLOWED_HOSTS:
                    ALLOWED_HOSTS.append(ip)
        except OSError:  # noqa: BLE001 - 枚举失败不影响启动，靠 EXTRA_HOSTS 兜底
            pass
    for extra in str(os.environ.get("AUTOCODE_FULL_EXTRA_HOSTS") or "").split(","):
        extra = extra.strip().lower()
        if extra and extra not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(extra)
    # 登录门（可选）：设了 AUTOCODE_FULL_CREDENTIALS 才启用；令牌持久化到 data 目录
    if auth.enabled():
        auth.bind_token_dir(Path(__file__).resolve().parents[2] / "data")
    # 端口抢到之后再启动调度线程：同时开两个实例时只有一个能真正跑任务
    try:
        api.ensure_job_scheduler()
    except Exception as exc:  # noqa: BLE001 - 调度器起不来不该挡住题库页面
        print(f"生成任务调度器启动失败（排队的任务不会自动开始）：{exc}")
    url = f"http://{host}:{port}/"
    print(f"题库工作台已启动：{url}  (Ctrl+C 退出)")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
