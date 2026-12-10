"""登录门测试（web/auth，2026-12-09）。

真起 `ThreadingHTTPServer` + `http.client`，验证三条主线：

1. 未设 AUTOCODE_FULL_CREDENTIALS → 完全不启用，行为与旧版一致（无 cookie 可访问）。
2. 设了 → 未登录：页面 302 /login、接口 401；/login 可访问。
3. 登录流程：错密码 401 → 对密码 200 + Set-Cookie → 带 cookie 访问 200。

会话令牌落盘用 tmp 目录，不污染真实 data/。
"""

from __future__ import annotations

import http.client
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from autocode.web import auth, server as web_server


def _get(port: int, path: str, cookie: str = "") -> http.client.HTTPResponse:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Host": "127.0.0.1"} if not cookie else {"Host": "127.0.0.1", "Cookie": cookie}
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    resp._body = resp.read()  # 读一次缓存住，断言可复用
    conn.close()
    return resp


class AuthDisabledCase(unittest.TestCase):
    """没设凭证环境变量时不启用登录门——本机使用零影响。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        auth.bind_token_dir(Path(self._tmp.name))
        self._env = patch.dict(os.environ, {"AUTOCODE_FULL_CREDENTIALS": ""}, clear=False)
        self._env.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
        self.port = int(self.httpd.server_address[1])
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._env.stop()
        self._tmp.cleanup()

    def test_disabled_root_accessible(self) -> None:
        self.assertEqual(_get(self.port, "/").status, 200)

    def test_disabled_api_accessible(self) -> None:
        self.assertEqual(_get(self.port, "/api/problems").status, 200)


class AuthEnabledCase(unittest.TestCase):
    """设了凭证：页面 302、接口 401、登录后放行。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        auth.bind_token_dir(Path(self._tmp.name))
        self._env = patch.dict(
            os.environ,
            {"AUTOCODE_FULL_CREDENTIALS": "teacher:secret123, backup:pw2"},
            clear=False,
        )
        self._env.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
        self.port = int(self.httpd.server_address[1])
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._env.stop()
        self._tmp.cleanup()

    def _login(self, user: str, password: str) -> http.client.HTTPResponse:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        import json as _json

        body = _json.dumps({"user": user, "password": password})
        conn.request(
            "POST",
            "/api/login",
            body=body,
            headers={"Host": "127.0.0.1", "Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp

    def test_anonymous_page_redirects_to_login(self) -> None:
        resp = _get(self.port, "/")
        self.assertEqual(resp.status, 302)
        self.assertEqual(resp.getheader("Location"), "/login")

    def test_anonymous_api_401(self) -> None:
        self.assertEqual(_get(self.port, "/api/problems").status, 401)

    def test_login_page_served(self) -> None:
        resp = _get(self.port, "/login")
        self.assertEqual(resp.status, 200)
        self.assertIn(b"autoCode", resp._body)

    def test_wrong_password_rejected(self) -> None:
        self.assertEqual(self._login("teacher", "bad").status, 401)
        self.assertEqual(self._login("ghost", "secret123").status, 401)

    def test_login_sets_cookie_and_grants_access(self) -> None:
        resp = self._login("teacher", "secret123")
        self.assertEqual(resp.status, 200)
        cookie_header = resp.getheader("Set-Cookie") or ""
        self.assertIn(f"{auth.COOKIE_NAME}=", cookie_header)
        self.assertIn("HttpOnly", cookie_header)
        token = cookie_header.split("=", 1)[1].split(";", 1)[0]
        self.assertEqual(_get(self.port, "/", cookie=f"{auth.COOKIE_NAME}={token}").status, 200)
        self.assertEqual(_get(self.port, "/api/problems", cookie=f"{auth.COOKIE_NAME}={token}").status, 200)

    def test_verify_constant_time_shape(self) -> None:
        # 用户名不存在与密码错都返回 False，不抛异常
        self.assertFalse(auth.verify("ghost", "x"))
        self.assertFalse(auth.verify("teacher", "wrong"))
        self.assertTrue(auth.verify("teacher", "secret123"))
        self.assertTrue(auth.verify("backup", "pw2"))

    def test_token_persisted_to_disk(self) -> None:
        first = auth.token_value()
        self.assertTrue((Path(self._tmp.name) / "auth_token").exists())
        self.assertEqual(auth.token_value(), first)  # 缓存一致，不重复生成


if __name__ == "__main__":
    unittest.main()
