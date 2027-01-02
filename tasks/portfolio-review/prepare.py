"""投资周报生成器 — 从 asset-lens 生成结构化摘要。"""

import csv
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).parent  # tasks/portfolio-review/
load_dotenv(BASE.parent.parent / ".env")

ASSET_LENS_DIR = os.getenv("ASSET_LENS_DIR")
MONEY_CSV_DIR = os.getenv("MONEY_CSV_DIR")
if not ASSET_LENS_DIR or not MONEY_CSV_DIR:
    sys.exit("请先配置 .env 中的 ASSET_LENS_DIR 和 MONEY_CSV_DIR")
# 统一从项目根解析相对路径，与 prepare_market.py 行为一致
_project_root = BASE.parent.parent
ASSET_LENS = (_project_root / ASSET_LENS_DIR).resolve() if not Path(ASSET_LENS_DIR).is_absolute() else Path(ASSET_LENS_DIR)
CSV_DIR = (_project_root / MONEY_CSV_DIR).resolve() if not Path(MONEY_CSV_DIR).is_absolute() else Path(MONEY_CSV_DIR)
# 基金层风控（quant/stock-algo-lume，本地）。可选：.env 的 LUME_DIR 优先；缺省按 monorepo 相对位置找。
# 不设必填校验——干净 clone / 没有 lume 时周报照出，只在 prompt 里声明「基金层风控缺失」。
LUME_DIR = os.getenv("LUME_DIR", "")
if LUME_DIR:
    LUME = (_project_root / LUME_DIR).resolve() if not Path(LUME_DIR).is_absolute() else Path(LUME_DIR)
else:
    LUME = (_project_root.parent.parent / "quant" / "stock-algo-lume").resolve()

_MARKET_INDICES = os.getenv("MARKET_INDICES")
if not _MARKET_INDICES:
    sys.exit("请先配置 .env 中的 MARKET_INDICES（逗号分隔的指数列名）")
MARKET_INDICES = [name.strip() for name in _MARKET_INDICES.split(",")]

# ── 金额脱敏（隐私模式）──
# PSE_REDACT_AMOUNTS=1 时，提示词里所有绝对金额都换成「占组合百分比」，
# 组合规模只以档位出现；报告中的真实金额由 run.py 用 output/portfolio_review_meta.json 回填。
REDACT_AMOUNTS = os.getenv("PSE_REDACT_AMOUNTS", "").strip().lower() in {"1", "true", "yes", "on"}
_TOTAL_ASSETS = 0.0


def size_tier(total: float) -> str:
    if total <= 0:
        return "未知"
    for cap, label in (
        (100_000, "10万以下"),
        (500_000, "10-50万"),
        (2_000_000, "50-200万"),
        (float("inf"), "200万以上"),
    ):
        if total < cap:
            return label
    return "未知"


def mid_high_risk_pct(data: dict) -> float:
    """中高风险（中高 + 高）合计占比，作为报告里该口径的唯一权威值。

    报告曾把「增长引擎 12.95%」写成「中高风险资产占 12.95%」，与快照的
    中高 5.88% + 高 3.18% = 9.06% 自相矛盾；这里把权威值算出来写进提示词与 meta，
    由 run.py 事后比对。
    """
    rd = data.get("risk_distribution", {})
    total = 0.0
    for level in ("中高", "高"):
        raw = str(rd.get(level, {}).get("percentage", "0")).strip().rstrip("%")
        try:
            total += float(raw)
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def pct_of_total(value, total: float = None) -> str:
    t = total if total is not None else _TOTAL_ASSETS
    if not t:
        return "—"
    return f"{float(value) / t * 100:.1f}%"


def amount(value, total: float = None) -> str:
    """金额文本。脱敏模式返回占组合百分比，否则返回 ¥X 万/元。"""
    if REDACT_AMOUNTS:
        return pct_of_total(value, total)
    v = float(value)
    return f"¥{v / 10000:.1f}万" if v >= 10000 else f"¥{v:.0f}"


def paren_amount(value, total: float = None) -> str:
    """「（¥X万）」片段；脱敏模式下为空，避免和同行的百分比重复。"""
    if REDACT_AMOUNTS:
        return ""
    return f"（{amount(value, total)}）"

_CURRENCY_RE = re.compile(r"¥\s*[\d,]+(?:\.\d+)?\s*万?|[\d,]+(?:\.\d+)?\s*万元")


def scrub_amounts(text: str) -> str:
    """把任意文本里的货币金额抹掉（用于上一期复盘、市场笔记等外部来源）。"""
    if not text:
        return text
    return _CURRENCY_RE.sub("［金额已隐去］", text)





# ── 数据加载 ──


def _latest_output_file(suffix: str) -> Path:
    output_dir = ASSET_LENS / "output"
    files = sorted(output_dir.glob(f"投资收益率分析_*{suffix}"), reverse=True)
    return (
        files[0]
        if files
        else output_dir / f"投资收益率分析_{datetime.now():%Y%m%d}{suffix}"
    )


def asset_lens_env() -> dict:
    """给 asset-lens 子进程的环境：把 uv venv 隔离到它自己的目录，避免继承
    autogen-pse 的 UV_PROJECT_ENVIRONMENT（容器内被 PSE_UV_VENV_ROOT 重定向）。
    否则 asset-lens 的 `uv run --no-sync` 会用 autogen 的 venv，缺 pandas 等依赖。
    容器（PSE_UV_VENV_ROOT 已设）指向 $PSE_UV_VENV_ROOT/asset-lens，并确保已同步；
    本地指向项目自身的 .venv，行为不变。"""
    env = dict(os.environ)
    venv_root = os.getenv("PSE_UV_VENV_ROOT")
    if venv_root:
        project_venv = str(Path(venv_root) / "asset-lens")
        env["UV_PROJECT_ENVIRONMENT"] = project_venv
        if not (Path(project_venv) / "pyvenv.cfg").exists():
            print("🔄 首次为 asset-lens 构建容器私有 venv（uv sync）…", flush=True)
            subprocess.run(
                ["uv", "sync"],
                cwd=str(ASSET_LENS),
                env=env,
                capture_output=True,
                text=True,
                timeout=600,
                check=True,
            )
    else:
        env.pop("UV_PROJECT_ENVIRONMENT", None)
    return env


def load_json() -> dict:
    subprocess.run(
        ["make", "calculate"],
        cwd=str(ASSET_LENS),
        env=asset_lens_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    path = _latest_output_file(".json")
    return json.loads(path.read_text(encoding="utf-8"))


def get_csv_date() -> str:
    """返回最新 money-csv 数据日期（YYYYMMDD）。"""
    dirs = sorted(CSV_DIR.glob("money_csv_*"), reverse=True)
    if not dirs:
        return ""
    with open(dirs[0] / "资产汇总-表格 1.csv") as f:
        rows = list(csv.DictReader(f))
    return rows[-1]["日期"].replace(".", "")


def refresh_asset_lens() -> None:
    """数据过期时自动刷新本地快照。

    analyze 负责产出 prepare.py 依赖的 投资收益率分析_*.json；calculate 与
    compare 虽不写该 JSON，但能保证收益重算与市场对比为最新，故一并执行。
    """
    for target in ("calculate", "analyze", "compare"):
        print(f"🔄 自动刷新：make {target}（asset-lens）", flush=True)
        try:
            subprocess.run(
                ["make", target],
                cwd=str(ASSET_LENS),
                env=asset_lens_env(),
                check=True,
                capture_output=True,
                text=True,
                timeout=300,
            )
        except subprocess.CalledProcessError as e:
            err = (e.stderr or e.stdout or str(e))[:800]
            sys.exit(f"❌ 自动刷新失败（make {target}）：{err}")


def check_freshness(json_path: Path) -> None:
    """检查 JSON 数据日期是否与最新 CSV 一致；不一致则自动刷新 asset-lens 后重试。"""
    import re

    m = re.search(r"(\d{8})", json_path.name)
    if not m:
        return
    json_date = m.group(1)
    csv_date = get_csv_date()
    if not csv_date:
        return
    if json_date < csv_date:
        print(
            f"⚠️ 数据过期: JSON 截止 {json_date}，CSV 已有 {csv_date} 的数据，"
            f"自动执行 make calculate / analyze / compare 刷新…",
            flush=True,
        )
        refresh_asset_lens()
        # 刷新后重新取最新 JSON 并复检
        json_path = _latest_output_file(".json")
        m2 = re.search(r"(\d{8})", json_path.name)
        new_date = m2.group(1) if m2 else ""
        if new_date and new_date < csv_date:
            print(
                f"❌ 自动刷新后仍数据过期: JSON 截止 {new_date}，CSV 已有 {csv_date} 的数据\n"
                f"   请检查 asset-lens 的数据源（REAL_DATA_PATH）是否包含最新 CSV。"
            )
            sys.exit(1)
        print(f"✅ 已刷新至 {new_date}", flush=True)


def load_products() -> list:
    path = _latest_output_file(".csv")
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _get_exchange_rates() -> tuple[float, float]:
    """从 money-csv 最后一行提取美元/港元汇率。"""
    dirs = sorted(CSV_DIR.glob("money_csv_*"), reverse=True)
    if not dirs:
        return 1.0, 1.0
    f = dirs[0] / "资产汇总-表格 1.csv"
    if not f.exists():
        return 1.0, 1.0
    with open(f, encoding="utf-8-sig") as fp:
        rows = list(csv.DictReader(fp))
    if not rows:
        return 1.0, 1.0
    last = rows[-1]
    try:
        usd = float(str(last.get("美元汇率", "1")).replace("%", ""))
        hkd = float(str(last.get("港元汇率", "1")).replace("%", ""))
    except (ValueError, TypeError):
        return 1.0, 1.0
    return usd, hkd


# ── 报告生成 ──


def _get_val(ev: dict, key: str) -> str:
    return ev.get(key, "?")


def build_overview(data: dict) -> str:
    ev = data.get("comprehensive_evaluation", {})

    def g(k):
        return _get_val(ev, k)

    total = float(g("total_current_amount"))
    if REDACT_AMOUNTS:
        rows = [
            f"- 组合规模档位: {size_tier(total)}（金额已脱敏，仅提供比例）",
            f"- 总投入: 占当前组合 {pct_of_total(g('total_investment'), total)}",
            f"- 已实现收益: +{pct_of_total(g('realized_profit'), total)}（占组合）",
            f"- 未实现收益: +{pct_of_total(g('unrealized_profit'), total)}（占组合）",
        ]
    else:
        rows = [
            f"- 当前总资产: {total / 10000:.2f}万元",
            f"- 总投入: {float(g('total_investment')) / 10000:.2f}万元",
            f"- 已实现收益: +{float(g('realized_profit')) / 10000:.2f}万元",
            f"- 未实现收益: +{float(g('unrealized_profit')) / 10000:.2f}万元",
        ]
    rows += [
        f"- 整体收益率: {g('overall_return_rate')}（含已实现收益口径，本报告采用）",
        f"- 当前持仓浮盈口径: {data.get('portfolio_summary', {}).get('overall_return_rate', '?')}"
        "（仅未实现，见快照 portfolio_summary；与上一行口径不同，不可互相替代、不可相加）",
        f"- 中高风险合计: {mid_high_risk_pct(data):.2f}%（快照 risk_distribution 的中高 + 高）"
        "——报告里凡提「中高风险」必须用此数，**不得与「增长引擎」占比混用**",
        f"- 加权年化收益率: {g('weighted_annual_return')}",
        f"- 时间加权年化: {g('time_weighted_return')}",
    ]
    return "\n".join(rows)


def build_allocation(data: dict, products: list = None) -> str:
    """输出资产配置，与 build_role_breakdown 保持一致的黄金修正。

    type_distribution 按产品「类型」字段聚合，但华安黄金ETF联接A 类型是"基金"实际是黄金。
    这里同步修正：将名称含黄金关键词的基金金额从"基金"移到"黄金"，避免两个数据源冲突。
    """
    items = data.get("type_distribution", {})
    # 先复制一份，避免修改原始 data
    adjusted = {}
    for name, info in items.items():
        adjusted[name] = {"percentage": info.get("percentage", "?"), "total_value": float(info.get("total_value", 0))}

    # 修正：名称含黄金关键词的基金从"基金"移到"黄金"
    if products:
        gold_keywords = set(os.getenv("GOLD_KEYWORDS", "黄金,gold").split(","))
        gold_types = set(os.getenv("GOLD_TYPES", "黄金").split(","))
        growth_types = set(os.getenv("GROWTH_TYPES", "基金,美元基金,美元基金（美元）,美股,定投基金,ETF,个股").split(","))
        gold_fund_amt = 0.0
        for r in products:
            typ = r.get("类型", "")
            name = r.get("\ufeff名称", r.get("名称", ""))
            if typ in growth_types and any(kw in name for kw in gold_keywords):
                try:
                    gold_fund_amt += float(r.get("当前金额", "0") or "0")
                except (ValueError, TypeError):
                    continue
        if gold_fund_amt > 0 and "基金" in adjusted and "黄金" in adjusted:
            # 从基金扣除，加到黄金
            adjusted["基金"]["total_value"] -= gold_fund_amt
            adjusted["黄金"]["total_value"] += gold_fund_amt
            # 重新计算百分比
            total_all = sum(v["total_value"] for v in adjusted.values())
            if total_all > 0:
                for v in adjusted.values():
                    v["percentage"] = f"{v['total_value'] / total_all * 100:.2f}%"

    lines = []
    sorted_items = sorted(
        adjusted.items(),
        key=lambda x: x[1]["total_value"],
        reverse=True,
    )
    for _name, info in sorted_items:
        pct = info["percentage"]
        amt = info["total_value"]
        lines.append(f"  {_name}: {pct}{paren_amount(amt)}")
    return "\n".join(lines)


def build_role_breakdown(data: dict, products: list) -> str:
    """按资产角色分层计算占比，供 Specialist 引用（避免用风险分布替代）。

    注意：type_distribution 按产品「类型」字段聚合，但某些产品类型与资产角色不一致
    （如华安黄金ETF联接A 类型是"基金"但实际是黄金持仓）。
    因此在产品级别用关键词重新分类：名称含黄金关键词的基金 → 归入黄金而非增长引擎。
    """
    items = data.get("type_distribution", {})
    growth_types = set(os.getenv("GROWTH_TYPES", "基金,美元基金,美元基金（美元）,美股,定投基金,ETF,个股").split(","))
    defense_types = set(os.getenv("DEFENSE_TYPES", "债券,特别国债,公募固收,高端理财").split(","))
    liquid_types = set(os.getenv("LIQUID_TYPES", "理财,货币,券商理财").split(","))
    gold_types = set(os.getenv("GOLD_TYPES", "黄金").split(","))
    gold_keywords = set(os.getenv("GOLD_KEYWORDS", "黄金,gold").split(","))

    # 先按 type_distribution 聚合
    growth_pct, growth_amt = 0.0, 0.0
    defense_pct, defense_amt = 0.0, 0.0
    liquid_pct, liquid_amt = 0.0, 0.0
    gold_pct, gold_amt = 0.0, 0.0

    for name, info in items.items():
        pct = float(str(info.get("percentage", "0%")).rstrip("%"))
        amt = float(info.get("total_value", 0))
        if name in growth_types:
            growth_pct += pct
            growth_amt += amt
        elif name in defense_types:
            defense_pct += pct
            defense_amt += amt
        elif name in liquid_types:
            liquid_pct += pct
            liquid_amt += amt
        elif name in gold_types:
            gold_pct += pct
            gold_amt += amt

    # 修正：名称含黄金关键词的产品从增长引擎移到黄金
    gold_fund_amt = 0.0
    for r in products:
        typ = r.get("类型", "")
        name = r.get("\ufeff名称", r.get("名称", ""))
        if typ in growth_types and any(kw in name for kw in gold_keywords):
            try:
                amt = float(r.get("当前金额", "0") or "0")
            except (ValueError, TypeError):
                continue
            gold_fund_amt += amt

    if gold_fund_amt > 0:
        # 从增长引擎扣除，加到黄金
        total_assets = growth_amt + defense_amt + liquid_amt + gold_amt
        if total_assets > 0:
            shift_pct = gold_fund_amt / total_assets * 100
        else:
            shift_pct = 0.0
        growth_amt -= gold_fund_amt
        growth_pct -= shift_pct
        gold_amt += gold_fund_amt
        gold_pct += shift_pct

    # ── 形式视角（原始四行，保留不变）──
    formal_lines = (
        f"  增长引擎: {growth_pct:.2f}%{paren_amount(growth_amt)}\n"
        f"  防御底仓: {defense_pct:.2f}%{paren_amount(defense_amt)}\n"
        f"  流动性储备: {liquid_pct:.2f}%{paren_amount(liquid_amt)}\n"
        f"  黄金: {gold_pct:.2f}%{paren_amount(gold_amt)}"
    )

    # ── 功能视角：将 DEFENSIVE_LIQUID_TYPES 从流动性移入防御 ──
    defensive_liquid_types = set(
        os.getenv("DEFENSIVE_LIQUID_TYPES", "理财,高端理财").split(",")
    )
    # 只取同时存在于 liquid_types 中的类型（避免误移动已在防御中的高端理财）
    dl_names = defensive_liquid_types & liquid_types

    dl_pct, dl_amt = 0.0, 0.0
    for name, info in items.items():
        if name in dl_names:
            pct = float(str(info.get("percentage", "0%")).rstrip("%"))
            amt = float(info.get("total_value", 0))
            dl_pct += pct
            dl_amt += amt

    func_lines = ""
    if dl_amt > 0:
        func_defense_pct = defense_pct + dl_pct
        func_defense_amt = defense_amt + dl_amt
        func_liquid_pct = liquid_pct - dl_pct
        func_liquid_amt = liquid_amt - dl_amt
        dl_display = "、".join(sorted(dl_names))
        func_lines = (
            f"\n\n  ▶ 功能视角（{dl_display}视为防御）：\n"
            f"    增长引擎: {growth_pct:.2f}%{paren_amount(growth_amt)}\n"
            f"    防御（含低波理财）: {func_defense_pct:.2f}%{paren_amount(func_defense_amt)}\n"
            f"    纯流动性: {func_liquid_pct:.2f}%{paren_amount(func_liquid_amt)}\n"
            f"    黄金: {gold_pct:.2f}%{paren_amount(gold_amt)}\n"
            f"    ⚠️ {dl_display}为低波固收产品（90+天持有期，本金安全），功能上等价防御底仓。\n"
            f"    分析配置比例是否合理时，必须以功能视角为准；形式视角仅供合规参考。"
        )

    return formal_lines + func_lines


def build_growth_details(products: list) -> str:
    """列出增长引擎每只产品的关键数据，供 Specialist 逐只分析加减仓。"""
    growth_types = {"基金", "美元基金", "美元基金（美元）", "美股", "定投基金", "ETF", "个股"}
    gold_keywords = set(os.getenv("GOLD_KEYWORDS", "黄金,gold").split(","))
    skip_keywords = set(os.getenv("GROWTH_SKIP_KEYWORDS", "").split(",")) if os.getenv("GROWTH_SKIP_KEYWORDS") else set()
    skip_platforms = set(os.getenv("GROWTH_SKIP_PLATFORMS", "").split(",")) if os.getenv("GROWTH_SKIP_PLATFORMS") else set()
    usd_rate, hkd_rate = _get_exchange_rates()
    amt_col = "占组合" if REDACT_AMOUNTS else "金额"
    lines = [f"| 名称 | 平台 | {amt_col} | 天数 | 实亏 | 年化 |", "|------|------|:---:|:---:|:---:|:---:|"]
    for r in products:
        typ = r.get("类型", "")
        if typ not in growth_types:
            continue
        name = r.get("\ufeff名称", r.get("名称", ""))
        # 排除黄金类基金（已归入黄金持仓明细）
        if any(kw in name for kw in gold_keywords):
            continue
        if any(kw in name for kw in skip_keywords):
            continue
        plat = r.get("所属平台", "")
        if plat in skip_platforms:  # 不展示的平台
            continue
        try:
            amt = float(r.get("当前金额", "0") or "0")
            # 汇率转换：根据平台选择对应汇率
            usd_platforms = set(os.getenv("GROWTH_USD_PLATFORMS", "").split(",")) if os.getenv("GROWTH_USD_PLATFORMS") else set()
            hkd_platforms = set(os.getenv("GROWTH_HKD_PLATFORMS", "").split(",")) if os.getenv("GROWTH_HKD_PLATFORMS") else set()
            if "美元" in typ or plat in usd_platforms:
                amt *= usd_rate
            elif plat in hkd_platforms:
                amt *= hkd_rate
            days = int(r.get("投资天数", "0") or "0")
            real_val = float(r.get("实际收益率(%)", "0") or "0")
            ann = float(r.get("年化收益率(%)", "0") or "0")
        except (ValueError, TypeError):
            continue
        lines.append(
            f"| {name} | {plat} | {amount(amt)} | {days}天 | {real_val:+.1f}% | {ann:+.0f}% |"
        )
    return "\n".join(lines) if len(lines) > 2 else ""


def build_gold_details(products: list) -> str:
    """列出黄金持仓每只产品的关键数据，供 Specialist 逐只分析加减仓。

    黄金是对冲仓位，独立于增长引擎和防御底仓，必须逐只覆盖。
    包括：黄金ETF联接、银行黄金活期/定期、实物黄金等。
    也包括类型为"基金"但名称含黄金关键词的产品（如华安黄金ETF联接A）。
    """
    gold_types = set(os.getenv("GOLD_TYPES", "黄金").split(","))
    gold_keywords = set(os.getenv("GOLD_KEYWORDS", "黄金,gold").split(","))
    amt_col = "占组合" if REDACT_AMOUNTS else "金额"
    lines = [f"| 名称 | 平台 | {amt_col} | 天数 | 实亏 | 年化 |", "|------|------|:---:|:---:|:---:|:---:|"]
    total = 0.0
    for r in products:
        typ = r.get("类型", "")
        name = r.get("\ufeff名称", r.get("名称", ""))
        # 类型为黄金，或类型为基金但名称含黄金关键词
        is_gold_type = typ in gold_types
        is_gold_name = any(kw in name for kw in gold_keywords)
        if not (is_gold_type or is_gold_name):
            continue
        plat = r.get("所属平台", "")
        try:
            amt = float(r.get("当前金额", "0") or "0")
            days = int(r.get("投资天数", "0") or "0")
            real_val = float(r.get("实际收益率(%)", "0") or "0")
            ann = float(r.get("年化收益率(%)", "0") or "0")
            total += amt
        except (ValueError, TypeError):
            continue
        lines.append(
            f"| {name[:22]} | {plat} | {amount(amt)} | {days}天 | {real_val:+.1f}% | {ann:+.0f}% |"
        )
    if len(lines) <= 2:
        return ""
    lines.append(f"| **合计** | | **{pct_of_total(total) if REDACT_AMOUNTS else f'¥{total/10000:.2f}万'}** | | | |")
    return "\n".join(lines)


def build_risk(data: dict) -> str:
    rd = data.get("risk_distribution", {})
    sorted_items = sorted(
        rd.items(),
        key=lambda x: float(x[1].get("total_value", 0)),
        reverse=True,
    )
    lines = []
    for level, info in sorted_items:
        amt = float(info.get("total_value", 0))
        lines.append(f"  {level}: {info.get('percentage', '?')}{paren_amount(amt)}")
    return "\n".join(lines)


# ── 检测阈值（全部从环境变量读取，无默认值） ──


def _env_int(key: str) -> int:
    val = os.getenv(key)
    if val is None:
        sys.exit(f"请先配置 .env 中的 {key}（整数）")
    return int(val)


def _env_float(key: str) -> float:
    val = os.getenv(key)
    if val is None:
        sys.exit(f"请先配置 .env 中的 {key}（数字）")
    return float(val)


def _env_list(key: str) -> list:
    val = os.getenv(key)
    if val is None:
        sys.exit(f"请先配置 .env 中的 {key}（逗号分隔）")
    return [x.strip() for x in val.split(",")]


def _env_str(key: str, default: str = "") -> str:
    return os.getenv(key, default)


# 房产列名（从 .env 读取，代码中不暴露具体名称）
PROP_CORE_VALUE = _env_str("PROP_CORE_VALUE")
PROP_CORE_ESTIMATE = _env_str("PROP_CORE_ESTIMATE")
PROP_CORE_DIFF = _env_str("PROP_CORE_DIFF")
PROP_CORE_UNITS = _env_str("PROP_CORE_UNITS")
PROP_CORE_PRICE = _env_str("PROP_CORE_PRICE")
PROP_CORE_LISTING = _env_str("PROP_CORE_LISTING")
PROP_DISTRICTS = _env_list("PROP_DISTRICTS") if os.getenv("PROP_DISTRICTS") else []
PROP_OLD = _env_list("PROP_OLD_VALUE") if os.getenv("PROP_OLD_VALUE") else []

# 市场数据列名
GOLD_GLD_COL = _env_str("GOLD_GLD_COL", "")
GOLD_DOMESTIC_COL = _env_str("GOLD_DOMESTIC_COL", "")
GOLD_EXCHANGE_COL = _env_str("GOLD_EXCHANGE_COL", "")


LONG_LOSS_DAYS = _env_int("PSE_LONG_LOSS_DAYS")
LOW_EFF_DAYS = _env_int("PSE_LOW_EFF_DAYS")
LOW_EFF_MAX_RETURN = _env_float("PSE_LOW_EFF_MAX_RETURN")
LOW_EFF_MIN_AMOUNT = _env_int("PSE_LOW_EFF_MIN_AMOUNT")
HIGH_VOL_MIN_RETURN = _env_float("PSE_HIGH_VOL_MIN_RETURN")
HIGH_VOL_MAX_DAYS = _env_int("PSE_HIGH_VOL_MAX_DAYS")
HIGH_VOL_MIN_AMOUNT = _env_int("PSE_HIGH_VOL_MIN_AMOUNT")
LARGE_POS_TYPES = _env_list("PSE_LARGE_POS_TYPES")
LARGE_POS_MIN_AMOUNT = _env_int("PSE_LARGE_POS_MIN_AMOUNT")
LARGE_POS_MAX_RETURN = _env_float("PSE_LARGE_POS_MAX_RETURN")
CUR_LOSS_THRESHOLD = _env_float("PSE_CUR_LOSS_THRESHOLD")
CUR_LOSS_MIN_AMOUNT = _env_int("PSE_CUR_LOSS_MIN_AMOUNT")

# 固收类产品类型，报告中只聚合不逐只列出
FIXED_INCOME_TYPES = set(os.getenv("FIXED_INCOME_TYPES", "理财,债券,高端理财,货币,券商理财,短债").split(","))


def detect_issues(products: list) -> str:
    loss = []
    low_eff = []
    volatile = []
    big_fixed = []
    cur_loss = []

    for r in products:
        name = r.get("\ufeff名称", r.get("名称", ""))
        typ = r.get("类型", "")
        plat = r.get("所属平台", "")
        try:
            days = int(r.get("投资天数", "0") or "0")
            ann = float(r.get("年化收益率(%)", "0") or "0")
            real_val = float(r.get("实际收益率(%)", "0") or "0")
            amt = float(r.get("当前金额", "0") or "0")
        except (ValueError, TypeError):
            continue

        if days > LONG_LOSS_DAYS and real_val < 0:
            line = f"- {amount(amt)} | {name[:20]} | {days}天 | {real_val:+.2f}%"
            loss.append((amt, line))
        if (
            days > LOW_EFF_DAYS
            and 0 <= ann < LOW_EFF_MAX_RETURN
            and amt > LOW_EFF_MIN_AMOUNT
        ):
            line = f"- {amount(amt)} | {name[:20]} | {plat} | {days}天 | 年化{ann:.1f}%"
            low_eff.append((amt, typ, line))
        if (
            ann > HIGH_VOL_MIN_RETURN
            and days < HIGH_VOL_MAX_DAYS
            and amt > HIGH_VOL_MIN_AMOUNT
        ):
            line = (
                f"- {amount(amt)} | {name[:20]} | 年化{ann:.0f}%（仅{days}天）"
            )
            volatile.append((amt, line))
        if (
            amt > LARGE_POS_MIN_AMOUNT
            and typ in LARGE_POS_TYPES
            and ann < LARGE_POS_MAX_RETURN
        ):
            line = f"- {amount(amt)} | {name[:20]} | {typ} | 年化{ann:.1f}%"
            big_fixed.append((amt, typ, line))
        if real_val < CUR_LOSS_THRESHOLD and amt > CUR_LOSS_MIN_AMOUNT:
            line = f"- {amount(amt)} | {name[:22]} | {plat} | {typ} | {days}天 | 实亏{real_val:+.1f}%（年化{ann:+.0f}%）"
            cur_loss.append((real_val, line))

    # 平台集中度
    pt: dict = {}
    for r in products:
        try:
            plat = r.get("所属平台", "")
            pt[plat] = pt.get(plat, 0) + float(r.get("当前金额", "0") or "0")
        except (ValueError, TypeError):
            pass
    total_amt = sum(pt.values()) or 1
    plat_risk = [
        f"- {p}：{pct_of_total(a, total_amt) if REDACT_AMOUNTS else f"¥{a / 10000:.0f}万"}（{a / total_amt * 100:.0f}%）"
        for p, a in sorted(pt.items(), key=lambda x: -x[1])[:3]
    ]

    # 同类重复 — 动态发现产品名中的高频词
    # 过滤固收类产品名模式：理财/债券的碎片化是常态，不视为重复
    words: Counter[str] = Counter()
    name_map: dict = {}
    for r in products:
        name = r.get("\ufeff名称", r.get("名称", ""))
        typ = r.get("类型", "")
        if typ in FIXED_INCOME_TYPES:  # 理财/债券等不参与重复检测
            continue
        try:
            amt = float(r.get("当前金额", "0") or "0")
        except (ValueError, TypeError):
            amt = 0
        for m in re.finditer(r"[\u4e00-\u9fff]{3,5}", name):
            w = m.group()
            words[w] += 1
            name_map.setdefault(w, []).append((name[:18], amt))

    skip = {
        "基金",
        "债券",
        "理财",
        "指数",
        "ETF",
        "联接",
        "增强",
        "混合",
        "持有",
        "发起式",
        "证券",
        "投资",
    }
    dupes = []
    top_words = [x for x in words.most_common(30) if x[1] >= 2][:10]
    for w, _count in top_words:
        if w in skip or any(s in w for s in skip):
            continue
        lst = sorted(name_map[w], key=lambda x: -x[1])
        total_kw = sum(a for _, a in lst)
        dupes.append(
            f"- {w}（{len(lst)}只，{amount(total_kw)}）："
            + ", ".join(f"{n} {amount(a)}" for n, a in lst)
        )

    sections = []
    if loss:
        loss.sort(key=lambda x: -x[0])
        body = "\n".join(line for _, line in loss)
        sections.append(f"### 需关注 — 长期持有且累计亏损（{len(loss)}只）\n{body}")
    if cur_loss:
        cur_loss.sort()  # 从最亏到最不亏
        body = "\n".join(line for _, line in cur_loss)
        sections.append(
            f"### 累计亏损（持有以来实亏 < {CUR_LOSS_THRESHOLD}%，非本周跌幅）\n{body}"
        )
    if low_eff or big_fixed:
        items = low_eff + big_fixed
        # 分离固收类（理财/债券）和其他产品
        fixed_income = []
        others = []
        for amt, typ, line in items:
            if typ in FIXED_INCOME_TYPES:
                fixed_income.append((amt, typ, line))
            else:
                others.append((amt, typ, line))
        # 固收类聚合为一行摘要
        sections_parts = []
        if fixed_income:
            total_amt = sum(amt for amt, _, _ in fixed_income)
            annual_values = []
            for _, _, l in fixed_income:
                m = re.search(r"年化([\d.]+)%", l)
                if m:
                    annual_values.append(float(m.group(1)))
            min_ret = min(annual_values) if annual_values else 0.0
            max_ret = max(annual_values) if annual_values else 0.0
            sections_parts.append(
                f"- 💰 低效固收：{amount(total_amt)}（{len(fixed_income)}只，年化{min_ret:.1f}%-{max_ret:.1f}%），明细见原始数据"
            )
        # 其他产品逐只列出
        seen: dict = {}
        for amt, typ, line in others:
            key = line.split("|")[1].strip()
            if key not in seen or amt > seen[key][0]:
                seen[key] = (amt, line)
        deduped = sorted(seen.values(), key=lambda x: -x[0])
        sections_parts.extend(line for _, line in deduped)
        body = "\n".join(sections_parts)
        sections.append(f"### 资金效率低（{len(items)}项）\n{body}")
    if volatile:
        volatile.sort(key=lambda x: -x[0])
        body = "\n".join(line for _, line in volatile)
        sections.append(f"### 高波动（{len(volatile)}只）\n{body}")
    if plat_risk or dupes:
        body = "\n".join(plat_risk + dupes)
        sections.append("### 结构问题\n" + body)
    return "\n\n".join(sections) if sections else "✅ 未发现明显问题。"


def build_efficiency(data: dict) -> str:
    eff = data.get("investment_efficiency", {})
    return (
        f"- 资金增值效率: {eff.get('capital_efficiency', '?')}\n"
        f"- 年化增长率: {eff.get('annual_growth_rate', '?')}"
    )


def build_time_groups(data: dict) -> str:
    groups = data.get("time_group_analysis", {}).get("groups", [])
    lines = [
        "| 分组 | 数量 | 金额 | 平均收益 | 持有时长 |",
        "|------|------|------|------|------|",
    ]
    for g in groups:
        amt = float(g.get("total_amount", 0))
        days = g.get("avg_holding_days", 0)
        days_str = f"{int(float(days))}天" if days else "-"
        lines.append(
            f"| {g.get('name', '?')} | {g.get('count', 0)}只 | "
            f"{amount(amt)} | {g.get('avg_return_rate', '?')} | {days_str} |"
        )
    return "\n".join(lines)


def get_market() -> tuple[str, str, dict, dict]:
    """返回 (行情日期, markdown文本, 上一行数据, 当前行数据)。行情日期取 money-csv 最新数据的日期。"""
    dirs = sorted(CSV_DIR.glob("money_csv_*"), reverse=True)
    if not dirs:
        return "", "（无数据）", {}, {}
    with open(dirs[0] / "资产汇总-表格 1.csv") as f:
        rows = list(csv.DictReader(f))
    pv, cv = rows[-2], rows[-1]
    data_date = cv["日期"].replace(".", "")  # "2026.06.19" → "20260619"

    lines = [f"## 市场行情快照（截止 {cv['日期']}，非实时数据）", ""]

    # 从 MARKET_INDICES 配置动态读取，不再硬编码分组
    indices = MARKET_INDICES
    lines.append("| 指标 | 值 | 周变化 |")
    lines.append("|------|:---:|:-----:|")
    for name in indices:
        try:
            p, c = float(pv[name]), float(cv[name])
            chg = (c - p) / abs(p) * 100 if p else 0
            lines.append(
                f"| {name} | {cv[name]} | {'+' if chg > 0 else ''}{chg:.2f}% |"
            )
        except (ValueError, KeyError):
            pass

    # 额外指标（非行情指数但有用）
    extra_cols = []
    extra_names = _env_list("MARKET_EXTRA") if os.getenv("MARKET_EXTRA") else []
    for name in extra_names:
        extra_cols.append((name, name))
    lines.append("")
    lines.append("| 指标 | 值 | 周变化 |")
    lines.append("|------|:---:|:-----:|")
    for name, col in extra_cols:
        try:
            p_raw, c_raw = str(pv[col]), str(cv[col])
            p, c = float(p_raw.replace("%", "")), float(c_raw.replace("%", ""))
            chg = (c - p) / abs(p) * 100 if p else 0
            lines.append(f"| {name} | {cv[col]} | {'+' if chg > 0 else ''}{chg:.2f}% |")
        except (ValueError, KeyError):
            pass

    return data_date, "\n".join(lines), pv, cv


def build_market_context(prev: dict, cv: dict) -> str:
    """基于周涨跌幅自动生成市场事件摘要，帮助 LLM 理解数字背后的市场环境。"""
    alerts = []
    crash_indices = []  # 单周跌幅 > 3% 的指数
    surge_indices = []  # 单周涨幅 > 3% 的指数

    for name in MARKET_INDICES:
        try:
            p, c = float(prev[name]), float(cv[name])
            chg = (c - p) / abs(p) * 100 if p else 0
            if chg <= -5:
                crash_indices.append((name, chg))
            elif chg <= -3:
                crash_indices.append((name, chg))
            if chg >= 5:
                surge_indices.append((name, chg))
            elif chg >= 3:
                surge_indices.append((name, chg))
        except (ValueError, KeyError):
            pass

    # VIX / 恐慌指标
    extra_names = _env_list("MARKET_EXTRA") if os.getenv("MARKET_EXTRA") else []
    vix_val = None
    vix_chg = None
    for name in extra_names:
        try:
            c_raw = str(cv.get(name, "0"))
            p_raw = str(prev.get(name, "0"))
            c = float(c_raw.replace("%", ""))
            p = float(p_raw.replace("%", ""))
            chg = (c - p) / abs(p) * 100 if p else 0
            if "恐慌" in name or "VIX" in name or "VXX" in name:
                vix_val = c
                vix_chg = chg
        except (ValueError, KeyError):
            pass

    # 判断市场环境
    if crash_indices:
        names_str = "、".join(f"{n}({chg:+.1f}%)" for n, chg in crash_indices)
        alerts.append(f"⚠️ **本周市场大幅下跌**：{names_str}")
        if len(crash_indices) >= 3:
            alerts.append("🔴 多指数同步暴跌，市场处于**恐慌**状态，建议适用恐慌档（VIX>25或周跌幅>5%的指数≥3个）")
        elif vix_val and vix_val >= 20:
            alerts.append(f"🟡 市场波动加剧（VIX={vix_val:.1f}），接近恐慌阈值，建议审慎加仓，分批入场")

    if surge_indices:
        names_str = "、".join(f"{n}({chg:+.1f}%)" for n, chg in surge_indices)
        alerts.append(f"📈 **本周市场大幅上涨**：{names_str}")

    if vix_val:
        if vix_val >= 25:
            alerts.append(f"🔴 VIX={vix_val:.1f} 已进入恐慌区间（>25），适用恐慌档，暂缓增长引擎加仓")
        elif vix_val >= 20:
            alerts.append(f"🟡 VIX={vix_val:.1f} 接近恐慌阈值（20-25），若配合大幅下跌应视同恐慌环境处理")
        elif vix_val < 15:
            alerts.append(f"🟢 VIX={vix_val:.1f} 处于贪婪区间（<15），市场情绪乐观但需警惕追高")

    if not alerts:
        return ""

    return "## ⚡ 本周市场事件（自动检测）\n\n" + "\n".join(f"- {a}" for a in alerts)


def build_gold_trend() -> str:
    """读取最近 8 周黄金价格趋势，返回简短 markdown。"""
    dirs = sorted(CSV_DIR.glob("money_csv_*"), reverse=True)
    if not dirs:
        return ""
    rows = []
    for d in dirs[:8]:
        f = d / "资产汇总-表格 1.csv"
        if not f.exists():
            continue
        with open(f) as fp:
            data = list(csv.DictReader(fp))
        # 从尾部取最后一条有效行：某些周导出会在表尾多一个全空行，
        # data[-1] 会拿到空行而漏掉当周真实数据。
        for r in reversed(data):
            if (r.get("日期") or "").strip():
                rows.append(r)
                break
    if len(rows) < 2:
        return ""

    gl = []
    for r in rows:
        try:
            # 快照末行可能是残缺行（日期/GLD 均为空），
            # 必须先做行级校验：空日期或 GLD<=0 的行直接跳过，
            # 否则 ("", 0) 元组会被 gl.sort() 排到最前，令下方 8 周涨跌幅除零。
            d = (r.get("日期") or "").strip()
            gld = float(r.get(GOLD_GLD_COL, "0") or "0")
            gold = float(r.get(GOLD_DOMESTIC_COL, "0") or "0")
            ex_g = float(r.get(GOLD_EXCHANGE_COL, "0") or "0")
        except (ValueError, KeyError):
            continue
        if not d or gld <= 0:
            continue
        gl.append((d, gld, gold, ex_g))
    gl.sort()

    if len(gl) < 2:
        return ""

    lines = ["## 黄金价格趋势（近 8 周）", ""]
    lines.append("| 日期 | GLD (美元) | 国内金价 | 兑换值 | 周变化 |")
    lines.append("|------|:---------:|:-------:|:-----:|:------:|")
    for i, (d, gld, gold, ex) in enumerate(gl):
        chg = ""
        if i > 0:
            prev = gl[i - 1][1]
            pct = (gld - prev) / prev * 100 if prev else 0
            chg = f"{'+' if pct > 0 else ''}{pct:.1f}%"
        lines.append(f"| {d} | {gld:.2f} | {gold:.0f} | {ex:.2f} | {chg} |")

    # 总结
    curr = gl[-1]
    peak_8w = max(g[1] for g in gl)
    trough_8w = min(g[1] for g in gl)
    chg_8w = (curr[1] - gl[0][1]) / gl[0][1] * 100 if gl[0][1] else 0
    chg_4w = (
        (curr[1] - gl[-5][1]) / gl[-5][1] * 100
        if len(gl) >= 5 and gl[-5][1]
        else 0
    )

    lines.append("")
    lines.append(f"- 近 4 周变化: **{chg_4w:+.1f}%**")
    lines.append(f"- 近 8 周变化: **{chg_8w:+.1f}%**")
    lines.append(f"- 8 周高/低: {peak_8w:.2f} / {trough_8w:.2f}")
    lines.append(
        f"- 当前距 8 周低点: **{(curr[1] - trough_8w) / trough_8w * 100:+.1f}%**"
    )
    return "\n".join(lines)


def build_property_trend() -> str:
    """读取最近 8 周房产数据，返回简短 markdown。列名从 .env 读取，代码不暴露具体名称。"""
    if not PROP_CORE_VALUE:
        return ""  # 未配置房产列名，跳过
    dirs = sorted(CSV_DIR.glob("money_csv_*"), reverse=True)
    if not dirs:
        return ""
    all_rows = []
    for d in dirs[:8]:
        f = d / "资产汇总-表格 1.csv"
        if not f.exists():
            continue
        with open(f) as fp:
            data = list(csv.DictReader(fp))
        # 从尾部取最后一条有效行（同 build_gold_trend）：表尾全空行会让
        # data[-1] 变成 ("", 0, …)，经 sort() 排到最前导致 8 周涨跌幅除零，
        # 且会漏掉当周真实数据。
        for r in reversed(data):
            if (r.get("日期") or "").strip():
                all_rows.append(r)
                break
    if len(all_rows) < 2:
        return ""

    # 核心住宅数据
    core = []
    for r in all_rows:
        try:
            val = float(r.get(PROP_CORE_VALUE, "0") or "0")
            est = (
                float(r.get(PROP_CORE_ESTIMATE, "0") or "0")
                if PROP_CORE_ESTIMATE
                else 0
            )
            diff = float(r.get(PROP_CORE_DIFF, "0") or "0") if PROP_CORE_DIFF else 0
            units = (
                int(float(r.get(PROP_CORE_UNITS, "0") or "0")) if PROP_CORE_UNITS else 0
            )
            price = float(r.get(PROP_CORE_PRICE, "0") or "0") if PROP_CORE_PRICE else 0
            listing = (
                float(r.get(PROP_CORE_LISTING, "0") or "0") if PROP_CORE_LISTING else 0
            )
            core.append((r["日期"], val, est, diff, units, price, listing))
        except (ValueError, KeyError):
            continue
    core.sort()

    # 周边区域
    districts_data = []
    for r in all_rows:
        try:
            row = [r["日期"]]
            for c in PROP_DISTRICTS:
                row.append(float(r.get(c, "0") or "0"))
            districts_data.append(tuple(row))
        except (ValueError, KeyError):
            continue
    districts_data.sort()

    # 旧资产
    old_data = []
    for r in all_rows:
        try:
            row = [r["日期"]]
            for c in PROP_OLD:
                row.append(float(r.get(c, "0") or "0"))
            old_data.append(tuple(row))
        except (ValueError, KeyError):
            continue
    old_data.sort()

    if len(core) < 2:
        return ""

    cur = core[-1]
    first = core[0]
    prev = core[-2]
    cur_d = districts_data[-1] if districts_data else None
    first_d = districts_data[0] if districts_data else None
    cur_o = old_data[-1] if old_data else None
    first_o = old_data[0] if old_data else None

    lines = ["## 房产快照", ""]

    # 核心住宅
    lines.append("### 核心住宅")
    parts = []
    if cur[1]:
        parts.append("当前价值: **已隐藏**" if REDACT_AMOUNTS else f"当前价值: **¥{cur[1]:.1f}万**")
    if cur[2]:
        parts.append("估价: 已隐藏" if REDACT_AMOUNTS else f"估价: ¥{cur[2]:.1f}万")
    if PROP_CORE_DIFF:
        parts.append("差价: 已隐藏" if REDACT_AMOUNTS else f"差价: ¥{cur[3]:.1f}万")
    lines.append("- " + " | ".join(parts))
    extra = []
    if PROP_CORE_LISTING and cur[6]:
        extra.append("挂牌: 已隐藏" if REDACT_AMOUNTS else f"挂牌: ¥{cur[6]:.0f}/m²")
    if PROP_CORE_PRICE and cur[5]:
        extra.append("成交: 已隐藏" if REDACT_AMOUNTS else f"成交: ¥{cur[5]:.0f}/m²")
    if PROP_CORE_UNITS and cur[4]:
        extra.append(f"在售: {cur[4]} 套（周 {cur[4] - prev[4]:+d}）")
    if extra:
        lines.append("- " + " | ".join(extra))
    val_8w = (cur[1] - first[1]) / first[1] * 100 if first[1] else 0
    lines.append(f"- 8 周价值变化: **{val_8w:+.1f}%**")

    # 周边区域
    if cur_d and first_d and PROP_DISTRICTS:
        lines.append("")
        lines.append("### 周边区域")
        lines.append("| 区域 | 最新 | 8周前 | 变化 |")
        lines.append("|------|:---:|:---:|:---:|")
        for i, label in enumerate(PROP_DISTRICTS):
            c_val = cur_d[i + 1]
            f_val = first_d[i + 1]
            chg = (c_val - f_val) / f_val * 100 if f_val else 0
            lines.append(f"| {label} | {c_val:.2f} | {f_val:.2f} | {chg:+.1f}% |")

    # 旧资产
    if cur_o and first_o and PROP_OLD:
        lines.append("")
        lines.append("### 旧资产")
        lines.append("| 名称 | 最新 | 8周前 | 变化 |")
        lines.append("|------|:---:|:---:|:---:|")
        for i, label in enumerate(PROP_OLD):
            c_val = cur_o[i + 1]
            f_val = first_o[i + 1]
            chg = (c_val - f_val) / f_val * 100 if f_val else 0
            lines.append(f"| {label} | {c_val:.2f} | {f_val:.2f} | {chg:+.1f}% |")

    # 综合判断
    if PROP_CORE_DIFF and cur[3] < -15:
        signal = "⚠️ 估价显著低于价值，关注市场下行"
    elif PROP_CORE_DIFF and cur[3] > 10:
        signal = "✅ 估价高于价值，资产溢价"
    else:
        signal = "➡️ 估价与价值接近，市场平稳"
    lines.append(f"\n{signal}")

    return "\n".join(lines)


def build_exchange_rates() -> str:
    """提取最新汇率数据，返回简短 markdown。"""
    dirs = sorted(CSV_DIR.glob("money_csv_*"), reverse=True)
    if not dirs:
        return ""
    with open(dirs[0] / "资产汇总-表格 1.csv") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return ""
    r = rows[-1]
    try:
        usd = float(r.get("美元汇率", "0") or "1")
        hkd = float(r.get("港元汇率", "0") or "1")
    except (ValueError, KeyError):
        return ""
    lines = ["## 汇率快照", ""]
    lines.append(f"- 美元/人民币: {usd:.4f}")
    lines.append(f"- 港元/人民币: {hkd:.4f}")
    return "\n".join(lines)


def build_dca_review(products: list) -> str:
    """识别定投产品并列出当前收益状态。"""
    dca_products = []
    for r in products:
        name = r.get("\ufeff名称", r.get("名称", ""))
        typ = r.get("类型", "")
        if "定投" not in typ:
            continue
        try:
            amt = float(r.get("当前金额", "0") or "0")
            real_val = float(r.get("实际收益率(%)", "0") or "0")
            days = int(r.get("投资天数", "0") or "0")
            ann = float(r.get("年化收益率(%)", "0") or "0")
            dca_products.append((name, amt, real_val, days, ann))
        except (ValueError, TypeError):
            continue
    if not dca_products:
        return ""

    dca_products.sort(key=lambda x: -x[1])
    lines = ["## 定投审查", ""]
    for name, amt, real_val, days, ann in dca_products:
        status = "✅" if real_val > 0 else "⚠️" if real_val > -5 else "🔴"
        lines.append(
            f"- {status} {name[:25]} | {amount(amt)} | {days}天 | 实{real_val:+.1f}% | 年化{ann:+.0f}%"
        )
    return "\n".join(lines)


def build_c_class_alert(products: list) -> str:
    """检测 C 类份额长持，计算费率差异。"""
    alerts = []
    for r in products:
        name = r.get("\ufeff名称", r.get("名称", ""))
        typ = r.get("类型", "")
        if "C" not in name and "Y" not in name:
            continue
        if typ in FIXED_INCOME_TYPES:  # 理财/债券 C 类不逐只列出
            continue
        try:
            days = int(r.get("投资天数", "0") or "0")
            amt = float(r.get("当前金额", "0") or "0")
        except (ValueError, TypeError):
            continue
        if days > 180 and amt > 1000:
            extra = amt * 0.004
            alerts.append((name, days, amt, extra))
    if not alerts:
        return ""
    alerts.sort(key=lambda x: -x[2])
    lines = ["## C类份额费率提醒", ""]
    for name, days, amt, extra in alerts:
        lines.append(f"- {name[:25]} | {days}天 | {amount(amt)} | 预估年多付 {amount(extra)}")
    return "\n".join(lines)


# ── 策略原则（注入 prompt，约束模型的分析重心）──


def build_strategy_principles() -> str:
    """策略重心纪律：把模型的注意力从「补权益缺口」纠正到「修低效固收 + 等信号」。

    2026-11-21 周报的核心偏差：把增长引擎占比缺口（约 7 个百分点）当作首要矛盾，
    而组合真实的年化拖累来自占比三分之一、年化仅 0.6%–1.8% 的低效固收；同时把长期
    结构锚当成「本周行动指令」，在恐慌档暴跌第 1 周给出补权益的暗示。本段把复盘结论
    固化为可复用的分析纪律，纯文本、不写死快照数字（数字由模型从快照自行读取）。
    """
    return """## 策略原则（分析时必须遵守，优先级高于通用模板）

1. **收益拖累的首要来源通常是低效固收，不是权益浮亏**。诊断「年化为何低」时，先量化
   低效固收（占比 × 年化）对整体年化的拖累，再谈权益。深亏权益往往占比很小、对总资产
   的绝对拖累有限（收益率吓人 ≠ 损失大）；不要用「距目标缺口」制造补仓紧迫感。
2. **角色分层的目标区间是「长期结构锚」，不是本周行动指令**。增长引擎 20%–30%、
   防御底仓 50%–55% 这类区间描述的是理想长期结构。写作时必须显式区分两层含义：
   「长期应向锚靠拢」与「本周是否动作」——后者取决于市场档位与放行信号，恐慌档暴跌
   初期即使缺口很大也不补权益。禁止把「距下限差 N 个百分点」直接读成「该补 N 个点」。
3. **承受力优先于模型目标锚，且须明示**。当组合整体仍浮盈、补仓会放大净值波动，而
   持有人已表现出对权益波动的低承受力时，应明确写出「目标锚仅为参考，实际以持有人
   风险承受力为准」，不得为凑目标区间而建议加仓。下调增长引擎目标、维持偏防御是允许的
   结论，只要说清代价（长期收益弹性下降）与前提。
4. **暴跌第 1 周不加仓权益，动作以条件单/暂泊为主**。恐慌档下允许的动作限于：对冲仓位
   按条件单小幅增配、到期或 T+0 低效固收暂泊货基/短债。任何权益新增需等放行信号
   （如 VXX 回落、宽基单周跌幅收窄）成立；条件单未触发则顺延，不追价。
5. **结论必须标注数据覆盖边界，禁止超出可验证范围的表述**：
   - 止损扫描——无逐只收益数据的资产（如特别国债、未逐只披露的债券/公募固收）不得纳入
     「已扫描且未触发止损」的断言，只能写「已列示标的中无一触发」，并点名未覆盖项；
   - 房产——周度明细与快照汇总注记方向冲突时（如明细显示下行、注记写「平稳」），以
     周度明细为准，并显式说明两处口径不一致，不得只引用汇总注记；
   - 口径隔离——整体收益率、当前持仓浮盈、加权年化、时间加权年化四个数字含义不同，
     中高风险占比 ≠ 增长引擎占比，EFFR ≠ 政策目标利率，均不可混用或相加。

"""


# ── 主入口 ──


def _lume_digest(lume_dir: Path = None) -> tuple[dict, str]:
    """读 lume 的 www/fund_weekly.json（由 `make fund-weekly` / fund_weekly.py 生成）。

    返回 (digest, error)。digest 只含百分比与无量纲倍数，不含金额（金额只在 lume 本机
    参与「日 1σ ÷ 单日容忍度」的比值），因此不需要走 PSE_REDACT_AMOUNTS。
    """
    root = Path(lume_dir) if lume_dir is not None else LUME
    path = root / "www" / "fund_weekly.json"
    if not path.is_file():
        return {}, f"未找到 lume 基金风控摘要（{path}）"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return {}, f"lume 基金风控摘要无法解析（{path}）：{e}"
    if not isinstance(data, dict) or not data.get("gauges") or not data.get("actions"):
        return {}, f"lume 基金风控摘要结构不完整（{path}）"
    return data, ""


_STATUS_ZH = {"triggered": "触发", "conditional_only": "条件触发", "ok": "未触发", "no_data": "缺数据"}


def _fmt_num(x, suffix="") -> str:
    if x is None:
        return "—"
    if isinstance(x, float) and x.is_integer():
        x = int(x)
    return f"{x}{suffix}"


def build_fund_risk_section(data_date: str = "", lume_dir: Path = None) -> str:
    """基金层风控与规则动作（lume）。缺失/过期不静默：写进 prompt 让周报带数据缺口声明。"""
    header = "## 基金层风控与规则动作（lume，仅百分比，不含金额）"
    data, err = _lume_digest(lume_dir)
    if err:
        return (
            f"{header}\n\n"
            f"⚠️ **{err}**。本次周报**没有**基金层规则动作输入：调仓建议只能沿用上期口径，"
            "并须在报告中明确注明「基金层风控数据缺失（未运行 lume fund-weekly）」。\n"
        )

    meta = data.get("meta") or {}
    g = data.get("gauges") or {}
    as_of = str(meta.get("as_of") or "")
    as_of_c = as_of.replace("-", "")
    dd = str(data_date or "").replace("-", "")
    warn = ""
    lag_txt = ""
    if as_of_c and dd and dd > as_of_c:
        try:
            lag = (datetime.strptime(dd, "%Y%m%d") - datetime.strptime(as_of_c, "%Y%m%d")).days
        except ValueError:
            lag = None
        if lag is not None:
            lag_txt = f"（落后台账日期 {lag} 天）"
            if lag > 5:
                warn = (
                    f"> 🚨 **lume 风控数据过期**：as_of {as_of} 落后台账日期 {dd} 共 {lag} 天"
                    "（NAV 未刷新或 `make fund-weekly` 未成功）。以下数字**不得当作本周最新**，"
                    "只能表述为「上次基金层风控（as_of " + as_of + "）」。\n\n"
                )

    sig = g.get("sigma_all") or {}
    b5 = g.get("band5") or {}
    rt = g.get("rates") or {}
    ret = g.get("return") or {}
    q = g.get("quality") or {}
    rc_cat = g.get("rc_by_cat") or {}
    rc_txt = "、".join(
        f"{k} 权重 {v.get('weight')}% / 风险 {v.get('rc')}%" for k, v in rc_cat.items()
    ) or "—"
    top_rc = g.get("top_rc") or []
    top_txt = "；".join(
        f"{x.get('name')}（风险贡献 {x.get('rc')}%、权重 {x.get('weight')}%、σ {x.get('sigma_ann')}%）"
        for x in top_rc[:3]
    ) or "—"
    lines = [
        header,
        "",
        warn + f"数据基准：lume 基金风控卡（`make fund-weekly`），数据截止 **{as_of}{lag_txt}**（NAV 至 {meta.get('nav_latest')}，"
        f"窗口 {(meta.get('window') or {}).get('start')}~{(meta.get('window') or {}).get('end')}，基金块占全资产 {meta.get('fund_weight')}%）。"
        "σ/回撤为历史实测，收益类假设为显式假设；**本节不含金额**。",
        "",
        "### 风险仪表",
        f"- 全资产年化 σ：**{_fmt_num(sig.get('lo'), '%')} / {_fmt_num(sig.get('mid'), '%')} / {_fmt_num(sig.get('hi'), '%')}**（低/中/高假设）；"
        f"5 日 80% 区间 ±{_fmt_num(b5.get('mid'), '%')}",
        f"- 日 1σ ≈ **{_fmt_num(g.get('daily_1sigma_pct'), '%')}** → 约为「单日 {meta.get('daily_limit_cny')} 元容忍度」的 **{_fmt_num(g.get('daily_1sigma_vs_limit'))} 倍**",
        f"- 基金块（{_fmt_num(g.get('n_funds'))} 只）：σ {_fmt_num(g.get('sigma_fund'), '%')}、短窗口夏普 {_fmt_num(g.get('sharpe_short'))}、"
        f"长窗口（2022 起）年化 {_fmt_num(g.get('ret_ann_long'), '%')} / σ {_fmt_num(g.get('sigma_long'), '%')} / 回撤 {_fmt_num(g.get('mdd_long'), '%')}、"
        f"有效独立暴露 n_eff {_fmt_num(g.get('n_eff'))}；占全资产风险 {_fmt_num(g.get('risk_share_fund'), '%')}",
        f"- 风险贡献：{rc_txt}；前三大风险源：{top_txt}",
        f"- 利率冲击：+100bp 全资产 **{_fmt_num(rt.get('impact_up100'), '%')}**（其中超长期特别国债占 {_fmt_num(rt.get('share_gov'), '%')}、"
        f"7-10 年政金债占 {_fmt_num(rt.get('share_bond710'), '%')}），+200bp {_fmt_num(rt.get('impact_up200'), '%')}，"
        f"约是权益跌 20% 的 {_fmt_num(rt.get('rate_vs_equity'))} 倍；特别国债权重 {_fmt_num(rt.get('govlong_weight'), '%')}（久期约 {_fmt_num(rt.get('govlong_dur_mid'))} 年）、"
        f"政金债权重 {_fmt_num(rt.get('bond710_weight'), '%')}；若特别国债按持有到期记，σ 中值 → {_fmt_num(g.get('sigma_all_hold_gov'), '%')}",
        f"- 收益来源：久期红利已用掉（全资产 +{_fmt_num(ret.get('duration_gain_all_impact'))}pp/年，距历史最低只剩 {_fmt_num(ret.get('left_room_bp'))}bp）；"
        f"路径/杠杆效率（Δ收益 / Δσ）："
        + "；".join(
            f"{lv.get('name')} {lv.get('w_now')}%→{lv.get('w_to')}%：+{lv.get('d_ret')}pp / +{lv.get('d_sigma')}pp = {lv.get('efficiency')}:1"
            for lv in (g.get("levers") or [])
        ),
        f"- 三条路径全做回补 +{_fmt_num(ret.get('filled'))}pp，净 {_fmt_num(ret.get('residual'))}pp/年（相对过去），σ 中值 {_fmt_num(ret.get('sigma_all_after'), '%')}",
        "",
        "### 规则动作（调仓建议必须先原样列出本节，不得自行放宽或放大阈值）",
        "| 规则 | 状态 | 动作 | 依据 |",
        "|---|---|---|---|",
    ]
    for a in data.get("actions") or []:
        st = _STATUS_ZH.get(a.get("status"), a.get("status") or "")
        lines.append(
            f"| {a.get('rule')} {a.get('title')} | {st} | {a.get('action')} | {a.get('detail')} |"
        )
    lines += [
        "",
        "状态含义：触发=本周应执行；条件触发=仅当预设触发条件满足时执行；未触发=本周无动作；缺数据=缺卡无法判断。",
        "纪律：① 不得把 lume 的历史实现收益（如基金块短窗口 5.8%）当作未来预期；② 「触发」的规则不得被写成「可以不做」；"
        "③ 「未触发」的规则不要自行改成触发；④ 数据质量声明里列出的未建模项不得当作零风险。",
        "",
        "### 备注（不构成动作，但影响判断口径）",
    ]
    lines += [f"- {n}" for n in (data.get("notes") or [])] or ["- （无）"]
    lines += [
        "",
        "### 数据质量声明",
        f"- 缺卡：{'、'.join(meta.get('missing') or []) or '无'}",
        f"- 净值质量：被平滑 {_fmt_num(q.get('smooth_n'))} 只（{_fmt_num(q.get('smooth_weight'), '%')} 权重）、稀疏 {_fmt_num(q.get('sparse_n'))} 只（{_fmt_num(q.get('sparse_weight'), '%')} 权重），"
        f"合计 {_fmt_num(q.get('flawed_weight'), '%')} 权重；修正后基金块 σ {_fmt_num(q.get('sigma_after_correction'), '%')}",
        f"- 未建模：现金/黄金/外币等 {_fmt_num(rt.get('not_modeled_pct'), '%')} 权重不计国内久期；外币汇率、信用、赎回条款未建模",
        "",
    ]
    return "\n".join(lines)


def refresh_lume_if_stale(csv_date: str) -> None:
    """台账更新后自动重算 lume 基金风控链（make fund-weekly），与 asset-lens 的 check_freshness 同思路。

    新鲜判据：digest 的 as_of ≥ 台账日期，或 digest 的 generated_at 日期 ≥ 台账日期
    （生成本身就是在该台账之后跑的；NAV 可能滞后台账 1–3 天，不能拿 as_of 卡死导致每次都重跑）。
    lume 缺失或刷新失败只告警不退出——后续 build_fund_risk_section 会把「缺失/过期」写进 prompt。
    """
    if not (LUME / "Makefile").is_file():
        print(f"⚠️ 未找到 lume 项目（{LUME}），跳过基金层风控刷新", flush=True)
        return
    data, err = _lume_digest()
    if not err:
        meta = data.get("meta") or {}
        as_of = str(meta.get("as_of") or "").replace("-", "")
        gen = str(meta.get("generated_at") or "")[:10].replace("-", "")
        if csv_date and ((as_of and as_of >= csv_date) or (gen and gen >= csv_date)):
            return
    print(
        f"🔄 lume 基金风控数据过期（as_of {(data.get('meta') or {}).get('as_of') or '缺失'}，台账 {csv_date}），"
        "自动执行 make fund-weekly…",
        flush=True,
    )
    try:
        subprocess.run(
            ["make", "fund-weekly"],
            cwd=str(LUME),
            capture_output=True,
            text=True,
            timeout=600,
            check=True,
        )
        print("✅ lume 基金风控已刷新", flush=True)
    except Exception as e:  # noqa: BLE001
        detail = (getattr(e, "stderr", "") or getattr(e, "stdout", "") or str(e))[:400]
        print(f"⚠️ lume 基金风控刷新失败（不阻断周报，按已有数据/缺口声明继续）：{detail}", flush=True)


def build_fed_autofetch_section() -> str:
    """asset-lens market_env.json 的 Fed 自动抓取指标（若存在）。

    该指标由 asset-lens `make analyze` 自动从 FRED 抓取（议息会议后更新），
    比 CSV 手工列「美联基利率」新。抓取源是 EFFR（有效联邦基金利率）这一市场成交
    利率，并非 FOMC 政策目标区间——注入时必须显式区分二者，防止模型把 EFFR 单点值
    误写成「目标利率 X%」（2026-11-21 周报即犯此错）。两源冲突以自动抓取为准
    （人工注记仍最优先——注记可能刚记录了一次自动抓取尚未反映的最新议息）。
    读不到文件/指标时静默跳过，不中断周报生成。
    """
    try:
        path = ASSET_LENS / "asset_lens" / "data" / "market_env.json"
        with open(path, encoding="utf-8") as f:
            env = json.load(f)
        ind = env.get("indicators", {}).get("fed_funds_rate")
        if not ind or not ind.get("auto"):
            return ""
        val = ind.get("value")
        if val is None:
            return ""
        updated = env.get("updated_at", "unknown")
        source = ind.get("source", "")
        captured = str(ind.get("captured_at", "") or "")
        is_stale = bool(ind.get("stale"))
        stale_age = ind.get("stale_age_days")
        # 若抓取端没写 captured_at，从 source 括号里的日期回退解析（YYYY-MM-DD 自动抓取）
        if not captured:
            m = re.search(r"(\d{4}-\d{2}-\d{2})", source)
            if m:
                captured = m.group(1)
        # 双保险：即使抓取端没标 stale，但 captured_at 距今 >45 天也视为过期
        if not is_stale and captured:
            try:
                age = (datetime.now() - datetime.strptime(captured, "%Y-%m-%d")).days
                if age > 45:
                    is_stale = True
                    stale_age = stale_age or age
            except ValueError:
                pass

        # 过期头注（醒目、置顶，让模型知道这个数不能当现值用）
        if is_stale:
            age_txt = f"{stale_age} 天" if stale_age else "较久"
            header = (
                f"> 🚨 **抓取已过期**：以下 EFFR 值 {val}% 上次成功抓取于 **{captured or '未知'}**"
                f"（距今约 {age_txt}），**期间可能已发生 FOMC 议息**——"
                f"**禁止**把它当作本周现值使用；请以「人工市场注记」段的目标区间为准，"
                f"若注记也缺，只能表述为「上次抓取（{captured or '?'}）EFFR={val}%，最新 EFFR 以 FOMC 决议为准」。\n\n"
            )
        else:
            header = ""

        return header + f"""## 联邦基金利率（自动抓取，优先于 CSV 手工列）

- 自动抓取值：**{val}%**（asset-lens 抓取源：{source}，数据更新于 {updated}{f"，本次抓取于 {captured}" if captured else ""}）
- ⚠️ **口径纪律（务必遵守，历史周报在此出错）**：该 {val}% 是**有效联邦基金利率 EFFR**
  （日度市场成交利率），**不是 FOMC 政策目标利率**。政策目标利率是一个**区间**
  （如 3.75%–4.00%），与 EFFR 单点数值不同，二者不可混用、不可相互替代。
  - 报告中**禁止**写「Fed 目标利率升至 {val}%」或「目标利率 {val}%」——这是把 EFFR
    误当成目标利率。正确写法：「EFFR {val}%，对应政策目标区间以最近一次 FOMC 决议为准」。
  - 目标区间与「最近一次加息/降息发生在何时」以「人工市场注记」为准（见下）。
    若注记缺席，只能陈述 EFFR 现值，**不得推定目标区间或加息时点**。
- 上方 CSV 快照的「美联基利率」为手工周更列，若与本值不一致，以本自动值为准
  判断利率环境（CSV 列在议息周滞后是已知现象）。
"""
    except Exception:
        return ""


def load_market_notes(current_date: str) -> str:
    """人工市场注记：market-notes.md 的生效段注入 prompt（已过期的段自动剔除）。

    通道定位（重要——防止陈旧数字「压制」新快照）：
    - 注记通道只承载 **CSV 没有的外生宏观事件**（美联储议息、政策、市场异动）；
    - **组合数字（总资产/盈亏/个券持仓）永远以 CSV 快照为准**——写进注记会在
      快照更新后变成陈旧值，反而误导模型，故注记里不应出现这类条目；
    - 段标题可带「（expires=YYYY-MM-DD）」，数据日期 ≥ 过期日时该段整段剔除。

    首段 `## ` 之前的说明性文字（usage）与 HTML 注释不注入。
    """
    p = BASE / "market-notes.md"
    if not p.exists():
        return ""
    text = p.read_text(encoding="utf-8").strip()
    if not text:
        return ""
    cur = current_date.replace("-", "")
    kept = []
    for sec in re.split(r"(?m)^## ", text)[1:]:
        head = sec.splitlines()[0] if sec.splitlines() else ""
        m = re.search(r"expires=(\d{4}-?\d{2}-?\d{2})", head)
        if m and cur >= m.group(1).replace("-", ""):
            continue  # 过期段，不注入
        if "历史" in head or "不注入" in head:
            continue  # 显式留档段
        kept.append(re.sub(r"<!--.*?-->", "", sec, flags=re.S).rstrip())
    kept = [k for k in kept if k.strip()]
    if not kept:
        return ""
    body = "\n## ".join(["## "] + kept)
    return f"""## 人工市场注记（仅外生宏观事件；该范围内优先于 CSV 市场段）

以下注记由持有人手工记录。适用范围与规则：
- 适用**外生宏观事件**（美联储议息、政策、市场异动）：该范围内与 CSV 数据冲突时，
  以注记为准，并在报告中说明对应 CSV 列滞后；
- **组合数字（总资产、盈亏、个券持仓）永远以 CSV 快照为准**，不以注记中出现过的
  任何数字为准——注记通道不接受此类条目。

{body}
"""


def find_prior_report(current_date: str):
    """找当前数据日期之前的最新一期周报（跨 provider 目录），返回 (path, date) 或 None。"""
    cands = []
    for f in (BASE / "output").glob("*/weekly_review_*.md"):
        m = re.search(r"weekly_review_(\d{8})", f.name)
        if m and m.group(1) < current_date:
            cands.append((m.group(1), f))
    if not cands:
        return None
    d, f = max(cands)
    return f, d


def build_prior_review_section(current_date: str) -> tuple[str, str]:
    """上期建议跟踪：注入上期「建议操作」清单 + 逐条回应要求，防止每期重复空转。

    返回 (小节文本, 任务追加项)；无上期报告时两者为空串。
    """
    prior = find_prior_report(current_date)
    if not prior:
        return "", ""
    path, pdate = prior
    try:
        text = path.read_text(encoding="utf-8")
        m = re.search(r"### 建议操作.*?\n(.*?)(?=\n### |\n## |$)", text, re.S)
        sugg = (m.group(1).strip()[:4000] if m else "").strip()
    except Exception:
        sugg = ""
    sugg_block = sugg or "（未能自动提取建议清单，请读取全文自行核对）"
    section = f"""## 上期建议跟踪（必须逐条回应）

上期周报（数据截止 {pdate[:4]}年{pdate[4:6]}月{pdate[6:8]}日，{path}）的建议操作清单如下。
本期若重新提出与上期相同的建议，必须在条目末尾注明「(上期已建议)」，并说明：
- 上期为何未执行（等待的信号是否已成立 / 未成立 / 持有人未操作）；
- 本期是否应升级优先级、缩小范围或放弃。
连续 2 期出现且仍未执行的建议，默认降级为「观察项」而非「待办项」，除非出现新的触发信号。

上期建议（节选）：
{sugg_block}
"""
    task_item = (
        "4. **上期建议跟踪**：对「上期建议跟踪」小节逐条给出 已执行/未执行(原因)/"
        "继续观察/升级/放弃 的判定，重复且未执行的条目标注「(上期已建议)」。\n"
    )
    return section, task_item


def main():
    # 数据可能过期：先检查，过期则自动刷新 asset-lens（calculate/analyze/compare）再继续，
    # 确保后续 load_json 读到的是刷新后的最新快照。
    check_freshness(_latest_output_file(".json"))
    refresh_lume_if_stale(get_csv_date())
    data = load_json()
    products = load_products()
    # 脱敏模式下的百分比换算基准：组合总资产（只在本机用，不进提示词）
    global _TOTAL_ASSETS
    try:
        _TOTAL_ASSETS = float(data.get("comprehensive_evaluation", {}).get("total_current_amount", 0) or 0)
    except (TypeError, ValueError):
        _TOTAL_ASSETS = 0.0
    data_date, market, prev_row, curr_row = get_market()
    gold_trend = build_gold_trend()
    market_context = build_market_context(prev_row, curr_row)
    property_trend = build_property_trend()
    exchange_rates = build_exchange_rates()
    dca_review = build_dca_review(products)
    c_class_alert = build_c_class_alert(products)
    growth_details = build_growth_details(products)
    market_notes = load_market_notes(data_date)
    fed_section = build_fed_autofetch_section()
    fund_risk_section = build_fund_risk_section(data_date)
    prior_section, prior_task = build_prior_review_section(data_date)
    if REDACT_AMOUNTS:
        # 上一期复盘是历史产物，里面带真实金额，脱敏模式下必须一起抹掉
        prior_section = scrub_amounts(prior_section)
        prior_task = scrub_amounts(prior_task)
        market_notes = scrub_amounts(market_notes)
    snapshot_date = f"{data_date[:4]}年{data_date[4:6]}月{data_date[6:8]}日"

    privacy_block = ""
    if REDACT_AMOUNTS:
        privacy_block = f"""
## 隐私模式：金额已归一化

本次数据已做金额脱敏：所有金额都以「占组合的百分比」给出，组合规模只以档位表示（当前档位：{size_tier(_TOTAL_ASSETS)}）。
输出时必须遵守：

- **不得出现任何货币金额**（`¥`、`元`、`万元`）或具体金额数字；
- 表达调仓幅度时，用「占组合 X 个百分点」「减到 X%」这类比例表述；
- 确需引用绝对金额时，只能写占位符 `[[AMT:12.5]]`（数字是占组合的百分比，如 12.5 表示 12.5%），由本机回填真实金额——**不要自己换算成钱**。
"""
    md = f"""# 投资周报分析

你是投资顾问团队。以下投资数据截止 {snapshot_date}（快照日期，非真实"本周"范围）。
请始终以 {snapshot_date} 作为分析的时间基准，不要推定数据覆盖了后续日期。
{privacy_block}

## 组合概览

{build_overview(data)}

## 自动检测问题

{detect_issues(products)}

{gold_trend}

{property_trend}

{exchange_rates}

{dca_review}

{c_class_alert}

## 资产配置

{build_allocation(data, products)}

## 角色分层占比

{build_role_breakdown(data, products)}

## 增长引擎持仓明细（逐只分析加减仓）

{build_growth_details(products)}

## 黄金持仓明细（逐只覆盖，对冲仓位不止损）

{build_gold_details(products)}

## 风险分布

{build_risk(data)}

{market}

{market_context}

{fed_section}
{fund_risk_section}
{market_notes}
{prior_section}
## 投资效率

{build_efficiency(data)}

## 时间分组

{build_time_groups(data)}

{build_strategy_principles()}
## 任务

⚠️ **重要：以上所有数据（组合概览、市场行情、收益排名）均为 {snapshot_date} 的快照，不代表当前实时状态。**
市场行情可能在快照日之后已发生变化，请勿将快照数据当作"本周最新"来分析。
调仓建议应基于快照反映的结构问题（如长期亏损、低效资金），而非假定行情延续。

1. **数据诊断**：基于快照数据，识别持仓中的结构问题（长期亏损、资金效率低、同类重复等）
2. **风险警示**：指出需要关注的风险点，标注数据截止日期
3. **调仓建议**：针对结构性问题提出具体操作建议，不预测市场方向
4. **基金层风控与规则动作**：上节「基金层风控与规则动作（lume）」存在时——
   - 调仓建议必须**先原样列出规则动作表**（规则 / 状态 / 动作），再按优先级展开解释；不得自行放宽或放大规则里的幅度/上限；
   - 「触发」的规则不得写成「可以不做」；「未触发」的规则不要改成触发；
   - 不得把 lume 的历史实现收益（如基金块短窗口年化）当作未来预期；lume 数据缺失或过期时如实标注「基金层风控数据缺失/过期（as_of …）」，不要编造。
{prior_task}
"""
    out = BASE / "output/portfolio_review_prompt.md"
    archive_dir = BASE / "output/archive"
    meta_file = BASE / "output/portfolio_review_meta.json"
    meta_file.write_text(
        json.dumps(
            {
                "redacted": REDACT_AMOUNTS,
                "total_assets": _TOTAL_ASSETS,
                "tier": size_tier(_TOTAL_ASSETS),
                "risk_mid_high_pct": mid_high_risk_pct(data),
                "snapshot_date": data_date,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # meta 含组合总额：只让本机当前用户可读（与 .env 同一口径）。
    os.chmod(meta_file, 0o600)
    if "--print" in sys.argv:
        print(md)
    else:
        out.write_text(md, encoding="utf-8")
        # prompt 含逐只持仓结构，虽已按比例脱敏，仍只让本机当前用户可读。
        os.chmod(out, 0o600)
        # 按日期归档一份，供季度回顾用
        archive_dir.mkdir(exist_ok=True)
        # 使用 money-csv 数据的日期，而不是当前日期
        archive_file = archive_dir / f"weekly_{data_date}.md"
        archive_file.write_text(md, encoding="utf-8")
        os.chmod(archive_file, 0o600)
        # 归档目录只保留最近 26 份周报（约半年），防止无限增长
        archived = sorted(archive_dir.glob("weekly_*.md"))
        if len(archived) > 26:
            for stale in archived[:-26]:
                stale.unlink()
        print(f"✅ 已写入 {out} ({len(md)} 字符) → 已归档 {archive_file}")


if __name__ == "__main__":
    main()
