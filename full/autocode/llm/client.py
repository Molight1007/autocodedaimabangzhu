"""DeepSeek 客户端（urllib 直连，零额外依赖）。

凭据：`DEEPSEEK_API_KEY` 优先，401 时回退 `File/key.txt`；日志只出现 `****后4位`。
配置：`DEEPSEEK_API_BASE`（默认官方）、`DEEPSEEK_MODEL`（默认见 escalation.py）。
坑：推理模型给太小的 max_tokens 会被 reasoning 吃光（下限 4096，空 content 关
thinking 重试）；JSON 模式 400 不支持时退回围栏提取。429/5xx/网络错误退避重试，
4xx 不重试（401 允许换 key 一次）。
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .escalation import DEFAULT_MODEL, ESCALATION_MODEL, escalation_for, escalation_model  # noqa: F401
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .keys import project_key_file, read_key_file
from .messages import has_image_blocks, strip_image_blocks

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_TIMEOUT_S = 180
DEFAULT_MAX_RETRIES = 3
BACKOFF_BASE_S = 1.0
# 推理模型会把 max_tokens 先花在 reasoning 上，给小值等于必然空 content。
# 实测（deepseek-flash，CSP 复杂题）：8192 可能全被 reasoning 吃掉，
# 16384 也出现过 reasoning=16384 / content 空，故上限放到 32768。
MIN_MAX_TOKENS = 4096
MAX_TOKENS_CAP = 32_768
MAX_TOKENS_DEFAULT = MIN_MAX_TOKENS

_ENV_KEY = "DEEPSEEK_API_KEY"
_ENV_BASE = "DEEPSEEK_API_BASE"
_ENV_MODEL = "DEEPSEEK_MODEL"
_ENV_TIMEOUT = "DEEPSEEK_TIMEOUT_S"


class LlmError(RuntimeError):
    """LLM 调用失败（重试耗尽 / 请求非法）。`attempts` 记录实际发了几次请求（计费用）。"""

    def __init__(self, message: str, *, attempts: int = 1) -> None:
        super().__init__(message)
        self.attempts = int(attempts)


class LlmConfigError(LlmError):
    """配置缺失或请求参数非法（不重试；401 例外，允许换 key 重试一次）。"""

    def __init__(self, message: str, *, status: int = 0, attempts: int = 1) -> None:
        super().__init__(message, attempts=attempts)
        self.status = int(status)


@dataclass(frozen=True)
class LlmConfig:
    api_key: str
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout_s: int = DEFAULT_TIMEOUT_S
    max_retries: int = DEFAULT_MAX_RETRIES
    key_source: str = "env"

    @property
    def chat_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/chat/completions"

    @property
    def masked_key(self) -> str:
        return mask_key(self.api_key)

    def redacted(self) -> Dict[str, Any]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "timeout_s": self.timeout_s,
            "max_retries": self.max_retries,
            "key_source": self.key_source,
            "api_key": self.masked_key,
        }

    def with_key(self, key: str, source: str) -> "LlmConfig":
        return LlmConfig(
            api_key=key,
            base_url=self.base_url,
            model=self.model,
            timeout_s=self.timeout_s,
            max_retries=self.max_retries,
            key_source=source,
        )


def mask_key(key: str) -> str:
    """只暴露后 4 位；用于日志与异常（key 长度本身也不泄漏）。"""
    text = str(key or "")
    if len(text) <= 4:
        return "****" if text else "<missing>"
    return f"****{text[-4:]}"


@dataclass
class ChatUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    reasoning_tokens: int = 0
    cache_hit_tokens: int = 0

    def to_dict(self) -> Dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
        }

    def add(self, other: "ChatUsage") -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.cache_hit_tokens += other.cache_hit_tokens


@dataclass
class ChatResult:
    content: str
    usage: ChatUsage
    attempts: int = 1
    elapsed_ms: float = 0.0
    model: str = ""
    json_obj: Optional[Dict[str, Any]] = None
    finish_reason: str = ""
    json_mode_used: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "attempts": self.attempts,
            "elapsed_ms": self.elapsed_ms,
            "model": self.model,
            "usage": self.usage.to_dict(),
            "finish_reason": self.finish_reason,
            "content_chars": len(self.content),
            "has_json": self.json_obj is not None,
            "json_mode_used": self.json_mode_used,
        }


def _saved_settings() -> Dict[str, Any]:
    try:
        from .settings import load_settings
        return load_settings()
    except Exception:  # noqa: BLE001 - 设置文件损坏不应阻断默认配置
        return {}


def load_config(
    env: Optional[Mapping[str, str]] = None,
    *,
    key_file: Optional[Path] = None,
    allow_file_fallback: bool = True,
) -> LlmConfig:
    """读配置：环境变量优先，为空则回退 `File/key.txt`；两处都没有则抛 `LlmConfigError`。"""
    source = env if env is not None else os.environ
    saved = _saved_settings() if env is None else {}
    api_key = str(saved.get("api_key") or source.get(_ENV_KEY, "")).strip()
    saved_key = bool(saved.get("api_key"))
    key_source = "env"
    file_key = read_key_file(key_file) if allow_file_fallback else ""
    # 真实运行时（env 参数为 None）优先用项目内 key 文件：
    # 环境变量可能是早先遗留的失效凭据，先撞 401 每题多一次往返。
    # 显式传入 env 的调用方（测试/嵌入）仍保持"环境变量优先"的旧语义。
    if env is None and saved_key:
        pass
    elif env is None and file_key:
        api_key, key_source = file_key, "file"
    elif not api_key and file_key:
        api_key, key_source = file_key, "file"
    elif not api_key:
        key_source = "missing"
    if not api_key:
        raise LlmConfigError(
            f"未配置 {_ENV_KEY}（环境变量），且 {project_key_file()} 不存在/为空，无法调用 LLM"
        )
    base_url = str(saved.get("base_url") or source.get(_ENV_BASE, DEFAULT_BASE_URL)).strip() or DEFAULT_BASE_URL
    model = str(saved.get("model") or source.get(_ENV_MODEL, DEFAULT_MODEL)).strip() or DEFAULT_MODEL
    raw_timeout = str(source.get(_ENV_TIMEOUT, "")).strip()
    timeout_s = int(raw_timeout) if raw_timeout.isdigit() else DEFAULT_TIMEOUT_S
    return LlmConfig(
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout_s=timeout_s,
        key_source=key_source,
    )


# ── JSON 提取 ────────────────────────────────────────────────────────────────


def _balanced_object(text: str) -> Optional[str]:
    """从首个 `{` 起做括号配平截取（感知字符串与转义），失败返回 None。"""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出里提取 JSON 对象：直解 → 围栏 → 括号配平截取。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    candidates: List[str] = [raw]
    if "```" in raw:
        for block in raw.split("```"):
            body = block.strip()
            if body.lower().startswith("json"):
                body = body[4:].strip()
            if body.startswith("{"):
                candidates.append(body)
    balanced = _balanced_object(raw)
    if balanced:
        candidates.append(balanced)
    for chunk in candidates:
        try:
            # strict=False：模型常在 L1~L3 里直接输出真实换行（未转义 \n），
            # 严格模式会整份判失败，重试也只是再烧一次调用。
            parsed = json.loads(chunk, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


class LlmClient:
    """薄封装：一次 `chat()` 一次 HTTP 调用（含重试），并累计用量。"""

    def __init__(
        self,
        config: Optional[LlmConfig] = None,
        *,
        sleep: Any = time.sleep,
        verbose: bool = False,
        key_file: Optional[Path] = None,
    ) -> None:
        self.config = config or load_config(key_file=key_file)
        self._sleep = sleep
        self.verbose = verbose
        self._key_file = key_file
        self._json_mode_supported = True  # 进程内记住服务端能力，避免反复 400
        self._thinking_supported = True  # 服务端不认 thinking 时置 False，后续不再发
        self._vision_supported = True  # 当前模型不收图片时置 False，之后自动剥图重试
        self.recorder: Any = None  # 可注入回调：每次尝试落库（含失败）
        self._file_fallback_done = self.config.key_source != "env"
        self.calls = 0
        self.failures = 0
        self.usage = ChatUsage()
        self.history: List[Dict[str, Any]] = []

    # ── 统计 ────────────────────────────────────────────────────────────────
    def stats(self) -> Dict[str, Any]:
        return {
            "calls": self.calls,
            "failures": self.failures,
            "usage": self.usage.to_dict(),
            "model": self.config.model,
            "key_source": self.config.key_source,
            "key": self.config.masked_key,
            "json_mode": self._json_mode_supported,
            "vision": self._vision_supported,
        }

    # ── 主入口 ──────────────────────────────────────────────────────────────
    def chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        json_mode: bool = True,
        temperature: float = 0.2,
        max_tokens: int = MAX_TOKENS_DEFAULT,
        timeout_s: Optional[int] = None,
        tag: str = "",
        stage: str = "",
        problem_id: Optional[int] = None,
        thinking: str = "default",
        thinking_budget: int = 0,
        prompt_hash: str = "",
        respect_max_tokens: bool = False,
        on_truncate: str = "grow",
        wall_clock_s: Optional[float] = None,
        deadline_ts: Optional[float] = None,
        expect: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
        model: str = "",
    ) -> ChatResult:
        """发一次对话请求；`json_mode=True` 要求返回可解析 JSON 对象。

        5 个可选护栏参数（语义见各 helper 的 docstring）：`respect_max_tokens` /
        `on_truncate` / `wall_clock_s` / `deadline_ts` / `expect`，**默认全部保持旧行为**。
        `thinking`：`disabled`/`enabled`/`default`；`prompt_hash` 是只落库的模板版本指纹。
        `model`：按次覆盖模型名（空 = 用配置里的主模型）。失败的题换 pro 重写走这个口子，
        不需要改配置、也不会把日常调用都变成 pro 计费。
        """
        use_model = str(model or self.config.model)
        if not messages:
            raise LlmConfigError("messages 不能为空")
        self.calls += 1
        if respect_max_tokens:
            budget_tokens = min(MAX_TOKENS_CAP, max(1, int(max_tokens)))
        else:
            budget_tokens = max(MIN_MAX_TOKENS, int(max_tokens))
        attempts_allowed = 1 + max(0, int(self.config.max_retries))
        last_error = ""
        attempt_messages = list(messages)
        empty_retry_done = False
        truncated_retry_done = False
        for attempt in range(1, attempts_allowed + 1):
            # 上一轮被判定"模型不收图"：后续所有重试都剥成纯文本（幂等）。
            if not self._vision_supported:
                attempt_messages = strip_image_blocks(attempt_messages)
            # 整题墙钟：调用前先查，调用中由 _post_bounded 卡住（旧实现只查调用前）。
            remaining: Optional[float] = None
            if deadline_ts is not None:
                remaining = float(deadline_ts) - time.monotonic()
                if remaining <= 0:
                    last_error = "整题墙钟预算已耗尽"
                    break
            effective_wall = remaining if wall_clock_s is None else (
                remaining if remaining is not None and remaining < wall_clock_s else wall_clock_s
            )
            payload, use_json_mode = self._payload_for(
                attempt_messages, temperature=temperature, budget_tokens=budget_tokens,
                thinking=thinking, thinking_budget=thinking_budget, json_mode=json_mode,
                model=use_model,
            )
            started = time.perf_counter()
            single_timeout = timeout_s or self.config.timeout_s
            if effective_wall is not None and effective_wall > 0:
                single_timeout = max(1, min(int(single_timeout), int(effective_wall) + 1))
            try:
                body = self._post_bounded(
                    payload, timeout_s=single_timeout, wall_clock_s=effective_wall
                )
            except LlmConfigError as exc:
                self._record_attempt(stage, problem_id, attempt, tag, False, f"config:{exc.status}",
                                     ChatUsage(), 0.0, prompt_hash, use_model)
                if self._handle_config_error(exc, payload=payload, json_mode=json_mode, tag=tag):
                    continue  # 已按实际发送的参数精确降级，立刻重试
                self.failures += 1
                raise
            except LlmError as exc:
                self._record_attempt(stage, problem_id, attempt, tag, False,
                                     f"http:{type(exc).__name__}", ChatUsage(), 0.0, prompt_hash,
                                     use_model)
                last_error = str(exc)
                if deadline_ts is not None and time.monotonic() >= float(deadline_ts):
                    break
                self._backoff(attempt, attempts_allowed, last_error, tag)
                continue
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
            result = self._build_result(
                body, elapsed_ms=elapsed_ms, attempt=attempt, json_mode_used=use_json_mode
            )
            # 每次尝试都计入用量：重试/空返回/解析失败同样计费，不能只记成功
            self._accumulate(result)
            truncated, schema_error = self._classify_attempt(
                result, json_mode=json_mode, expect=expect, stage=stage, problem_id=problem_id,
                attempt=attempt, tag=tag, elapsed_ms=elapsed_ms, prompt_hash=prompt_hash,
                model=use_model,
            )
            if truncated:
                last_error = f"输出被 max_tokens={budget_tokens} 截断"
                if truncated_retry_done or on_truncate == "stop":
                    break
                truncated_retry_done = True
                # 推理模型把预算烧在思考上时，翻倍预算只是再烧一次（实测 16384 仍截断）。
                # 先关思考：同样的 JSON 任务通常一次就能装下。
                if thinking != "disabled":
                    thinking = "disabled"
                    self._log(f"[llm] {tag or 'chat'} 输出被截断，重试时关闭 thinking")
                # 提示词要求"少写"，扩预算只会怂恿模型写更长（v2 实测教训）。
                hint, budget_tokens = self._truncate_retry(
                    json_mode=json_mode, on_truncate=on_truncate, budget_tokens=budget_tokens
                )
                attempt_messages = self._correction(messages, hint)
                self._backoff(attempt, attempts_allowed, last_error, tag)
                continue
            if not result.content.strip():
                # 推理模型把 token 全花在 reasoning 上的典型表现：content 空
                last_error = (
                    f"content 为空（finish_reason={result.finish_reason or '?'}，"
                    f"reasoning_tokens={result.usage.reasoning_tokens}）"
                )
                if empty_retry_done:
                    break
                empty_retry_done = True
                # 推理把预算吃光时，继续加 max_tokens 只会再烧一次（实测一次 16k 全空）。
                # 正确做法是关掉思考重试，而不是加倍预算。
                if thinking == "enabled":
                    thinking = "disabled"
                    self._log(f"[llm] {tag or 'chat'} content 为空，重试时关闭 thinking")
                budget_tokens = min(MAX_TOKENS_CAP, max(budget_tokens, 8192))
                self._backoff(attempt, attempts_allowed, last_error, tag)
                continue
            if json_mode and (result.json_obj is None or schema_error):
                hint, last_error = self._json_retry(schema_error)
                # 不回喂残缺输出：模型会把半截 JSON 当成"续写上文"，越补越坏。
                attempt_messages = self._correction(messages, hint)
                self._backoff(attempt, attempts_allowed, last_error, tag, content=result.content)
                continue
            if self.verbose:
                print(
                    f"[llm] {tag or 'chat'} ok attempt={attempt} {elapsed_ms:.0f}ms "
                    f"tokens={result.usage.total_tokens}(reasoning={result.usage.reasoning_tokens})"
                )
            return result
        self.failures += 1
        raise LlmError(
            f"LLM 调用失败（重试 {attempts_allowed - 1} 次后放弃）：{last_error}",
            attempts=attempts_allowed,
        )

    # ── 内部 ────────────────────────────────────────────────────────────────
    def _payload_for(
        self, attempt_messages: List[Dict[str, Any]], *, temperature: float,
        budget_tokens: int, thinking: str, thinking_budget: int, json_mode: bool,
        model: str = "",
    ) -> Tuple[Dict[str, Any], bool]:
        """构造请求体，返回 (payload, 本次是否真的启用 json_mode)。"""
        payload: Dict[str, Any] = {
            "model": str(model or self.config.model),
            "messages": attempt_messages,
            "temperature": temperature,
            "max_tokens": budget_tokens,
            "stream": False,
        }
        if thinking in ("disabled", "enabled") and self._thinking_supported:
            payload["thinking"] = {"type": thinking}
            if thinking == "enabled" and thinking_budget > 0:
                payload["thinking"]["budget_tokens"] = int(thinking_budget)
        use_json_mode = bool(json_mode and self._json_mode_supported)
        if use_json_mode:
            payload["response_format"] = {"type": "json_object"}
        return payload, use_json_mode

    def _classify_attempt(
        self, result: ChatResult, *, json_mode: bool,
        expect: Optional[Callable[[Dict[str, Any]], Optional[str]]],
        stage: str, problem_id: Optional[int], attempt: int, tag: str,
        elapsed_ms: float, prompt_hash: str, model: str = "",
    ) -> Tuple[bool, str]:
        """判断响应是否可用并落库记账，返回 (truncated, schema_error)。

        `expect` 修「只判能否解析成 dict」的漏洞：`cases` 写成 `test_cases` 会静默拿到
        0 条候选，现在记 `schema_invalid` 并带原因重试。
        """
        truncated = result.finish_reason == "length"
        schema_error = ""
        if json_mode and result.json_obj is not None and expect is not None:
            try:
                schema_error = str(expect(result.json_obj) or "")
            except Exception as exc:  # noqa: BLE001 - 校验器异常不能吞掉主流程
                schema_error = f"结构校验器异常：{type(exc).__name__}: {exc}"
        ok = (
            bool(result.content.strip())
            and not truncated
            and (not json_mode or result.json_obj is not None)
            and not schema_error
        )
        self._record_attempt(
            stage, problem_id, attempt, tag, ok,
            "" if ok else (
                "truncated" if truncated else
                ("empty_content" if not result.content.strip() else
                 ("schema_invalid" if schema_error else "json_invalid"))
            ),
            result.usage, elapsed_ms, prompt_hash, model,
        )
        return truncated, schema_error

    def _truncate_retry(
        self, *, json_mode: bool, on_truncate: str, budget_tokens: int
    ) -> Tuple[str, int]:
        """截断后的纠错文案与新预算，返回 (hint, new_budget_tokens)。

        `shrink`：提示词要求「少写」，扩预算只会怂恿模型写更长（v2 实测 16384 仍截断、
        41s/19872 tokens 全废）；`grow`（默认）沿用旧的翻倍策略。
        """
        if on_truncate == "shrink":
            hint = (
                "上一次输出因长度上限被截断。请**丢弃上次输出，从零重出**："
                "减少条目数量、缩短每条字段值，保证一次性给完整对象，不要续写上次内容。"
                if json_mode else
                "上一次输出因长度上限被截断。请丢弃上次输出，从零重出精简的完整代码，"
                "删掉注释与空行，但不要省略关键逻辑。"
            )
            return hint, budget_tokens
        # 顶棚取「客户端上限」与「本次实际预算」的较大者：阶段预算可能本来就高于
        # MAX_TOKENS_CAP（如 D2 的 131072）。旧写法直接用 MAX_TOKENS_CAP 封顶，
        # 会把 131072 压回 32768——重试比第一次还小，必然再截断（题 63 现值计算）。
        ceiling = max(MAX_TOKENS_CAP, int(budget_tokens))
        at_cap = budget_tokens >= ceiling
        new_budget = min(ceiling, max(budget_tokens * 2, 16384))
        hint = (
            "上一次输出因长度上限被截断。预算已到顶，请只输出核心实现，"
            "删除注释/空行/冗余分支，不要续写上次内容。"
            if at_cap else
            "上一次输出因长度上限被截断。请精简到最小可用实现后重出完整代码，"
            "不要省略关键逻辑，不要重复注释。"
        )
        return hint, new_budget

    @staticmethod
    def _json_retry(schema_error: str) -> Tuple[str, str]:
        """JSON 不合格的纠错文案，返回 (hint, last_error)。"""
        if schema_error:
            last_error = f"JSON 结构不符合要求：{schema_error[:200]}"
            hint = (
                f"上一次输出的 JSON 结构不对：{schema_error[:300]}。"
                "请丢弃上次输出，从零重出一个完整 JSON 对象，字段名严格按模板，"
                "该是数组的地方必须是数组，不要 markdown 围栏、不要解释。"
            )
        else:
            last_error = "JSON 解析失败（模型未按 JSON 输出）"
            hint = (
                "上一次输出不是合法 JSON。请丢弃上次输出，从零重出一个完整 JSON 对象："
                "不要 markdown 围栏、不要解释、不要前后缀。"
            )
        return hint, last_error

    @staticmethod
    def _correction(messages: List[Dict[str, Any]], hint: str) -> List[Dict[str, Any]]:
        """构造纠错重发消息：**不回喂残缺输出**（模型会当成"续写上文"），只留占位。

        旧实现把 `result.content[:1500]` 半截 JSON/代码作为 assistant 回喂，实测
        adversarial 两次截断重试都没救回来 —— 半截对象会诱导模型补尾而不是重写。
        """
        return list(messages) + [
            {"role": "assistant", "content": "（上一次输出不合格，已丢弃）"},
            {"role": "user", "content": hint},
        ]

    def _post_bounded(
        self, payload: Mapping[str, Any], *, timeout_s: int, wall_clock_s: Optional[float]
    ) -> Dict[str, Any]:
        """给单次 HTTP 加**总墙钟**上限。

        `urlopen(timeout=)` 是 socket 的「两次 recv 间隔」超时：推理模型持续分块吐字时
        每次 recv 都重置计时器，永不触发（实测 spec#1 单次 702s，突破 180s 整题预算）。
        这里用 daemon 线程 + 有界 queue 等待，超时即放弃；daemon 不阻塞进程退出。
        `wall_clock_s=None`（默认）走原来的直连路径，零行为变化。
        """
        if wall_clock_s is None or wall_clock_s <= 0:
            return self._post(payload, timeout_s=timeout_s)
        box: "queue.Queue[tuple[str, Any]]" = queue.Queue(maxsize=1)

        def worker() -> None:
            try:
                box.put(("ok", self._post(payload, timeout_s=timeout_s)))
            except BaseException as exc:  # noqa: BLE001 - 子线程异常要透传回主线程
                box.put(("err", exc))

        threading.Thread(target=worker, daemon=True).start()
        try:
            kind, value = box.get(timeout=float(wall_clock_s))
        except queue.Empty as exc:
            raise LlmError(f"墙钟超时（{wall_clock_s:.0f}s）") from exc
        if kind == "err":
            raise value
        return value

    def _handle_config_error(
        self, exc: LlmConfigError, *, payload: Mapping[str, Any], json_mode: bool, tag: str
    ) -> bool:
        """把"可自愈"的 4xx 处理掉并返回 True（调用方立即重试）。

        - 400：**按本次请求实际发了什么**归因。旧实现仅凭错误体里有没有 "thinking"
          字样决定，服务端若返回 "Unrecognized request argument" 就会误关
          `response_format`，下一次仍带 thinking → 再 400 → 彻底失败。
        - 401 + 当前用的是环境变量 key：回退 `File/key.txt`（仅一次）。
        """
        status = int(getattr(exc, "status", 0) or 0)
        detail = str(exc).lower()
        sent_thinking = "thinking" in payload
        sent_format = "response_format" in payload
        if status == 400:
            blames_format = any(k in detail for k in ("response_format", "json_object", "json mode"))
            # 图片归因要排在 thinking 之前：模型不收图时报的是 "does not support image"，
            # 既没提 thinking 也没提 format，会命中下面的"无点名就关 thinking"分支，
            # 白烧一次调用才轮到真正原因。
            if self._vision_supported and has_image_blocks(payload.get("messages")):
                if any(k in detail for k in ("image", "vision", "multimodal")):
                    self._vision_supported = False
                    self._log(
                        f"[llm] {tag or 'chat'} 当前模型不接受图片输入，降级为纯文本重试"
                    )
                    return True
            # 错误体没点名谁时，优先关"自造的未知字段"thinking，别误伤 json_mode。
            if sent_thinking and ("thinking" in detail or not blames_format):
                if self._thinking_supported:
                    self._thinking_supported = False
                    self._log(f"[llm] {tag or 'chat'} 服务端不支持 thinking 参数，后续不再发送")
                    return True
            if sent_format and json_mode and self._json_mode_supported:
                self._json_mode_supported = False
                self._log(f"[llm] {tag or 'chat'} 服务端不支持 response_format，退回围栏/配平提取")
                return True
        if status == 401 and not self._file_fallback_done:
            self._file_fallback_done = True
            file_key = read_key_file(self._key_file)
            if file_key and file_key != self.config.api_key:
                self.config = self.config.with_key(file_key, "file")
                self._log(
                    f"[llm] {tag or 'chat'} 环境变量 key 401，改用 File/key.txt（key={self.config.masked_key}）"
                )
                return True
        return False

    def _accumulate(self, result: ChatResult) -> None:
        """每次尝试都累计（失败的重试同样计费，账必须对上）。"""
        self.usage.add(result.usage)
        self.history.append(result.to_dict())

    def _record_attempt(
        self,
        stage: str,
        problem_id: Optional[int],
        attempt: int,
        tag: str,
        ok: bool,
        error_kind: str,
        usage: ChatUsage,
        elapsed_ms: float,
        prompt_hash: str = "",
        model: str = "",
    ) -> None:
        """把单次 HTTP 尝试交给注入的 recorder（落库）；未注入则忽略。

        `model` 落库：换 pro 兜底后要能从账本上看出「哪几次是 pro」，
        否则「升级有没有生效」只能靠猜。
        """
        if self.recorder is None:
            return
        try:
            self.recorder(
                {
                    "problem_id": problem_id,
                    "stage": stage or (tag.split("#")[0] if tag else ""),
                    "attempt": int(attempt),
                    "ok": 1 if ok else 0,
                    "error_kind": error_kind,
                    "prompt_tokens": int(usage.prompt_tokens),
                    "completion_tokens": int(usage.completion_tokens),
                    "reasoning_tokens": int(usage.reasoning_tokens),
                    "cache_hit_tokens": int(usage.cache_hit_tokens),
                    "total_tokens": int(usage.total_tokens),
                    "elapsed_ms": float(elapsed_ms),
                    "tag": tag,
                    "prompt_hash": str(prompt_hash or ""),
                    "model": str(model or self.config.model),
                }
            )
        except Exception:  # noqa: BLE001 - 记账失败不能影响主流程
            pass

    def _backoff(
        self, attempt: int, allowed: int, reason: str, tag: str, content: str = ""
    ) -> None:
        if attempt >= allowed:
            if content:
                print(f"[llm] {tag or 'chat'} JSON 解析失败，首 200 字：{content[:200]}")
            return
        delay = BACKOFF_BASE_S * (2 ** (attempt - 1))
        self._log(f"[llm] {tag or 'chat'} 第 {attempt} 次失败（{reason}），{delay:.0f}s 后重试")
        self._sleep(delay)

    def _post(self, payload: Mapping[str, Any], *, timeout_s: int) -> Dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.config.chat_url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
            except Exception:  # noqa: BLE001 - 读错误体失败不影响分类
                detail = "<no body>"
            message = f"HTTP {exc.code}（key={self.config.masked_key}）：{detail}"
            if exc.code in (400, 401, 403, 404):
                raise LlmConfigError(message, status=int(exc.code)) from exc
            raise LlmError(message) from exc
        except urllib.error.URLError as exc:
            raise LlmError(f"网络错误：{exc.reason}") from exc
        except TimeoutError as exc:
            raise LlmError(f"超时（{timeout_s}s）") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LlmError(f"响应不是 JSON：{raw[:200]}") from exc

    def _build_result(
        self, body: Mapping[str, Any], *, elapsed_ms: float, attempt: int, json_mode_used: bool
    ) -> ChatResult:
        choices = body.get("choices") or []
        content = ""
        finish_reason = ""
        if choices:
            first = choices[0] or {}
            message = first.get("message") or {}
            content = str(message.get("content") or "")
            finish_reason = str(first.get("finish_reason") or "")
        usage_raw = body.get("usage") or {}
        usage = ChatUsage(
            prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
            completion_tokens=int(usage_raw.get("completion_tokens") or 0),
            total_tokens=int(usage_raw.get("total_tokens") or 0),
            reasoning_tokens=_reasoning_tokens(usage_raw),
            cache_hit_tokens=_cache_hit_tokens(usage_raw),
        )
        return ChatResult(
            content=content,
            usage=usage,
            attempts=attempt,
            elapsed_ms=elapsed_ms,
            model=str(body.get("model") or self.config.model),
            json_obj=extract_json_object(content),
            finish_reason=finish_reason,
            json_mode_used=json_mode_used,
        )

    def _log(self, message: str) -> None:
        if self.verbose:
            print(message)


def _reasoning_tokens(usage_raw: Mapping[str, Any]) -> int:
    """reasoning token 可能的三种落点，取到即用（不同版本字段名不一致）。"""
    direct = usage_raw.get("reasoning_tokens")
    if isinstance(direct, int):
        return direct
    details = usage_raw.get("completion_tokens_details")
    if isinstance(details, Mapping):
        value = details.get("reasoning_tokens")
        if isinstance(value, int):
            return value
    return 0


def _cache_hit_tokens(usage_raw: Mapping[str, Any]) -> int:
    """前缀缓存命中数（DeepSeek 自动缓存；命中部分输入按折扣计费）。"""
    for key in ("prompt_cache_hit_tokens", "cache_hit_tokens"):
        value = usage_raw.get(key)
        if isinstance(value, int):
            return value
    details = usage_raw.get("prompt_tokens_details")
    if isinstance(details, Mapping):
        value = details.get("cached_tokens")
        if isinstance(value, int):
            return value
    return 0
