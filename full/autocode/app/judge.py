"""判题与代码质量辅助（app 层，可依赖 engine，不依赖 llm 之外的编排）。

三个职责：
1. `extract_code`：从 LLM 回复里抽出代码块（容忍 ```python / ```cpp / 无围栏）。
2. `run_solution`：把一段代码在一批用例上跑一遍，按 checker 判定 ac/wa/tle/re/ce。
3. `hint_quality_issue`：L1~L3 代码块/可执行代码特征检查（命中打 quality_flag，不阻断）。

计时口径（写进报告）：
- 判题用题面给的 `time_limit_ms`（python 自动 ×4，设计 §6）；
- **造 oracle 的期望输出**用更宽松的 `oracle_timeout_ms`，因为 Python 参考解在最大数据上
  常超题面时限，而这里要的是"算得出来"而非"算得够快"（学生的时限判定在 study 阶段另算）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..engine.runner import (
    LANG_CPP,
    LANG_PYTHON,
    VERDICT_AC,
    VERDICT_CE,
    RunnerEnvError,
    prepare_program,
    release_program,
    run_prepared,
)
from ..engine.verify.comparator import CompareResult, compare

LANG_ALIASES = {
    "python": LANG_PYTHON,
    "py": LANG_PYTHON,
    "python3": LANG_PYTHON,
    "cpp": LANG_CPP,
    "c++": LANG_CPP,
    "cc": LANG_CPP,
    "c": "c",
    # 模型常把 Java 围栏写成 java / jav / Java；统一映射到 runner 的语言名
    "java": "java",
    "jav": "java",
}
# CRLF 兼容：模型/中间件常把围栏结束符写成 \r\n，旧的 `\n` 会让 lang 变成
# "python\r" 从而匹配不到目标语言，退化成取任意围栏甚至把整段回复当代码。
CODE_FENCE_RE = re.compile(r"```[ \t]*(?P<lang>[A-Za-z+#]*)[ \t]*\r?\n(?P<body>.*?)```", re.DOTALL)
PYTHON_SCALE_FACTOR = 4

# L1~L3 里出现的可执行代码特征（命中即打标，不阻断入库）
#: L1~L3 禁代码检测口径：**(正则, 原因标签)**。
#: 用正则而不是 `token in text`：`"def "` 匹配不到 `def` 后跟换行/标点，
#: 而 `"for ("` 又会漏 `for(` —— 两处都会让"提示里写了代码"静默漏检。
#: 口径必须与 `prompts/templates/hints.md` 写的一致（那边是给人看的同一张表）。
_CODE_SIGNATURES: Tuple[Tuple[str, str], ...] = (
    (r"```", "fenced_code_block"),
    (r"#include", "cpp_include"),
    # 用 ASCII 边界而不是 `\b`：Python 的 `\w` 含中文，「写def定义」会漏检
    (r"(?<![A-Za-z0-9_])def(?![A-Za-z0-9_])", "python_def"),
    (r"(?<![A-Za-z0-9_])return(?![A-Za-z0-9_])", "return_stmt"),
    (r"std::", "cpp_std"),
    (r"(?<![A-Za-z0-9_])print\s*\(", "print_call"),
    (r"(?<![A-Za-z0-9_])for\s*\(", "c_style_for"),
    (r"(?<![A-Za-z0-9_])while\s*\(", "c_style_while"),
    (r"(?<![A-Za-z0-9_])scanf\s*\(", "scanf_call"),
    (r"(?<![A-Za-z0-9_])printf\s*\(", "printf_call"),
    (r"vector\s*<", "cpp_vector"),
    # 箭头要求左侧是标识符，避免把复杂度 `O(n)->O(1)` 误判成成员访问
    (r"[A-Za-z_]\w*\s*->\s*[A-Za-z_\d]", "member_arrow"),
    (r"==\s*null", "code_compare"),
    # 方括号赋值（a[i]=1 / dp[j] += 1）：伪代码里出现它就是可执行写法
    (r"[A-Za-z_]\w*\s*\[[^\]\n]{1,40}\]\s*[+\-*/%&|^]?=", "index_assign"),
)


@dataclass
class CaseRun:
    """一条用例的执行与判定结果。"""

    case_id: str
    verdict: str
    elapsed_ms: float
    stdout: str = ""
    stderr: str = ""
    compare: Optional[CompareResult] = None

    @property
    def accepted(self) -> bool:
        return self.verdict == VERDICT_AC

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "verdict": self.verdict,
            "elapsed_ms": self.elapsed_ms,
            "accepted": self.accepted,
            "reason": (self.compare.reason if self.compare else ""),
            "detail": (self.compare.detail if self.compare else {}),
            "stderr_head": self.stderr[:400],
            "stdout_head": self.stdout[:400],
        }


@dataclass
class BatchResult:
    """一批用例的整体结果（供阶段门判断与报告）。"""

    lang: str
    runs: List[CaseRun] = field(default_factory=list)
    compile_error: str = ""
    max_elapsed_ms: float = 0.0
    total_elapsed_ms: float = 0.0
    #: 整批预算用尽后没跑的用例数。参考解在超上界数据上必然 TLE，逐条等满
    #: 超时会把单题拖到几十分钟（真实事故：7 条 × 2 解 × 10s = 450 秒）；
    #: 跳过的条数如实带回上层记 note，不静默当成功。
    skipped: int = 0

    @property
    def all_accepted(self) -> bool:
        return bool(self.runs) and all(run.accepted for run in self.runs)

    @property
    def failures(self) -> List[CaseRun]:
        return [run for run in self.runs if not run.accepted]

    def first_failure(self) -> Optional[CaseRun]:
        failures = self.failures
        return failures[0] if failures else None

    def verdict_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for run in self.runs:
            counts[run.verdict] = counts.get(run.verdict, 0) + 1
        return counts

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lang": self.lang,
            "cases": len(self.runs),
            "accepted": sum(1 for run in self.runs if run.accepted),
            "verdicts": self.verdict_counts(),
            "max_elapsed_ms": self.max_elapsed_ms,
            "total_elapsed_ms": self.total_elapsed_ms,
            "compile_error": self.compile_error[:400],
        }


def normalize_lang(lang: str) -> str:
    key = str(lang or "").strip().lower()
    if key not in LANG_ALIASES:
        raise ValueError(f"未知语言 {lang!r}")
    return LANG_ALIASES[key]


def extract_code(text: str, lang: str = LANG_PYTHON) -> str:
    """从模型回复里抽代码：优先匹配指定语言的围栏，其次任意围栏，最后当纯代码处理。"""
    raw = str(text or "")
    wanted = normalize_lang(lang)
    blocks = [
        (match.group("lang").strip().lower(), match.group("body"))
        for match in CODE_FENCE_RE.finditer(raw)
    ]
    for fence_lang, body in blocks:
        if fence_lang and LANG_ALIASES.get(fence_lang) == wanted:
            return body.strip("\n")
    if blocks:
        return blocks[0][1].strip("\n")
    # 不能用 strip()：它会把「改动片段」首行的缩进抹掉，完整性门就看不出是片段。
    # 模型交片段时常常不带围栏，正好走这条路径（历史事故 NameError: name 'rng' is not defined）。
    # 只去首尾换行，保留缩进证据；正常完整程序首行不缩进，结果不变。
    return raw.strip("\n")


def generator_integrity_issue(code: str) -> Optional[str]:
    """检查抽出来的生成器代码是不是一份**完整可运行的文件**。

    为什么要这一步：重试反馈里写了"请在这份代码上定位修改，不要从零重写"，模型
    就只交改动的几行；`extract_code` 把围栏内容原样当整份文件落盘，于是 `main.py`
    第一行成了函数体语句，执行必然 `NameError`。实测题「数据抢修」连续 8 次都报
    `main.py line 1 ... NameError`，被误判成"格式过难"。

    只查确定错的，不查风格：
    - 能 `compile()`（语法完整）；
    - 首行不是缩进语句（片段特征）；
    - 读得到命令行参数（不读 `sys.argv` 就拿不到 seed/profile）。

    返回 `None` 表示通过，否则返回可直接喂回模型的错误说明。
    """
    src = str(code or "")
    if not src.strip():
        return "代码为空"
    try:
        compile(src, "<generator>", "exec")
    except SyntaxError as exc:
        return f"语法不完整：第 {exc.lineno} 行 {exc.msg}"
    first = next((line for line in src.splitlines() if line.strip()), "")
    if first[:1] in (" ", "\t"):
        return "首行就是缩进语句，说明这是片段而不是完整文件"
    if "argv" not in src:
        return "没有读取命令行参数（sys.argv），拿不到 seed 和 profile"
    return None


#: 模型只交"改动片段"时最常留下的字样。命中就不落盘，直接退回重发。
_FRAGMENT_MARKERS = (
    "此处省略", "其余不变", "保持不变", "省略其他", "省略其余", "以下同理",
    "# ...", "// ...", "/* ...", "unchanged", "rest of the code",
)


def code_integrity_issue(code: str, lang: str = LANG_PYTHON) -> Optional[str]:
    """所有代码产物共用的门：确认这是一份完整文件，不是改动片段。

    旧行为只有生成器有门，参考解 / 暴力解 / 试跑 agent / parser 都把
    `extract_code` 的结果原样落盘；提示词里一句「请在这份代码上定位修改」
    会让模型只交几行，执行时第一行就是函数体语句，报 NameError 却查不出原因。
    这里只查确定错的情况，不查代码风格；返回 None 表示通过。
    """
    src = str(code or "")
    if not src.strip():
        return "代码为空"
    # 不用「代码短」判片段：合法的一行解（如 print(sum(map(int,input().split()))))
    # 也是完整文件，短不等于片段，旧规则会把它们误杀成「片段」。
    # 片段靠下面三条确定证据判定：首行缩进、省略标记、语法编译不过（C/C++ 另查 main）。
    first = next((line for line in src.splitlines() if line.strip()), "")
    if first[:1] in (" ", "\t"):
        return "首行就是缩进语句，说明这是片段而不是完整文件"
    lowered = src.lower()
    for marker in _FRAGMENT_MARKERS:
        if marker.lower() in lowered:
            return f"代码里出现「{marker}」，说明只交了片段"
    # 语言别名统一走 normalize_lang：调用方若传 "py"/"c++" 而不是内部常量，
    # 旧写法 `lang == LANG_PYTHON` 会走错分支，把 Python 代码当成 C++ 去查 main。
    try:
        language = normalize_lang(lang)
    except ValueError:
        language = str(lang or "").strip().lower()
    if language == LANG_PYTHON:
        try:
            compile(src, "<code>", "exec")
        except SyntaxError as exc:
            return f"语法不完整：第 {exc.lineno} 行 {exc.msg}"
    elif language == "java":
        # Java 入口类名必须是 Main（runner 用 `java -cp dir Main` 启动），
        # 类名写错能编译但跑不起来，比编译失败更难查，这里提前挡住。
        if "class Main" not in src:
            return "Java 程序里没有 `class Main`，入口类名必须叫 Main"
        if "static void main" not in src.replace("\n", " "):
            return "Java 程序里没有 main 方法，说明不是完整文件"
    elif "main" not in lowered:
        return "程序里没有 main 入口，说明不是完整文件"
    return None


def hint_quality_issue(content: str) -> Optional[str]:
    """L1~L3 代码块检测；返回命中原因（None 表示干净）。

    同步 `prompts/templates/hints.md` 的检测口径：围栏 / def / return / #include /
    std:: / print( / for( / 方括号赋值。用正则匹配，便于覆盖 `def` 后换行这类写法。
    """
    text = str(content or "")
    hits = [label for pattern, label in _CODE_SIGNATURES if re.search(pattern, text)]
    return ",".join(dict.fromkeys(hits)) if hits else None




def run_solution(
    lang: str,
    code: str,
    cases: Sequence[Dict[str, Any]],
    *,
    checker_type: str = "exact",
    float_eps: float = 1e-6,
    time_limit_ms: int = 2000,
    compare_expected: bool = True,
    budget_ms: Optional[int] = None,
) -> BatchResult:
    """把一份代码在用例上跑一遍。

    `cases` 每项需含 `id` 与 `input`（`expected` 可选，`compare_expected=False` 时忽略）。

    `budget_ms`：整批累计执行预算。参考解在大规模数据上每条都跑满超时，
    不设预算就会「7 条 × 2 份解 × 10 秒」白磨；超预算即停，剩余条数记进
    `batch.skipped`，由上层决定是否降档或放弃该层。
    """
    language = normalize_lang(lang)
    batch = BatchResult(lang=language)
    # S7：整批只编译一次（旧实现每用例重编译，cpp 20 条要 12.3s）
    try:
        program = prepare_program(language, code)
    except RunnerEnvError as exc:
        batch.compile_error = f"{exc}"
        return batch
    try:
        if not program.ok:
            batch.compile_error = (program.compile_output or program.error)[:2000]
            return batch
        for case in cases:
            if budget_ms is not None and batch.total_elapsed_ms >= float(budget_ms):
                batch.skipped = len(cases) - len(batch.runs)
                break
            case_id = str(case.get("id") or len(batch.runs))
            expected = case.get("expected")
            result = run_prepared(
                program,
                str(case.get("input") or ""),
                int(time_limit_ms),
            )
            elapsed = float(result.get("elapsed_ms") or 0.0)
            batch.total_elapsed_ms += elapsed
            batch.max_elapsed_ms = max(batch.max_elapsed_ms, elapsed)
            verdict = str(result.get("verdict") or "re")
            compared: Optional[CompareResult] = None
            if verdict == VERDICT_CE:
                batch.compile_error = str(
                    result.get("compile_output") or result.get("stderr") or ""
                )[:2000]
            if verdict == VERDICT_AC and compare_expected and expected is not None:
                compared = compare(checker_type, str(expected), str(result.get("stdout") or ""), float_eps=float_eps)
                if not compared.ok:
                    verdict = "wa"
            batch.runs.append(
                CaseRun(
                    case_id=case_id,
                    verdict=verdict,
                    elapsed_ms=elapsed,
                    stdout=str(result.get("stdout") or ""),
                    stderr=str(result.get("stderr") or ""),
                    compare=compared,
                )
            )
            if verdict == VERDICT_CE:
                break
        return batch
    finally:
        release_program(program)


def batch_outputs(batch: BatchResult) -> Dict[str, str]:
    """把批量结果压成 `{case_id: stdout}`，只保留**干净跑完**的用例。

    TLE/RE 的输出是半截的，拿它当期望值会把错数据永久写进题库（设计 §5 ④）。
    """
    return {run.case_id: run.stdout for run in batch.runs if run.verdict == VERDICT_AC}


def failure_hint(
    batch: BatchResult,
    *,
    cases: Optional[Sequence[Dict[str, Any]]] = None,
    limit: int = 3,
) -> str:
    """把失败信息压成给 LLM 的修复提示：**带失败用例输入 + 期望/实际 + 完整 stderr**。

    只给"第几行不一致"模型无法复现；必须把该用例的输入原文一起喂回去，
    否则它只能猜题意，重试多少次都改不对。
    """
    by_id = {str(case.get("id")): case for case in (cases or [])}
    lines: List[str] = []
    if batch.compile_error:
        lines.append("编译错误原文：\n" + batch.compile_error[:1500])
    for run in batch.failures[:limit]:
        case = by_id.get(str(run.case_id)) or {}
        text = str(case.get("input") or "")
        if text:
            lines.append(f"用例 {run.case_id} 的输入（前 500 字）：\n{text[:500]}")
        if run.compare is not None and not run.compare.ok:
            detail = run.compare.detail
            expected = detail.get("expected_context") if isinstance(detail, dict) else None
            actual = detail.get("actual_context") if isinstance(detail, dict) else None
            lines.append(
                f"用例 {run.case_id} 判 {run.verdict}：{run.compare.reason}；"
                f"期望={expected}；实际={actual}；定位={detail}"
            )
        else:
            lines.append(
                f"用例 {run.case_id} 判 {run.verdict}：stderr={run.stderr[:1200]!r}"
            )
    return "\n".join(lines)

