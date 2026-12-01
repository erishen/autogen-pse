"""用 PSE 做投资周报。读取 prepare 生成的摘要，合并知识库后喂给 PSE 分析。"""

import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

BASE = Path(__file__).parent
sys.path.insert(0, str(BASE.parent.parent / "src"))
from autogen_pse import (  # noqa: E402
    configure_logging,
    create_pse_team,
    run_task,
    format_knowledge_context,
    retrieve_knowledge,
    settings,
)

PROMPT_FILE = BASE / "output/portfolio_review_prompt.md"

logger = logging.getLogger(__name__)


def clean_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def extract_data_date(task: str) -> str:
    """从任务文本中提取数据截止日期，如 2026年06月27日 → 20260627"""
    m = re.search(r"(\d{4})年(\d{2})月(\d{2})日", task)
    if m:
        return f"{m.group(1)}{m.group(2)}{m.group(3)}"
    return ""


# 新格式 trace_<YYYYMMDD>_<HHMMSS>_<毫秒>_<run_id>；毫秒、run_id 段可缺（旧文件）。
_TRACE_NAME_RE = re.compile(r"trace_(\d{8})_(\d{6})(?:_(\d{3}))?(?:_([0-9a-f]{6,12}))?")


def _trace_timestamp(trace_path: Path | None) -> str:
    """由 trace 文件名取生成时间（形如 trace_20260101_090000_123_ab12cd.json，
    兼容旧的 trace_{日期}_{时间}.json）；解析不出时返回空串。"""
    if trace_path is None:
        return ""
    m = _TRACE_NAME_RE.search(trace_path.stem)
    if not m:
        return ""
    date, clock = m.group(1), m.group(2)
    return f"{date[:4]}-{date[4:6]}-{date[6:]} {clock[:2]}:{clock[2:4]}:{clock[4:]}"


def _run_id_from_trace(trace_path: Path | None) -> str:
    """由 trace 文件名取 run_id；旧文件名没有这一段则返回空串。"""
    if trace_path is None:
        return ""
    m = _TRACE_NAME_RE.search(trace_path.stem)
    return (m.group(4) or "") if m else ""


def _source_content(msg) -> tuple[str, str]:
    """兼容两种消息形态：run_task 返回的 TextMessage，和 trace 里的 dict。"""
    if isinstance(msg, dict):
        return msg.get("source", "") or "", msg.get("content", "") or ""
    return getattr(msg, "source", "") or "", getattr(msg, "content", "") or ""


def extract_review(messages, ts: str = "", run_id: str = "") -> str | None:
    """从消息列表直接提取 Specialist 最终结论，**不读任何文件**。

    messages 用 run_task 返回的 `TaskResult.messages`（本次运行所有轮次）即可，
    多轮时取含「最终结论」的最长一条——与 trace 路径口径完全一致。
    """
    if not messages:
        return None

    specialist_msgs = []
    for msg in messages:
        source, content = _source_content(msg)
        if source != "Specialist" or not content.strip():
            continue
        # 只移除 AutoGen 的 DSML/xml 标签，保留 Markdown 中的 < > 字符（如「年化 < 2%」）
        clean = re.sub(
            r"</?\s*(tool_calls|invoke|parameter|read_file|write_file|bash|run_pytest|run_ruff)[^>]*>",
            "",
            content,
        ).strip()
        if clean:
            specialist_msgs.append(clean)

    if not specialist_msgs:
        return None

    meta = []
    if ts:
        meta.append(f"报告生成时间: {ts}")
    if run_id:
        meta.append(f"运行 ID: {run_id}")
    footer = f"\n\n---\n*{' · '.join(meta)}*" if meta else ""

    # 取 Specialist 中包含「最终结论」的最长消息（最完整版本）
    # 多个 cycle 时后轮消息可能被截断得更短，取最长而非最后
    best = ""
    for s in specialist_msgs:
        if re.search(r"^##\s*🎯?\s*最终结论", s, re.MULTILINE):
            if len(s) > len(best):
                best = s

    if not best:
        best = specialist_msgs[-1]  # fallback
    last = best

    # 用正则匹配行首的「最终结论」标题（避免匹配到表格中的文字引用）
    m = re.search(r"^##\s*🎯?\s*最终结论", last, re.MULTILINE)
    if m:
        result = last[m.start() :].strip()
        # 注意：绝不按 \n---\n 截断正文。Specialist 常在「市场回顾」与「关键发现」等
        # 章节之间用标准 markdown 分隔线，按第一个 --- 截断会把完整报告砍到几百字符，
        # 被 pse-review 的 validateReview 误判成「模型抽风」。整条 Specialist 回答即为报告。
        return f"# 投资组合诊断 — 最终结论\n\n{result}{footer}"

    # 无「最终结论」标记时，尝试从第一个核心章节开始截取
    # 尝试从五章节结构的第一个章节开始截取（越靠前越好，保留完整报告）
    for marker in [
        "### 市场回顾",
        "### 关键发现",
        "### 建议操作",
        "### 下周执行计划",
        "### 整体评估",
    ]:
        pos = last.find(marker)  # 用 find 而非 rfind，取最早出现位置
        if pos >= 0:
            return f"# 投资组合诊断 — 最终结论\n\n{last[pos:].strip()}{footer}"
    # 兜底：取全文（去掉开头的分析过程，寻找第一个 ### 标题）
    first_heading = re.search(r"^###\s+", last, re.MULTILINE)
    if first_heading:
        return f"# 投资组合诊断 — 最终结论\n\n{last[first_heading.start():].strip()}{footer}"
    # 最终兜底：取最后 30%
    cutoff = len(last) * 7 // 10
    return f"# 投资组合诊断 — 最终结论\n\n{last[cutoff:].strip()}"


def extract_review_from_trace(task: str, trace_path: Path) -> str | None:
    """从**本次**运行的 trace JSON 提取报告（trace 路径必填，不扫目录）。

    保留给「只有 trace、没有 TaskResult」的场景（回放历史文件、调试）；
    正常调用应优先用 `extract_review(result.messages)`，完全不需要读文件。
    文件损坏（半截 JSON、无权限）时记一条日志并返回 None，不向上抛——
    那会让一整轮已成功的分析在最后一步崩掉。
    """
    if trace_path is None or not trace_path.is_file():
        return None
    try:
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("trace 不可读，跳过报告提取（%s）: %s", trace_path, e)
        return None
    messages = [
        msg for cycle in trace.get("cycles", []) for msg in cycle.get("messages", [])
    ]
    return extract_review(
        messages,
        ts=_trace_timestamp(trace_path),
        run_id=_run_id_from_trace(trace_path),
    )


def is_usable_review(text: str) -> bool:
    """拦截退化输出：网关 fastpath 误命中时三角色会拿到同一句 canned reply，
    extract_review_from_trace 仍会「成功」抽出几百字符的问候语并落盘。
    真正的周报必须有最终结论标记 + 至少两个章节，且远长于一句问候。"""
    if not text or len(text.strip()) < 800:
        return False
    if "最终结论" not in text:
        return False
    return len(re.findall(r"^###\s+", text, re.MULTILINE)) >= 2


def _load_sanitize_rules() -> dict:
    """从 sanitize_rules.toml 加载后处理规则，文件不存在时返回空配置。"""
    rules_path = BASE / "sanitize_rules.toml"
    if rules_path.exists():
        return tomllib.loads(rules_path.read_text(encoding="utf-8"))
    return {}


_SANITIZE_RULES = _load_sanitize_rules()


def sanitize_review(text: str) -> str:
    """后处理：强制修正 LLM 输出的明显违规。
    规则从 sanitize_rules.toml 加载，支持：
    - 防御底仓卖出建议 → 改为持有观察（除非触发止损线）
    - 小额持仓的买卖建议 → 移除
    """
    if not _SANITIZE_RULES:
        return text

    defense_cfg = _SANITIZE_RULES.get("defense", {})
    small_cfg = _SANITIZE_RULES.get("small_position", {})

    defense_keywords = set(defense_cfg.get("keywords", []))
    stop_loss_pct = defense_cfg.get("stop_loss_pct", 30)
    threshold_wan = small_cfg.get("threshold_wan", 1.0)
    fixed_income_keywords = set(small_cfg.get("fixed_income_keywords", []))

    lines = text.split("\n")
    result = []
    for line in lines:
        stripped = line.strip()
        # 只处理建议操作行（以 - [优先级] 开头）
        if not re.match(r"^- \[[^\]]+\]\s*(卖出|买入|卖出|清仓)", stripped):
            result.append(line)
            continue

        # 提取金额
        amt_match = re.search(r"¥(\d+\.?\d*)\s*万", stripped)
        if not amt_match:
            result.append(line)
            continue
        amt_wan = float(amt_match.group(1))

        # 小额持仓过滤
        if fixed_income_keywords:
            is_fixed = any(kw in stripped for kw in fixed_income_keywords)
            if amt_wan < threshold_wan and is_fixed:
                continue

        # 防御底仓卖出检查 — 只看产品部分，不看「→」后的去向
        if defense_keywords:
            product_part = stripped.split("→")[0].split("|")[0]
            is_defense = any(kw in product_part for kw in defense_keywords)
            is_sell = any(kw in product_part for kw in ["卖出", "清仓"])
            if is_defense and is_sell:
                loss_match = re.search(r"[-−](\d+\.?\d*)%", stripped)
                loss = abs(float(loss_match.group(1))) if loss_match else 0
                if loss < stop_loss_pct:
                    line = re.sub(r"\[([^\]]+)\]\s*(卖出|清仓)", r"[\1] 持有观察（自动修正：未触发止损）", line)
                    line = line.replace("赎回后资金并入", "持有观察")
        result.append(line)
    return "\n".join(result)



# ── 金额回填（隐私模式）──
def _size_tier(total: float) -> str:
    """组合规模只落到档位，与 prepare.py 的 size_tier 保持同一套边界。"""
    if total <= 0:
        return "未知"
    for cap, label in (
        (100_000, "10万以下"),
        (500_000, "10-50万"),
        (2_000_000, "50-200万"),
    ):
        if total < cap:
            return label
    return "200万以上"


def _risk_label_mismatches(text: str, authoritative_pct: float) -> list[str]:
    """找「中高风险…X%」里与快照权威值不符的表述（允许 0.5 个百分点容差）。"""
    bad = []
    for m in re.finditer(r"中高风险[^。\n]{0,20}?([0-9]+(?:\.[0-9]+)?)\s*%", text):
        if abs(float(m.group(1)) - authoritative_pct) > 0.5:
            bad.append(m.group(0).strip())
    return bad


def annotate_risk_label(text: str) -> str:
    """口径校验：模型个别轮次会把「增长引擎占 X%」写成「中高风险占 X%」。

    权威值由 prepare 写进 meta（risk_mid_high_pct），这里只做比对与标注，
    不改模型原文，避免掩盖问题。
    """
    try:
        meta = json.loads((BASE / "output/portfolio_review_meta.json").read_text(encoding="utf-8"))
        authoritative = float(meta.get("risk_mid_high_pct"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return text
    bad = _risk_label_mismatches(text, authoritative)
    if not bad:
        return text
    hits = "、".join(f"「{b.replace('*', '').strip()}」" for b in bad)
    return text.rstrip() + (
        f"\n\n> ⚠️ 口径校验未通过：报告中有 {len(bad)} 处把不属于风险层级的占比写成了「中高风险」"
        f"（{hits}）。快照 risk_distribution 的中高 + 高合计为 {authoritative:.2f}%，请以此为准；"
        "上述被误用的数值通常来自「增长引擎」占比，两者含义不同，也不可互相替代。\n"
    )


def _redacted_footer(total: float) -> str:
    """脱敏页脚：只声明换算口径与档位，不写任何绝对金额。"""
    return (
        "\n\n---\n\n> 🔒 金额脱敏：本报告在「只给比例」的输入下生成，"
        "模型不知道组合总额；正文中模型自拟的金额已隐去。\n"
        f"> 换算口径：1 个百分点 = 组合总额的 1%（组合规模档位：{_size_tier(total)}，不披露具体额度）。\n"
    )


# prepare.py 在 PSE_REDACT_AMOUNTS=1 时只把金额换成占组合百分比，并写
# output/portfolio_review_meta.json 记录本机真实总额；模型按约定输出
# [[AMT:12.5]] 占位符，这里用总额把占位符还原成真实金额，全程不经过模型。
def backfill_amounts(text: str) -> str:
    meta_path = BASE / "output/portfolio_review_meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return text
    if not meta.get("redacted"):
        return text
    total = float(meta.get("total_assets") or 0)
    # 留一条本机诊断：回填是否真的生效，避免“以为脱敏了其实没有”。


    def repl(m):
        pct = float(m.group(1))
        if total <= 0:
            return "—"
        amt = total * pct / 100
        return f"¥{amt / 10000:.1f}万" if amt >= 10000 else f"¥{amt:.0f}"

    # 先清掉模型自己猜的金额，再回填占位符：顺序反过来会把刚填好的真实金额又打码。
    text = re.sub(r"¥\s*[\d,]+(?:\.\d+)?\s*万?", "[金额已按比例隐去]", text)
    text = re.sub(r"[\d,]+(?:\.\d+)?\s*万元", "[金额已按比例隐去]", text)
    text = re.sub(r"\[\[AMT:([\d.]+)\]\]", repl, text)
    try:
        (meta_path.parent / "last_backfill.log").write_text(
            f"total={total} out_chars={len(text)} masks={text.count('[金额已按比例隐去]')}",
            encoding="utf-8",
        )
    except OSError:
        pass
    if total > 0:
        # 换算口径只给比例与档位：报告可能被转贴出去，页脚不得出现具体总额，
        # 否则「正文脱敏、页脚泄底」，一份文件就足以反推组合规模。
        text = text.rstrip() + _redacted_footer(total)
    return text

async def main():
    if not PROMPT_FILE.exists():
        print(f"❌ 未找到 {PROMPT_FILE}，请先运行 prepare.py（make summarize）")
        return

    task = clean_ansi(PROMPT_FILE.read_text(encoding="utf-8"))
    data_date = extract_data_date(task)

    # 注入个人投资知识（可选）
    inject_kb = os.getenv("PSE_INJECT_KB", "1") not in ("0", "false", "False", "")
    if settings.has_knowledge_base and inject_kb:
        print("📚 正在检索个人投资知识库...")
        knowledge = retrieve_knowledge(settings.KNOWLEDGE_BASE_PATH)
        ctx = format_knowledge_context(knowledge)
        if ctx:
            task = f"{task}\n\n{ctx}"
            print("✅ 知识已注入分析上下文")
    else:
        reason = (
            "PSE_INJECT_KB 关闭（免费路线压低开场 token）"
            if (settings.has_knowledge_base and not inject_kb)
            else "未配置 KNOWLEDGE_BASE_PATH"
        )
        print(f"ℹ️ 跳过知识库检索（{reason}）")

    team = create_pse_team(task="portfolio-review")
    # 上游流损坏兜底重试：网关流式 failover 的极端情况下仍可能给客户端残留
    # 半行 SSE 帧，openai SDK 解析挂 JSONDecodeError 直接崩掉整轮
    # （2026-10-24 实况：deepseek 分支因此 exit 1，连 trace 都没留下）。
    # tsm-hub 侧已修复流截断处理（补 [DONE] + 丢残行），这里仅防其他上游
    # 损坏形态；最多重试 1 次，其他异常原样抛出。
    result = report = trace_file = None
    for attempt_no in (1, 2):
        try:
            # 默认关闭 verbose：避免把完整持仓消息打印到 stdout（容器日志若外发即泄露
            # PII）。需要调试时设 PSE_VERBOSE=1 临时开启。
            verbose = os.environ.get("PSE_VERBOSE", "") not in ("", "0", "false", "False")
            result, report, trace_file = await run_task(team, task, verbose=verbose)
            break
        except json.JSONDecodeError as e:
            if attempt_no == 2:
                raise
            print(f"⚠️ 上游返回损坏的 JSON 流（{e}），重试一次（第 {attempt_no}/2 次尝试）...")
    print(report.summary())

    # 从 run_task 返回的最后一轮消息直接提取，**不读 trace 文件**：
    # 没有文件这个共享介质，并发任务就不可能串台。返回值为空（旧版本 /
    # 消息缺失）时才回退到本次 trace，且路径仍是显式传入的那一份。
    ts = _trace_timestamp(trace_file)
    run_id = _run_id_from_trace(trace_file)
    review = None
    if result is not None:
        review = extract_review(result.messages, ts=ts, run_id=run_id)
    if review is None:
        logger.warning("[run %s] 消息中无可提取报告，回退读 trace: %s", run_id, trace_file)
        review = extract_review_from_trace(task, trace_file)
    if review and not is_usable_review(review):
        print(
            "⚠️ trace 中的 Specialist 输出疑似退化（长度/章节不足），未保存周报。"
            "检查网关 fastpath 是否误命中、或上游是否返回了 canned reply。"
        )
        # 不打印正文片段：stdout 会进 sidecar 工具日志，避免任何持仓文字外泄。
        review = None
    if review:
        review = sanitize_review(review)
        review = annotate_risk_label(review)
        review = backfill_amounts(review)
        model_name = settings.OPENAI_MODEL.split("/")[-1]  # 取模型名最后一段作为目录名
        model_dir = BASE / f"output/{model_name}"
        model_dir.mkdir(parents=True, exist_ok=True)
        review_file = model_dir / f"weekly_review_{data_date}.md"
        review_file.write_text(review, encoding="utf-8")
        # 周报含持仓结构与调仓建议，只让本机当前用户可读。
        os.chmod(review_file, 0o600)
        logger.info("[run %s] 周报已保存 → %s", run_id, review_file)
        print(f"✅ Review 已保存（run {run_id}）→ {review_file}")
    else:
        logger.warning("[run %s] 未能提取 review 内容（trace=%s）", run_id, trace_file)
        print(f"⚠️ 未能提取 review 内容（run {run_id}，trace 可能为空）")


if __name__ == "__main__":
    # 入口配一次日志：否则 [run xxx] 这类 info 会被 Python 默认的 lastResort 丢弃
    configure_logging()
    asyncio.run(main())
