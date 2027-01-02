"""基金层风控段（lume fund_weekly.json → prepare.py prompt）回归测试。

钉死三件事：
1. 正常摘要必须渲染成「风险仪表 + 规则动作表（含状态中译）+ 备注 + 数据质量声明」，
   且整段不含任何金额符号（lume 摘要只含百分比/无量纲倍数）；
2. 摘要缺失 / 过期时**不静默**：prompt 里必须出现醒目的缺口/过期声明（且不抛异常）；
3. 模板必须真的把 `{fund_risk_section}` 注入进去，任务指令里保留「先原样列出规则动作表」。

用合成摘要做断言（不依赖私有 lume 目录），干净 clone 上全绿；真实摘要存在时额外冒烟一次。
"""

import importlib.util
import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASK_DIR = HERE.parent

_BOOTSTRAP_ENV = {
    "ASSET_LENS_DIR": ".data/asset-lens-placeholder",
    "MONEY_CSV_DIR": ".data/money-csv-placeholder",
    "MARKET_INDICES": "上证指数,沪深300",
    "PSE_LONG_LOSS_DAYS": "1",
    "PSE_LOW_EFF_DAYS": "1",
    "PSE_LOW_EFF_MAX_RETURN": "1",
    "PSE_LOW_EFF_MIN_AMOUNT": "1",
    "PSE_HIGH_VOL_MIN_RETURN": "1",
    "PSE_HIGH_VOL_MAX_DAYS": "1",
    "PSE_HIGH_VOL_MIN_AMOUNT": "1",
    "PSE_LARGE_POS_TYPES": "占位类型",
    "PSE_LARGE_POS_MIN_AMOUNT": "1",
    "PSE_LARGE_POS_MAX_RETURN": "1",
    "PSE_CUR_LOSS_THRESHOLD": "1",
    "PSE_CUR_LOSS_MIN_AMOUNT": "1",
}


def _load_prepare():
    for key, value in _BOOTSTRAP_ENV.items():
        os.environ.setdefault(key, value)
    os.environ["PSE_REDACT_AMOUNTS"] = "1"
    spec = importlib.util.spec_from_file_location(
        "prepare_fund_risk", TASK_DIR / "prepare.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _digest(as_of="2026-12-30", missing=None):
    return {
        "meta": {
            "as_of": as_of,
            "generated_at": "2027-01-02 21:33:35",
            "nav_latest": as_of,
            "window": {"start": "2025-04-16", "end": as_of, "days": 390},
            "fund_weight": 23.0,
            "sources": {},
            "missing": missing or [],
            "daily_limit_cny": 1000,
            "note": "只含百分比",
        },
        "gauges": {
            "sigma_all": {"lo": 1.91, "mid": 2.74, "hi": 3.85},
            "band5": {"lo": 0.35, "mid": 0.5, "hi": 0.7},
            "fund_weight": 23.0,
            "n_funds": 44,
            "sigma_fund": 4.8,
            "ret_ann_short": 5.8,
            "sharpe_short": 1.18,
            "ret_ann_long": 3.8,
            "sigma_long": 4.6,
            "sharpe_long": 0.8,
            "mdd_long": -6.9,
            "n_eff": 2.5,
            "risk_share_fund": 39.9,
            "sigma_all_hold_gov": 2.45,
            "daily_1sigma_pct": 0.17,
            "daily_1sigma_vs_limit": 5.1,
            "equity_weight_fund": 25.1,
            "equity_weight_all": 9.9,
            "rc_by_cat": {
                "债券": {"weight": 71.7, "rc": 9.8},
                "权益": {"weight": 25.1, "rc": 82.4},
            },
            "top_rc": [
                {
                    "name": "某权益基金",
                    "cat": "权益",
                    "weight": 4.1,
                    "rc": 17.3,
                    "sigma_ann": 25.2,
                },
            ],
            "rates": {
                "impact_up100": -2.94,
                "impact_up200": -5.89,
                "share_gov": 60.5,
                "share_bond710": 12.9,
                "rate_vs_equity": 1.48,
                "govlong_weight": 8.9,
                "govlong_dur_mid": 20.0,
                "bond710_weight": 5.0,
                "bond710_dur_mid": 7.6,
                "not_modeled_pct": 26.7,
            },
            "return": {
                "duration_gain_all_impact": 0.67,
                "left_room_bp": 9.6,
                "filled": 0.49,
                "residual": -0.18,
                "sigma_all_after": 2.88,
            },
            "levers": [
                {
                    "key": "fx_cash",
                    "name": "现金 → 美元货基",
                    "w_now": 4.7,
                    "w_to": 14.7,
                    "d_ret": 0.27,
                    "d_sigma": 0.016,
                    "efficiency": 16.5,
                },
            ],
            "quality": {
                "smooth_n": 3,
                "smooth_weight": 14.1,
                "sparse_n": 9,
                "sparse_weight": 14.6,
                "flawed_weight": 28.7,
                "sigma_after_correction": 4.84,
            },
        },
        "actions": [
            {
                "rule": "R1",
                "status": "triggered",
                "title": "权益闸门",
                "action": "不再新增权益",
                "detail": "权益权重 25.1% > 上限 25.0%",
                "params": {},
            },
            {
                "rule": "R5",
                "status": "conditional_only",
                "title": "黄金",
                "action": "只按条件单加",
                "detail": "效率 1:1",
                "params": {},
            },
            {
                "rule": "R2",
                "status": "ok",
                "title": "久期闸门",
                "action": "不加仓",
                "detail": "权重 3.0% < 阈值",
                "params": {},
            },
        ],
        "notes": ["去重后 σ 仅 +0.1pp：清理重复持仓不是风控手段。"],
    }


def _write_digest(tmp_path, digest):
    www = tmp_path / "www"
    www.mkdir(parents=True, exist_ok=True)
    (www / "fund_weekly.json").write_text(
        json.dumps(digest, ensure_ascii=False), encoding="utf-8"
    )
    return tmp_path


def test_renders_gauges_and_rule_table(tmp_path):
    p = _load_prepare()
    lume = _write_digest(tmp_path, _digest())
    sec = p.build_fund_risk_section("20270102", lume_dir=lume)
    assert sec.startswith("## 基金层风控与规则动作（lume")
    assert "1.91% / 2.74% / 3.85%" in sec
    assert "5.1 倍" in sec
    assert "-2.94%" in sec and "-5.89%" in sec
    assert "| R1 权益闸门 | 触发 |" in sec
    assert "| R5 黄金 | 条件触发 |" in sec
    assert "| R2 久期闸门 | 未触发 |" in sec
    assert "去重后 σ 仅 +0.1pp" in sec
    assert "未建模" in sec and "26.7%" in sec
    # 整段不得出现金额符号（摘要本身只含百分比/倍数；容忍度只以「1000 元」文字出现）
    for bad in ("¥", "万元", "2984158", "687641"):
        assert bad not in sec


def test_missing_digest_is_visible_not_silent(tmp_path):
    p = _load_prepare()
    sec = p.build_fund_risk_section("20270102", lume_dir=tmp_path / "nope")
    assert "⚠️" in sec
    assert "未找到 lume 基金风控摘要" in sec
    assert "缺失" in sec and "数据缺失" in sec


def test_corrupt_digest_is_visible(tmp_path):
    p = _load_prepare()
    www = tmp_path / "www"
    www.mkdir(parents=True)
    (www / "fund_weekly.json").write_text("{not json", encoding="utf-8")
    sec = p.build_fund_risk_section("20270102", lume_dir=tmp_path)
    assert "⚠️" in sec and "无法解析" in sec


def test_stale_digest_warns_and_fresh_does_not(tmp_path):
    p = _load_prepare()
    lume = _write_digest(tmp_path, _digest(as_of="2026-12-30"))
    fresh = p.build_fund_risk_section(
        "20270102", lume_dir=lume
    )  # 落后 3 天：只注明滞后，不算过期
    assert "落后台账日期 3 天" in fresh
    assert "🚨 **lume 风控数据过期**" not in fresh
    stale = p.build_fund_risk_section(
        "20270120", lume_dir=lume
    )  # 落后 21 天：必须醒目告警
    assert "🚨 **lume 风控数据过期**" in stale
    assert "落后台账日期 21 天" in stale
    assert "不得当作本周最新" in stale


def test_prompt_template_injects_fund_risk_section():
    src = (TASK_DIR / "prepare.py").read_text(encoding="utf-8")
    assert "{fund_risk_section}" in src, "基金层风控段必须注入 prompt 模板"
    assert "fund_risk_section = build_fund_risk_section(data_date)" in src
    assert "原样列出规则动作表" in src
    assert "refresh_lume_if_stale" in src, "台账更新后应自动刷新 lume 基金风控链"


def test_real_digest_smoke_if_present():
    """本地真实摘要在场时冒烟：能渲染、无金额。干净 clone 没有 lume 时直接跳过。"""
    p = _load_prepare()
    path = p.LUME / "www" / "fund_weekly.json"
    if not path.is_file():
        return
    sec = p.build_fund_risk_section("20270102")
    assert len(sec) > 500
    assert "￥" not in sec and "¥" not in sec
    d = json.loads(path.read_text(encoding="utf-8"))
    # 真实摘要里不应有任何金额字段名
    raw = json.dumps(d, ensure_ascii=False)
    for key in (
        "invest_all_value",
        "sleeve_value",
        "total_current_amount",
        "investable_value",
    ):
        assert key not in raw
