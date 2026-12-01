"""RoundRobinGroupChat 编排层 — 含循环控制、执行 Trace 和 Token 统计。"""

import contextlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from autogen_agentchat.base import TaskResult
from autogen_agentchat.conditions import ExternalTermination, FunctionalTermination
from autogen_agentchat.messages import TextMessage
from autogen_agentchat.teams import RoundRobinGroupChat
from autogen_core.models import LLMMessage, UserMessage, SystemMessage, AssistantMessage
from autogen_ext.models.openai import OpenAIChatCompletionClient
from openai import APIStatusError

from .agents import (
    create_evaluator,
    create_planner,
    create_specialist,
)
from .config import settings
from .tools import AgentTokenStats, TokenReport, TokenTracker

logger = logging.getLogger(__name__)


def _is_413(e: Exception) -> bool:
    """判断是否为「请求过大」类限流（免费网关 Groq qwen ITPM=7000 的典型错误）。

    表现为 openai.APIStatusError: 413 或 rate_limit_exceeded 且消息含
    "Requested N tokens"（与 429 配额限流区分开，后者不该触发压缩重试）。
    """
    if getattr(e, "status_code", None) == 413:
        return True
    msg = str(e)
    return "Requested" in msg and "tokens" in msg and "rate_limit" in msg.lower()


def _truncate(msg: LLMMessage, max_chars: int) -> LLMMessage:
    """对超长消息做硬截断（保留头部），用于 413 自愈时压低上下文。"""
    content = getattr(msg, "content", None)
    if isinstance(content, str) and len(content) > max_chars:
        return UserMessage(
            content=(
                content[:max_chars]
                + f"\n…(上下文已截断以适配免费模型 7000 token 上限，"
                f"完整内容请从你已读取的文件获取)"
            ),
            source=msg.source,
        )
    return msg


def _compress_messages(messages: Sequence[LLMMessage]) -> list:
    """413 自愈上下文压缩（仅在命中 413 时调用，正常规模不触达）。

    免费网关 Groq qwen 的 ITPM=7000，而 PSE 顺序多智能体后期阶段（尤指
    Evaluator）上下文会累积到 ~9000+ token。Evaluator 通过 read_file 工具读取
    原始数据/报告来核验，**不依赖对话历史里的臃肿上下文**——所以这里可激进压缩：
    仅保留「系统提示 + 截断后的首条任务(指令头) + 截断后的最后一条消息(触发轮)」，
    把输入压到 ~4000 token 以下，同时不破坏 Evaluator 的核验能力（它靠工具重读）。
    """
    system = [m for m in messages if isinstance(m, SystemMessage)]
    rest = [m for m in messages if not isinstance(m, SystemMessage)]
    if len(rest) <= 1:
        return list(messages)
    first_user: UserMessage | None = None
    tail: list = []
    for m in rest:
        if first_user is None and isinstance(m, UserMessage):
            first_user = m
        else:
            tail.append(m)
    kept: list = list(system)
    # 任务指令头（~1500 字符≈750 token）足够让角色理解任务；原始数据由工具读取
    if first_user is not None:
        kept.append(_truncate(first_user, 1500))
    # 最后一条消息（触发本轮的角色输出/请求）截断到 ~2500 字符≈1250 token
    if tail:
        kept.append(_truncate(tail[-1], 2500))
    return kept


# ── 循环控制参数 ──
MAX_PARTIAL_RETRIES = int(os.getenv("PSE_MAX_PARTIAL_RETRIES", "3"))
MAX_FAIL_RETRIES = int(os.getenv("PSE_MAX_FAIL_RETRIES", "2"))
TURNS_PER_CYCLE = int(os.getenv("PSE_TURNS_PER_CYCLE", "9"))
PSE_TIMEOUT = int(os.getenv("PSE_TIMEOUT", "300"))

TRACE_DIR = settings.trace_dir


def _create_model_client() -> OpenAIChatCompletionClient:
    # 推理模型（deepseek-v4-flash, Kimi-K2.6 等）的 reasoning_tokens 计入 max_tokens，
    # 导致 content 被截断为空。解决方案：
    # - 推理模型：用 max_completion_tokens 代替 max_tokens，reasoning 不计入此预算
    # - 普通模型：用 max_tokens
    model_name = settings.OPENAI_MODEL.lower()
    is_reasoning = any(kw in model_name for kw in ["flash", "reasoner", "kimi", "r1", "v4"])

    kwargs: dict = dict(
        model=settings.OPENAI_MODEL,
        api_key=settings.OPENAI_API_KEY,
    )
    if is_reasoning:
        # max_completion_tokens: reasoning 不计入此预算，只限制最终输出
        kwargs["max_completion_tokens"] = int(os.getenv("PSE_MAX_TOKENS", "8192"))
    else:
        kwargs["max_tokens"] = int(os.getenv("PSE_MAX_TOKENS", "8192"))
    if settings.OPENAI_BASE_URL:
        kwargs["base_url"] = settings.OPENAI_BASE_URL
    if not settings.OPENAI_MODEL.startswith("gpt-"):
        kwargs["model_info"] = {
            "vision": False,
            "function_calling": True,
            "json_output": True,
            "structured_output": False,  # 非 OpenAI 模型不支持 structured output
            "family": "unknown",
        }
    inner = OpenAIChatCompletionClient(**kwargs, timeout=PSE_TIMEOUT)
    return _SafeModelClient(inner)


class _SafeModelClient(OpenAIChatCompletionClient):
    """包装 OpenAIChatCompletionClient，修复第三方 API 的兼容性问题：

    1. 空 user 消息填充占位符 — 推理模型可能返回 content=null，
       AutoGen 转为空字符串，某些 API 拒绝空 user 消息导致 400。
    2. 推理模型 content 为空时的两步处理 — 推理模型（如 deepseek-v4-flash、
       Kimi-K2.6）将全部输出放在 reasoning_content 中而 content=null。
       AutoGen 存入 thought 字段，content 为空字符串。
       处理流程：
       a) 优先重试：将 thought 摘要作为上下文，让模型输出正式中文结论
       b) 兜底回填：如果重试仍失败，将 thought 回填到 content（防止死循环）
    """

    def __init__(self, inner: OpenAIChatCompletionClient):
        # 不调用 super().__init__()，直接复用内部 client 的状态
        self.__dict__ = inner.__dict__.copy()
        self._inner = inner

    def _sanitize_messages(self, messages: Sequence[LLMMessage]) -> list[LLMMessage]:
        """过滤/修复可能导致 API 400 的消息。"""
        result = []
        for msg in messages:
            if isinstance(msg, UserMessage):
                content = msg.content
                # 空字符串或纯空白的 user 消息 → 填充占位符
                if isinstance(content, str) and not content.strip():
                    msg = UserMessage(
                        content="(继续执行上一条指令)",
                        source=msg.source,
                    )
                    logger.debug("替换空 user 消息: source=%s", msg.source)
            result.append(msg)
        return result

    def _has_real_content(self, result) -> bool:
        """判断 result.content 是否包含实质内容（非空白、非纯推理草稿）。"""
        if not isinstance(result.content, str):
            return bool(result.content)
        text = result.content.strip()
        if not text:
            return False
        # 如果 content 全是英文且超长，很可能是推理草稿
        cn_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
        if cn_chars == 0 and len(text) > 200:
            logger.warning("检测到纯英文长文本（%d字符），疑似推理草稿", len(text))
            return False
        return True

    def _backfill_thought(self, result):
        """兜底：将 thought 回填到 content，防止空消息死循环。"""
        if isinstance(result.content, str) and not result.content.strip():
            if result.thought and result.thought.strip():
                logger.warning("thought 回填（兜底）: thought 长度=%d", len(result.thought))
                result.content = result.thought
        return result

    async def create(self, messages, **kwargs):
        sanitized = self._sanitize_messages(messages)
        try:
            result = await self._inner.create(sanitized, **kwargs)
        except APIStatusError as e:
            # 免费网关（Groq qwen，ITPM=7000）在 PSE 后期阶段（Evaluator）因上下文
            # 累积超限而 413。这里做一次自愈：压缩历史后重试一次。前期阶段上下文小，
            # 不会命中此分支；非 413 的 API 错误原样抛出。
            if _is_413(e):
                logger.warning("413 上下文超限，压缩历史后重试一次（Evaluator 阶段）")
                result = await self._inner.create(_compress_messages(sanitized), **kwargs)
            else:
                raise

        if not self._has_real_content(result):
            if result.thought and result.thought.strip():
                # 第一步：将 thought 摘要作为上下文，重试让模型输出正式结论
                thought_preview = result.thought[:2000]
                context_msg = UserMessage(
                    content=(
                        f"你刚才完成了推理分析（摘要如下），请基于推理结果，"
                        f"直接输出正式的中文结论，严格按照格式要求，"
                        f"不要输出推理过程：\n\n{thought_preview}"
                    ),
                    source="user",
                )
                logger.warning(
                    "推理模型 content 为空（thought 长度=%d），带上下文重试",
                    len(result.thought),
                )
                try:
                    retry_result = await self._inner.create(
                        sanitized + [context_msg], **kwargs
                    )
                    if self._has_real_content(retry_result):
                        return retry_result
                    # 重试成功但内容仍无实质 → 兜底回填
                    logger.warning("重试后 content 仍无实质内容，兜底回填 thought")
                    return self._backfill_thought(retry_result)
                except Exception as e:
                    logger.error("重试失败: %s，兜底回填 thought", e)
                    return self._backfill_thought(result)
            else:
                logger.warning("content 为空且无 thought，无法处理")
        return result

    async def create_stream(self, messages, **kwargs):
        result = None
        async for chunk in self._inner.create_stream(self._sanitize_messages(messages), **kwargs):
            if isinstance(chunk, str):
                yield chunk
            else:
                result = chunk
                yield result


def _evaluator_verdict(messages) -> str | None:
    """最近一次 Evaluator 的判决（PASS/PARTIAL/FAIL/BLOCKED），无则 None。"""
    verdict: str | None = None
    for msg in messages:
        if not isinstance(msg, TextMessage) or msg.source != "Evaluator":
            continue
        content = msg.content
        if re.search(r"\bBLOCKED\b", content):
            verdict = "BLOCKED"
        elif re.search(r"\bPASS\b", content):
            verdict = "PASS"
        elif re.search(r"\bPARTIAL\b", content):
            verdict = "PARTIAL"
        elif re.search(r"\bFAIL\b", content):
            verdict = "FAIL"
    return verdict


def _delivery_confirmed(messages) -> bool:
    """交付/BLOCKED 只在 Evaluator 判决之后才算数。

    修复：Planner 第一轮规划时误抄 prompt 里的"交付完成"或"转 BLOCKED"
    字样，曾导致流水线提前终止、Specialist 从未发言。这里要求：
    - Planner 的"交付完成" → Evaluator 刚判 PASS
    - Planner 的"BLOCKED"   → Evaluator 刚判 BLOCKED/FAIL
    - Evaluator 自身说"交付完成"或"BLOCKED" → 始终有效
    """
    verdict = _evaluator_verdict(messages)
    for msg in messages:
        if not isinstance(msg, TextMessage):
            continue
        content = msg.content
        if msg.source == "Evaluator":
            if "交付完成" in content or re.search(r"\bBLOCKED\b", content):
                return True
        elif msg.source == "Planner":
            if "交付完成" in content and verdict == "PASS":
                return True
            if re.search(r"\bBLOCKED\b", content) and verdict in ("BLOCKED", "FAIL"):
                return True
    return False


def create_pse_team(
    model_client: Optional[OpenAIChatCompletionClient] = None,
    task: Optional[str] = None,
) -> RoundRobinGroupChat:
    if model_client is None:
        model_client = _create_model_client()

    planner = create_planner(model_client, task)
    specialist = create_specialist(model_client, task)
    evaluator = create_evaluator(model_client, task)

    text_term = FunctionalTermination(_delivery_confirmed)
    return RoundRobinGroupChat(
        participants=[planner, specialist, evaluator],
        termination_condition=text_term | ExternalTermination(),
        max_turns=TURNS_PER_CYCLE,
    )


class CycleResult:
    def __init__(
        self,
        outcome: str,
        summary: str,
        report: TokenReport,
        messages: list | None = None,
        reason: str = "",
    ):
        self.outcome = outcome
        self.summary = summary
        self.report = report
        self.messages = messages or []
        self.reason = reason


_REASON_RE = re.compile(r"原因码\**\s*[：:]\s*(\w+)", re.IGNORECASE)


def _complete_specialist_report(content: str) -> bool:
    """推理模型有时让 Evaluator 只发工具调用、不发文本判决，但 Specialist
    已经交付了结构完整的报告。此时 verdict 不该记成 TIMEOUT（trace 与
    sidecar 都会误判为「没出报告」），按交付成功记，并标注原因码。"""
    if not isinstance(content, str) or len(content.strip()) < 800:
        return False
    if "最终结论" not in content:
        return False
    return len(re.findall(r"^###\s+", content, re.MULTILINE)) >= 2


def _detect_outcome(messages: list) -> tuple[str, str, str]:
    """从消息列表中检测判决结果，返回 (outcome, reason_code, summary)。

    与 _delivery_confirmed 保持一致的时序约束：Planner 的"交付完成"/"BLOCKED"
    只有紧随 Evaluator 对应判决之后才算有效，否则视为误抄（忽略）。
    """
    last_text = ""
    verdict = _evaluator_verdict(messages)
    for msg in reversed(messages):
        if isinstance(msg, TextMessage) and msg.source in ("Planner", "Evaluator"):
            content = msg.content
            if msg.source == "Evaluator":
                if "交付完成" in content:
                    return "PASS", "OK", content[:2000]
                if re.search(r"\bBLOCKED\b", content):
                    return "BLOCKED", "UNKNOWN", content[:2000]
                for kw in ["PASS", "FAIL", "PARTIAL"]:
                    if re.search(rf"\b{kw}\b", content):
                        m = _REASON_RE.search(content)
                        return kw, (m.group(1).upper() if m else kw), content[:2000]
            elif "交付完成" in content and verdict == "PASS":
                return "PASS", "OK", content[:2000]
            elif re.search(r"\bBLOCKED\b", content) and verdict in ("BLOCKED", "FAIL"):
                return "BLOCKED", "UNKNOWN", content[:2000]
            if not last_text:
                last_text = content[:2000]

    # Evaluator 没有留下文本判决（常见于推理模型只发工具调用）时，
    # Specialist 的结构完整报告本身就是可交付成果。
    for msg in reversed(messages):
        if isinstance(msg, TextMessage) and msg.source == "Specialist":
            content = msg.content
            if _complete_specialist_report(content):
                return "PASS", "SPECIALIST_DELIVERY", content[:2000]

    return "TIMEOUT", "UNKNOWN", last_text


def _make_trace(report: TokenReport) -> dict:
    agents = {}
    for name, stats in report.agents.items():
        agents[name] = {
            "rounds": stats.rounds,
            "prompt_tokens": stats.prompt_tokens,
            "completion_tokens": stats.completion_tokens,
        }
    return {
        "total_rounds": report.total_rounds,
        "total_prompt": report.total_prompt,
        "total_completion": report.total_completion,
        "agents": agents,
        "cost_yuan": round(report.estimated_cost, 4),
    }


async def _run_one_cycle(
    team: RoundRobinGroupChat,
    task: str,
    verbose: bool,
) -> CycleResult:
    tracker = TokenTracker()
    messages = []
    aborted: Exception | None = None

    try:
        async for msg in team.run_stream(task=task):
            tracker.feed(msg)
            if isinstance(msg, TaskResult):
                continue
            messages.append(msg)
            if verbose:
                _print_message(msg)
    except Exception as e:  # 团队运行抛错（如 deepseek 流式网关侧损坏、免费模型 413 自愈后仍超限）
        aborted = e
        logger.error(
            "团队运行异常（已收集 %d 条历史消息用于降级恢复）: %s",
            len(messages),
            e,
        )

    # 统一把原始消息转为可序列化 dict。无论是否正常交付都保证 trace 能落盘，
    # 否则异常降级分支若直接塞原始 TextMessage 对象，_write_trace 的 json.dumps
    # 会抛 "Object of type TextMessage is not JSON serializable"（deepseek 流式
    # 网关侧崩时必现）。
    chat_log = [
        {"source": m.source, "content": m.content}
        for m in messages
        if isinstance(m, TextMessage)
    ]

    if aborted is not None:
        # 降级：即便未正常交付，也把已产出的 Specialist 报告提取出来，避免整轮崩溃
        # 导致 trace 不落盘、报告丢失。run_task 会据此写出 trace 并提取 review。
        return CycleResult(
            outcome="TIMEOUT",
            summary=f"团队运行异常降级: {aborted}",
            report=tracker.report,
            messages=chat_log,
            reason="ABORTED",
        )

    outcome, reason, summary = _detect_outcome(messages)
    return CycleResult(outcome, summary, tracker.report, chat_log, reason=reason)


def _task_brief(task: str, limit: int = 80) -> str:
    """取任务里第一行正文（跳过空行、Markdown 标题和分隔线）。

    portfolio-review 把整份提示词当 task 传入，首行固定是 `# 投资周报分析`，
    直接取首行会让每次运行的开始日志完全一样；正文首行带数据截止日期。
    """
    for line in task.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or set(s) <= {"-", "*", "=", "_"}:
            continue
        return s[:limit]
    return ""


async def run_task(
    team: RoundRobinGroupChat,
    task: str,
    verbose: bool = False,
) -> tuple[TaskResult, TokenReport, Path]:
    """跑完一轮任务，返回 (TaskResult, TokenReport, trace 路径)。

    trace 路径随返回值显式交给调用方：下游必须按「本次运行」的文件提取报告，
    不能取目录里 mtime 最新的 trace——demo / web_server / 后台任务并发时
    会互相串台，把别人的 Specialist 输出当成本期周报落盘。
    """
    traces = []
    all_reports = []
    partial_count = 0
    fail_count = 0
    last_verdict = ""
    cycle = 0
    started_at = datetime.now().isoformat()
    # 本次运行的唯一标识：同时出现在 trace 文件名、trace JSON、日志和
    # 周报页脚，四者能直接对上同一次运行（事后排查不再靠“大概那个时间点”）。
    run_id = uuid.uuid4().hex[:12]
    logger.info("[run %s] 开始任务：%s", run_id, _task_brief(task) or "(空任务)")

    current_task = task

    while True:
        cycle += 1
        cycle_start = datetime.now().isoformat()
        if verbose:
            print(f"\n{'─' * 60}")
            print(f"  🔄 第 {cycle} 次循环")
            print(f"{'─' * 60}")

        cycle_started = time.monotonic()
        try:
            result = await _run_one_cycle(team, current_task, verbose)
        except Exception:
            # 循环抛错时 trace 不会落盘，日志是唯一的现场：带上轮次与 run_id，
            # 才能区分“第 1 轮就崩”和“跑到第 4 轮才崩”。
            logger.exception(
                "[run %s] 第 %d 轮执行异常，终止（trace 未写出）", run_id, cycle
            )
            raise
        cycle_elapsed = time.monotonic() - cycle_started
        cycle_end = datetime.now().isoformat()
        last_verdict = result.outcome
        all_reports.append(result.report)

        trace_entry = {
            "cycle": cycle,
            "started": cycle_start,
            "ended": cycle_end,
            "outcome": result.outcome,
            "reason": result.reason,
            "verdict_summary": result.summary[:2000],
            "token": _make_trace(result.report),
            "messages": result.messages,
        }
        traces.append(trace_entry)
        logger.info(
            "[run %s] 第 %d 轮：%s（%s，%d tokens，%.1fs）",
            run_id,
            cycle,
            result.outcome,
            (result.reason or "-")[:60],
            result.report.total_prompt + result.report.total_completion,
            cycle_elapsed,
        )

        if result.outcome == "PASS":
            if verbose:
                print("\n✅ 交付完成")
            break

        if result.outcome == "PARTIAL":
            partial_count += 1
            if partial_count > MAX_PARTIAL_RETRIES:
                current_task = (
                    f"连续 PARTIAL {partial_count} 次，已达上限。"
                    f"最近原因: {result.reason}。"
                    f"请评估是否仍有可交付内容，或宣布 BLOCKED。\n\n"
                    f"原始任务: {task}\n\n"
                    f"最近判决: {result.summary}"
                )
                continue
            current_task = (
                f"上一轮 Evaluator 判决 PARTIAL (原因: {result.reason})。"
                f"请修复以下问题后重新提交：\n\n{result.summary}"
            )
            continue

        if result.outcome == "FAIL":
            fail_count += 1
            fail_rem = MAX_FAIL_RETRIES - fail_count
            if fail_rem < 0:
                if verbose:
                    print(f"\n❌ 连续 FAIL {MAX_FAIL_RETRIES}+ 次，强制 BLOCKED")
                break
            current_task = (
                f"上一轮被判 FAIL (原因: {result.reason})。请基于原始任务重新制定计划。"
                f"（剩余重试次数: {fail_rem}）\n\n"
                f"原始任务: {task}\n\n"
                f"失败原因: {result.summary}"
            )
            continue

        if verbose:
            print(f"\n⏹ 退出: {result.outcome}")
        break

    if fail_count > MAX_FAIL_RETRIES:
        last_verdict = f"FAIL→BLOCKED（{MAX_FAIL_RETRIES}次FAIL后自动终止）"
    elif partial_count > MAX_PARTIAL_RETRIES:
        last_verdict = f"PARTIAL→BLOCKED（{MAX_PARTIAL_RETRIES}次PARTIAL后自动终止）"

    merged = TokenReport()
    for r in all_reports:
        merged.total_rounds += r.total_rounds
        merged.total_prompt += r.total_prompt
        merged.total_completion += r.total_completion
        for name, stats in r.agents.items():
            existing = merged.agents.setdefault(name, AgentTokenStats(name=name))
            existing.rounds += stats.rounds
            existing.prompt_tokens += stats.prompt_tokens
            existing.completion_tokens += stats.completion_tokens

    trace_file = _write_trace(
        started_at, last_verdict, cycle, traces, merged, task, run_id=run_id
    )
    logger.info(
        "[run %s] 结束：%s（%d 轮，%d tokens），trace=%s",
        run_id,
        last_verdict,
        cycle,
        merged.total_prompt + merged.total_completion,
        trace_file,
    )
    if verbose:
        print(f"\n📋 执行 Trace → {trace_file}")

    _cleanup_old_traces()

    # 把**所有轮次**的消息按顺序放进 TaskResult：调用方可以直接从返回值提取
    # 报告，不必再读 trace 文件（读文件是并发串台的根源）。必须是全部轮次而
    # 不是最后一轮——PARTIAL / FAIL 会继续下一轮，最后交付的那轮可能比前一轮
    # 短，只看最后一轮会让周报比以前短一截。trace 里存的是 dict，而 TaskResult
    # 是 pydantic 模型、只接受真实消息对象，这里再转回 TextMessage。
    all_messages = [
        TextMessage(content=m["content"], source=m["source"])
        for t in traces
        for m in t["messages"]
    ]

    return (
        TaskResult(
            messages=all_messages,
            stop_reason=f"Evaluator 最终判决: {last_verdict}（{cycle}次循环）",
        ),
        merged,
        trace_file,
    )


def _cleanup_old_traces() -> None:
    """清理 7 天前的 trace 文件，并保留最新 40 个（防止单日多次运行撑爆目录）。

    同时清掉进程被杀 / 磁盘满时残留的 `.trace_*.tmp`（原子写的临时文件，
    不会走到 os.replace，只扫 `trace_*.json` 是看不到它们的）。
    """
    cutoff = time.time() - 7 * 86400
    MAX_TRACES_KEEP = 40
    # 正常临时文件只存活到 fsync + replace，几秒钟内；超过 1 小时的一定是
    # 残留。留 1 小时窗口，避免删掉并发运行正在写的临时文件。
    TMP_MAX_AGE = 3600
    trace_dir = TRACE_DIR
    if not trace_dir.exists():
        return

    for f in trace_dir.glob(".trace_*.tmp"):
        try:
            if f.stat().st_mtime < time.time() - TMP_MAX_AGE:
                f.unlink()
        except OSError:
            pass

    # 一次遍历就拿到 (mtime, path)：原实现先按 st_mtime 排序、再逐个重扫 stat，
    # 并发清理时 glob 出来的文件可能在两次 stat 之间消失，FileNotFoundError
    # 会从这个清理函数抛出去，把一轮 trace 已写完、报告已提取的运行打挂。
    statted = []
    for f in trace_dir.glob("trace_*.json"):
        try:
            statted.append((f.stat().st_mtime, f))
        except OSError:
            continue  # 已被另一个进程删掉，跳过
    statted.sort()
    candidates = [f for _mtime, f in statted]
    # 双条件都满足才删：超过 7 天，且不在最新 40 个名单内
    protected = set(candidates[-MAX_TRACES_KEEP:])
    stale = [f for mtime, f in statted if mtime < cutoff and f not in protected]
    for f in stale:
        try:
            f.unlink()
        except OSError:
            pass


def _write_trace(
    started_at: str,
    verdict: str,
    total_cycles: int,
    traces: list,
    report: TokenReport,
    task: str,
    run_id: str | None = None,
) -> Path:
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    # 未显式传入时自己生成：独立调用 _write_trace（测试 / 回放）也能得到
    # 文件名与 JSON 里一致的 run_id。
    run_id = run_id or uuid.uuid4().hex[:12]

    total_prompt = sum(r["token"]["total_prompt"] for r in traces if "token" in r)
    total_completion = sum(
        r["token"]["total_completion"] for r in traces if "token" in r
    )

    trace_data = {
        "run_id": run_id,
        "started_at": started_at,
        "ended_at": datetime.now().isoformat(),
        "verdict": verdict,
        "total_cycles": total_cycles,
        "total_prompt_tokens": total_prompt,
        "total_completion_tokens": total_completion,
        "total_tokens": total_prompt + total_completion,
        "cycles": traces,
        "task": task[:500],
    }

    # 文件名精确到毫秒并带 run_id：同名 trace 互相覆盖会让并发运行的报告串台
    # （只到秒时同秒两次运行必然撞名）。run_id 同时写进 trace JSON、日志和
    # 周报页脚，三处能直接串起来定位同一次运行。
    now = datetime.now()
    ts = now.strftime("%Y%m%d_%H%M%S")
    ms = f"{now.microsecond // 1000:03d}"
    trace_file = TRACE_DIR / f"trace_{ts}_{ms}_{run_id}.json"

    # 原子写：先写同目录临时文件，chmod 后再 os.replace 换名。直接 write_text
    # 一旦进程被杀 / 磁盘满，目录里会留下半截 JSON，下游读到会直接
    # JSONDecodeError，把整轮报告白白丢掉。
    fd, tmp_name = tempfile.mkstemp(dir=TRACE_DIR, prefix=".trace_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(trace_data, ensure_ascii=False, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        # trace 的 cycles.messages 含完整任务 prompt（持仓结构）；等同业务数据。
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, trace_file)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return trace_file


def _print_message(message) -> None:
    if isinstance(message, TextMessage):
        print(f"\n{'=' * 60}\n[{message.source}]\n{'=' * 60}\n{message.content}")
