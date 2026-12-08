"""POST 路由处理（从 server.py 拆出，控制单文件行数）。

这里只做参数搬运、权限与额度检查；真正业务仍在 api / api_tutor / explain_check。
`server.Handler` 通过继承 `ApiPostMixin` 使用这些方法，对外接口与行为不变。
"""

from __future__ import annotations

from typing import Any, Dict

from . import api, api_tutor, auth, compiler_setup, explain_check, ta_chat, user_llm, verify_code
from .llm_stage import StageError, StageRunner


class ApiPostMixin:
    """`server.Handler` 的 POST 分支集合。"""

    def _api_post(self, path: str, payload: Dict[str, Any]) -> None:
        if not self._session():
            return self._fail(401, "AUTH_REQUIRED", "请先登录")
        parts = [item for item in path.split("/") if item]

        user = self._user()
        role = auth.role_of(user)
        if path == "/api/banks":
            return self._post_bank_create(payload, role, user)
        if path in ("/api/import/text", "/api/import/extract", "/api/import/file"):
            return self._post_import(path, payload, role, user)
        if path == "/api/settings":
            return self._result(api.save_llm_settings(_db(), payload, user))
        if path == "/api/feedback":
            return self._result(api.create_feedback(
                _db(), user, auth.display_name(_db(), user), payload
            ))
        if len(parts) == 4 and parts[:2] == ["api", "feedback"] and parts[3] == "replies":
            return self._result(api.reply_feedback(
                _db(), int(parts[2]), user, auth.role_of(user), payload
            ))
        if len(parts) == 4 and parts[:2] == ["api", "feedback"] and parts[3] == "close":
            return self._result(api.close_feedback(
                _db(), int(parts[2]), user, auth.role_of(user)
            ))
        if path == "/api/settings/test":
            return self._post_settings_test(payload, user)
        # 编译器检测 / 自动安装：纯本地操作，不花额度、不扣配额
        if path == "/api/compiler/locate":
            self._audit("compiler_locate")
            return self._json(compiler_setup.locate_compiler(_db()), 200)
        if path == "/api/compiler/install":
            self._audit("compiler_install")
            return self._json(compiler_setup.start_install(_db()), 200)
        if len(parts) == 4 and parts[:2] == ["api", "import"] and parts[3] == "confirm":
            self._audit("confirm_import", str(parts[2]))
            return self._result(api.confirm_import(
                _db(), int(parts[2]), payload, role, self._user()
            ))
        if len(parts) == 4 and parts[:2] == ["api", "problems"]:
            return self._post_problem(int(parts[2]), parts[3], payload, user, role)
        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "cancel":
            return self._result(api.cancel_job_by_job(_db(), int(parts[2])))
        return self._fail(404, "NOT_FOUND", "接口不存在")

    # ── 题库 / 导入 ──────────────────────────────────────────────────────────

    def _post_bank_create(self, payload: Dict[str, Any], role: str, user: str) -> None:
        if role != "admin":
            return self._fail(403, "FORBIDDEN", "只有管理员可以新建永久库")
        self._audit("create_bank", str(payload.get("name") or "")[:80])
        return self._result(api.create_bank(_db(), payload, role, user))

    def _post_import(
        self, path: str, payload: Dict[str, Any], role: str, user: str
    ) -> None:
        if path == "/api/import/text":
            return self._post_import_text(payload, role, user)
        if path == "/api/import/extract":
            return self._post_import_extract(payload, user)
        return self._post_import_file(payload, role, user)

    def _post_import_text(
        self, payload: Dict[str, Any], role: str, user: str
    ) -> None:
        denied = api.bank_write_error(_db(), payload.get("bank_id"), role)
        if denied:
            return self._result(denied)
        if not self._cap_left(user):
            return self._cap_exhausted()
        cfg = user_llm.config_for(_db(), user)
        if cfg is None:
            return self._no_key()
        runner = StageRunner(_db(), budget=2, llm_config=cfg, user=user)
        try:
            return self._result(api.import_text(_db(), runner, payload, role))
        except StageError as exc:
            return self._fail(502, exc.code, str(exc))

    def _post_import_extract(self, payload: Dict[str, Any], user: str) -> None:
        if not self._cap_left(user):
            return self._cap_exhausted()
        # 任何文件都可能要用模型（图片、扫描版 PDF），所以有 Key 就把 runner 备好；
        # 没有 Key 也照常往下走——纯文本/Word/带文字层的 PDF 本来就不需要它。
        # 不按后缀预判：后缀会骗人（截图存成 .dat、docx 改名 .doc），
        # 真正的分派在 api 层按文件内容做。runner 建出来不调用就不花钱。
        cfg = user_llm.config_for(_db(), user)
        runner = StageRunner(_db(), budget=6, llm_config=cfg, user=user) if cfg is not None else None
        try:
            return self._result(api.import_extract(_db(), payload, runner))
        except StageError as exc:
            return self._fail(502, exc.code, str(exc))

    def _post_import_file(
        self, payload: Dict[str, Any], role: str, user: str
    ) -> None:
        denied = api.bank_write_error(_db(), payload.get("bank_id"), role)
        if denied:
            return self._result(denied)
        if not self._cap_left(user):
            return self._cap_exhausted()
        cfg = user_llm.config_for(_db(), user)
        if cfg is None:
            return self._no_key()
        runner = StageRunner(_db(), budget=2, llm_config=cfg, user=user)
        try:
            return self._result(api.import_file(_db(), runner, payload, role))
        except StageError as exc:
            return self._fail(502, exc.code, str(exc))

    # ── 设置 / 反馈 ──────────────────────────────────────────────────────────

    def _post_settings_test(self, payload: Dict[str, Any], user: str) -> None:
        if not self._cap_left(user):
            return self._cap_exhausted()
        return self._result(api.probe_llm(_db(), payload, user))

    # ── 题目：数据链 ─────────────────────────────────────────────────────────

    def _post_problem(
        self, problem_id: int, action: str, payload: Dict[str, Any],
        user: str, role: str,
    ) -> None:
        payload = {**payload, "id": problem_id}
        if action == "datasets":
            if not self._cap_left(user):
                return self._cap_exhausted()
            if user_llm.config_for(_db(), user) is None:
                return self._no_key()
            self._audit("start_dataset", str(problem_id))
            return self._result(api.start_dataset(_db(), payload, user))
        if action == "submissions":
            if not self._cap_left(user):
                return self._cap_exhausted()
            if user_llm.config_for(_db(), user) is None:
                return self._no_key()
            self._audit("start_adversarial", str(problem_id))
            return self._result(api.start_adversarial(_db(), payload, user))
        if action == "delete":
            self._audit("delete_problem", str(problem_id), str(payload.get("confirm_title") or "")[:120])
            return self._result(api.delete_problem(
                _db(), problem_id, str(payload.get("confirm_title") or ""), role, user
            ))
        if action == "restore-statement":
            self._audit("restore_statement", str(problem_id))
            return self._result(api.restore_statement(_db(), problem_id))
        if action == "cancel":
            return self._result(api.cancel_job(_db(), payload))
        if action in ("probe-start", "probe-answer"):
            return self._post_problem_probe(problem_id, action, payload, user)
        if action in ("ladder-start", "ladder-present", "ladder-answer", "ladder-l4"):
            return self._post_problem_ladder(problem_id, action, payload, user)
        if action == "tutor-reset":
            return self._post_tutor_reset(problem_id, payload, user)
        if action == "explain-check":
            return self._post_explain_check(problem_id, user)
        if action == "verify-code":
            return self._post_verify_code(problem_id, payload, user)
        if action in ("ta-ask", "ta-clear"):
            return self._post_problem_ta(problem_id, action, payload, user)
        return self._fail(404, "NOT_FOUND", "接口不存在")

    # ── 题目：验证代码 ──────────────────────────────────────────────────────

    def _post_verify_code(
        self, problem_id: int, payload: Dict[str, Any], user: str
    ) -> None:
        """编译贴入的解法代码，拿题库测试数据逐条对拍。

        运行期零 LLM、不扣额度：安全守卫/执行/对拍全是本地确定性操作。
        判错结果（UNSAFE/CE/WA…）不是接口错误而是**判题结论**，恒回 200 带
        `error` 字段——走 _result 的 400 映射会让前端拿不到编译器输出。
        """
        self._audit("verify_code", str(problem_id))
        code = str(payload.get("code") or "")
        lang = str(payload.get("lang") or "python")
        return self._json(verify_code.verify_code(_db(), problem_id, code, lang), 200)

    # ── 题目：教学层 ─────────────────────────────────────────────────────────

    def _post_problem_ta(
        self, problem_id: int, action: str, payload: Dict[str, Any], user: str
    ) -> None:
        """助教问答：提问走一次模型调用（计额度）；清空是本地操作不花钱。"""
        if action == "ta-clear":
            return self._result(ta_chat.ta_clear(_db(), problem_id, user))
        if not self._cap_left(user):
            return self._cap_exhausted()
        cfg = user_llm.config_for(_db(), user)
        if cfg is None:
            return self._no_key()
        runner = StageRunner(_db(), problem_id=problem_id, budget=1,
                             llm_config=cfg, user=user)
        try:
            return self._result(ta_chat.ta_ask(_db(), runner, problem_id, user, payload))
        except StageError as exc:
            return self._fail(502, exc.code, str(exc))
        except ta_chat.TaError as exc:
            return self._fail(400, exc.code, str(exc))

    def _post_problem_probe(
        self, problem_id: int, action: str, payload: Dict[str, Any], user: str
    ) -> None:
        if action == "probe-start":
            if not self._cap_left(user):
                return self._cap_exhausted()
            cfg = user_llm.config_for(_db(), user)
            if cfg is None:
                return self._no_key()
            runner = StageRunner(_db(), problem_id=problem_id, budget=2,
                                 llm_config=cfg, user=user)
            self._audit("start_probe", str(problem_id))
            try:
                return self._result(api_tutor.start_probe(_db(), runner, problem_id, user))
            except StageError as exc:
                return self._fail(502, exc.code, str(exc))
        return self._result(api_tutor.probe_answer(_db(), problem_id, user, payload))

    def _post_problem_ladder(
        self, problem_id: int, action: str, payload: Dict[str, Any], user: str
    ) -> None:
        if action == "ladder-start":
            if not self._cap_left(user):
                return self._cap_exhausted()
            cfg = user_llm.config_for(_db(), user)
            if cfg is None:
                return self._no_key()
            runner = StageRunner(_db(), problem_id=problem_id, budget=2,
                                 llm_config=cfg, user=user)
            self._audit("start_ladder", str(problem_id))
            try:
                return self._result(api_tutor.start_ladder(_db(), runner, problem_id, user))
            except StageError as exc:
                return self._fail(502, exc.code, str(exc))
        if action == "ladder-present":
            return self._result(api_tutor.ladder_present(_db(), problem_id, user, payload))
        if action == "ladder-answer":
            # 判断级反应是一次运行期模型调用：有 Key 且有额度才建 runner；
            # 没有就静默跳过反应，判定与放行结果不受影响。
            react_runner = None
            if self._cap_left(user):
                cfg = user_llm.config_for(_db(), user)
                if cfg is not None:
                    react_runner = StageRunner(_db(), problem_id=problem_id, budget=1,
                                               llm_config=cfg, user=user)
            return self._result(api_tutor.ladder_answer(
                _db(), problem_id, user, payload, react_runner))
        if not self._cap_left(user):
            return self._cap_exhausted()
        cfg = user_llm.config_for(_db(), user)
        if cfg is None:
            return self._no_key()
        runner = StageRunner(_db(), problem_id=problem_id, budget=1,
                             llm_config=cfg, user=user)
        try:
            return self._result(api_tutor.give_l4(_db(), runner, problem_id, user))
        except StageError as exc:
            return self._fail(502, exc.code, str(exc))

    def _post_tutor_reset(
        self, problem_id: int, payload: Dict[str, Any], user: str
    ) -> None:
        if auth.role_of(user) != "admin":
            return self._fail(403, "FORBIDDEN", "只有管理员可以重置教学状态")
        self._audit("tutor_reset", str(problem_id))
        return self._result(api_tutor.reset_tutor(_db(), problem_id, user, payload))

    def _post_explain_check(self, problem_id: int, user: str) -> None:
        if auth.role_of(user) != "admin":
            return self._fail(403, "FORBIDDEN", "只有管理员可以跑样例解释验证")
        if not self._cap_left(user):
            return self._cap_exhausted()
        cfg = user_llm.config_for(_db(), user)
        if cfg is None:
            return self._no_key()
        runner = StageRunner(_db(), problem_id=problem_id, budget=2,
                             llm_config=cfg, user=user)
        self._audit("explain_check", str(problem_id))
        try:
            return self._result(explain_check.run_explain_check(
                _db(), runner, problem_id, user))
        except StageError as exc:
            return self._fail(502, exc.code, str(exc))
        except explain_check.ExplainError as exc:
            return self._result({"error": str(exc), "code": exc.code})
