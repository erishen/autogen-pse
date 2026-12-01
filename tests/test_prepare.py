"""prepare.py 关键函数测试 — 纯逻辑验证，不依赖真实 CSV 数据。"""

import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_HERE = Path(__file__).parent
_BASE = _HERE.parent
_PREPARE_PATH = _BASE / "tasks/portfolio-review/prepare.py"
_RUN_PATH = _BASE / "tasks/portfolio-review/run.py"

spec = importlib.util.spec_from_file_location("prepare", _PREPARE_PATH)
prepare = importlib.util.module_from_spec(spec)

run_spec = importlib.util.spec_from_file_location("run_mod", _RUN_PATH)
run_mod = importlib.util.module_from_spec(run_spec)

_ENV_MOCK = {
    "PSE_LONG_LOSS_DAYS": "180",
    "PSE_LOW_EFF_DAYS": "365",
    "PSE_LOW_EFF_MAX_RETURN": "1.5",
    "PSE_LOW_EFF_MIN_AMOUNT": "10000",
    "PSE_HIGH_VOL_MIN_RETURN": "50",
    "PSE_HIGH_VOL_MAX_DAYS": "180",
    "PSE_HIGH_VOL_MIN_AMOUNT": "5000",
    "PSE_LARGE_POS_TYPES": "理财,债券",
    "PSE_LARGE_POS_MIN_AMOUNT": "100000",
    "PSE_LARGE_POS_MAX_RETURN": "2.5",
    "PSE_CUR_LOSS_THRESHOLD": "-5",
    "PSE_CUR_LOSS_MIN_AMOUNT": "3000",
    "MARKET_INDICES": "index1,index2",
    "PROP_CORE_VALUE": "core_value_col",
    "PROP_CORE_ESTIMATE": "core_estimate_col",
    "PROP_CORE_DIFF": "core_diff_col",
    "PROP_CORE_UNITS": "",
    "PROP_CORE_PRICE": "",
    "PROP_CORE_LISTING": "",
    "PROP_DISTRICTS": "district1,district2",
    "PROP_OLD_VALUE": "old1,old2",
    "GOLD_GLD_COL": "gold_gld",
    "GOLD_DOMESTIC_COL": "gold_domestic",
    "GOLD_EXCHANGE_COL": "gold_exchange",
    "MARKET_EXTRA": "metric1,metric2",
}


def _make_products(rows: list[dict]) -> list[dict]:
    """补充产品记录 — prepare.py 优先使用 \ufeff名称。"""
    return [{k: v for k, v in r.items()} for r in rows]


@pytest.fixture(autouse=True)
def _setup_env():
    """每个测试前注入环境变量并导入模块。"""
    with patch.dict(os.environ, _ENV_MOCK, clear=False):
        os.chdir(str(_BASE))
        sys.path.insert(0, str(_BASE))
        # run.py 需要 TRACE_DIR 和 PROMT_FILE
        from pathlib import Path as P

        run_mod.TRACE_DIR = P("/tmp/test_traces")
        run_mod.PROMPT_FILE = P("/tmp/test_prompt.md")
        spec.loader.exec_module(prepare)
        run_spec.loader.exec_module(run_mod)
        yield


# ── detect_issues ──


@pytest.mark.parametrize(
    "products,expected_section,expected_count",
    [
        (
            [
                {
                    "名称": "测试理财",
                    "类型": "理财",
                    "投资天数": "400",
                    "年化收益率(%)": "1.2",
                    "当前金额": "50000",
                    "实际收益率(%)": "2",
                }
            ],
            "资金效率低",
            1,
        ),
        (
            [
                {
                    "名称": "边界理财",
                    "类型": "理财",
                    "投资天数": "400",
                    "年化收益率(%)": "1.5",
                    "当前金额": "50000",
                    "实际收益率(%)": "2",
                }
            ],
            "资金效率低",
            0,
        ),
        (
            [
                {
                    "名称": "亏损基金",
                    "类型": "基金",
                    "投资天数": "50",
                    "年化收益率(%)": "-10",
                    "实际收益率(%)": "-8.0",
                    "当前金额": "5000",
                }
            ],
            "累计亏损",
            1,
        ),
        (
            [
                {
                    "名称": "微亏基金",
                    "类型": "基金",
                    "投资天数": "50",
                    "年化收益率(%)": "-4",
                    "实际收益率(%)": "-4.0",
                    "当前金额": "5000",
                }
            ],
            "累计亏损",
            0,
        ),
    ],
)
def test_detect_issues(products, expected_section, expected_count):
    result = prepare.detect_issues(_make_products(products))
    count = result.count(expected_section)
    assert count == expected_count, f"期望 {expected_count}，实际 {count}\n{result}"


# ── build_dca_review / build_c_class_alert ──


def test_build_dca_review():
    products = [
        {
            "名称": "宽基指数定投A",
            "类型": "定投基金",
            "当前金额": "50000",
            "实际收益率(%)": "-3.0",
            "投资天数": "200",
            "年化收益率(%)": "-5.5",
        },
        {
            "名称": "海外指数定投B",
            "类型": "定投基金",
            "当前金额": "30000",
            "实际收益率(%)": "8.0",
            "投资天数": "400",
            "年化收益率(%)": "7.3",
        },
        {"名称": "普通理财", "类型": "理财", "当前金额": "100000"},
    ]
    result = prepare.build_dca_review(products)
    assert "⚠️" in result or "✅" in result
    assert "普通理财" not in result


def test_build_c_class_alert():
    products = [
        {"名称": "指数增强C", "投资天数": "200", "当前金额": "50000"},
        {"名称": "指数增强A", "投资天数": "200", "当前金额": "50000"},
        {"名称": "短持C基", "投资天数": "100", "当前金额": "50000"},
        {"名称": "分红Y份额", "投资天数": "300", "当前金额": "3000"},
    ]
    result = prepare.build_c_class_alert(products)
    # C 类长持应触发，A 类和短持 C 不应触发
    assert "增强C" in result
    assert "增强A" not in result
    assert "短持C" not in result
    assert "分红Y" in result  # Y 类也处理


# ── is_usable_review ──


@pytest.mark.parametrize(
    "text,expected",
    [
        ("# 投资组合诊断 — 最终结论\n\n帮你吗？", False),  # fastpath 误命中的 canned reply
        ("## 🎯 最终结论\n" + "### 市场回顾\n" + "数据" * 500, False),  # 章节不足
        (
            "# 投资组合诊断 — 最终结论\n\n"
            + "### 市场回顾\n"
            + "数据" * 400
            + "\n\n### 关键发现\n"
            + "发现" * 400,
            True,
        ),
    ],
)
def test_is_usable_review_rejects_degenerate_output(text, expected):
    assert run_mod.is_usable_review(text) is expected


# ── extract_review_from_trace: 只读本次运行的 trace ──


def test_extract_uses_explicit_trace_not_latest_in_dir(tmp_path):
    older = tmp_path / "trace_20260101_000000.json"
    newer = tmp_path / "trace_20260102_000000.json"  # mtime 更新，内容属于别的任务
    body_a = "## 🎯 最终结论\n\n### 市场回顾\n" + "本期内容" * 300
    body_b = "## 🎯 最终结论\n\n### 市场回顾\n" + "别的任务" * 300
    for p, body in ((older, body_a), (newer, body_b)):
        p.write_text(
            json.dumps({"cycles": [{"messages": [{"source": "Specialist", "content": body}]}]}),
            encoding="utf-8",
        )
    assert "本期内容" in run_mod.extract_review_from_trace("t", older)
    assert "别的任务" in run_mod.extract_review_from_trace("t", newer)


def test_extract_review_from_messages_without_trace(tmp_path):
    """回归：报告提取不该必须读 trace 文件——run_task 返回的 TaskResult.messages
    已经带上了最后一轮消息，直接抽就行（读完文件这个共享介质本身就是串台根源）。"""
    from autogen_agentchat.messages import TextMessage

    body = "## 🎯 最终结论\n\n### 市场回顾\n" + "内容" * 500
    messages = [TextMessage(content=body, source="Specialist")]

    review = run_mod.extract_review(messages, ts="2026-01-01 09:00:00")

    assert review is not None
    assert "最终结论" in review
    assert "报告生成时间: 2026-01-01 09:00:00" in review
    assert list(tmp_path.iterdir()) == []  # 全程没有落到任何文件


def test_extract_review_footer_carries_run_id():
    """方向 4：run_id 贯穿到周报页脚，事后能从报告反查 trace 与日志。"""
    from autogen_agentchat.messages import TextMessage

    body = "## 🎯 最终结论\n\n### 市场回顾\n" + "内容" * 500
    review = run_mod.extract_review(
        [TextMessage(content=body, source="Specialist")],
        ts="2026-01-01 09:00:00",
        run_id="abc123def456",
    )

    assert review is not None
    assert "报告生成时间: 2026-01-01 09:00:00" in review
    assert "运行 ID: abc123def456" in review


def test_run_id_parsed_from_trace_name():
    from pathlib import Path

    new_style = Path("trace_20260101_090000_123_abc123def456.json")
    assert run_mod._run_id_from_trace(new_style) == "abc123def456"
    # 旧文件名没有 run_id 段：返回空串，不把日期当 id
    assert run_mod._run_id_from_trace(Path("trace_20260101_090000.json")) == ""
    assert run_mod._run_id_from_trace(None) == ""


def test_extract_review_prefers_longer_report_across_cycles():
    """回归：消息路径必须能看见所有轮次。最后一轮的 Specialist 报告更短时，
    仍应取前一轮更完整的版本（与 trace 路径口径一致）。"""
    from autogen_agentchat.messages import TextMessage

    long_body = "## 🎯 最终结论\n\n### 市场回顾\n" + "长内容" * 400
    short_body = "## 🎯 最终结论\n\n### 市场回顾\n精简版"
    messages = [
        TextMessage(content=long_body, source="Specialist"),
        TextMessage(content=short_body, source="Specialist"),
    ]

    review = run_mod.extract_review(messages)

    assert review is not None
    assert "长内容" in review
    assert len(review) > len(short_body)


def test_extract_survives_truncated_trace(tmp_path):
    """回归：半截 JSON（写入时进程被杀 / 磁盘满）不能让报告提取抛异常——
    那会让一整轮已成功的分析在最后一步崩掉。"""
    broken = tmp_path / "trace_20260101_090000_123_ab12cd.json"
    broken.write_text('{"cycles": [{"messages": [{"source": "Specialist",', encoding="utf-8")
    assert run_mod.extract_review_from_trace("t", broken) is None


# ── extract_review_from_trace ──


@pytest.mark.parametrize(
    "specialist_content,should_find",
    [
        (
            "## 🎯 最终结论\n\n### 关键发现\n- test\n\n### 建议操作\n- do\n\n### 整体评估\nok",
            True,
        ),
        ("## 最终结论\n\n### 建议操作\n- test\n\n整体评估: ok", True),
        ("# 报告\nsome text\n### 关键发现\n- item\n### 建议操作\n- do", True),
        ("some random text without any markers", "fallback"),  # 无标记时兜底返回尾部
    ],
)
def test_extract_format_compatibility(specialist_content, should_find, tmp_path):
    trace_data = {
        "verdict": "PASS",
        "total_cycles": 1,
        "total_tokens": 100,
        "cycles": [
            {"messages": [{"source": "Specialist", "content": specialist_content}]}
        ],
    }
    trace_file = tmp_path / "trace_20260101_090000_123_ab12cd.json"
    trace_file.write_text(json.dumps(trace_data, ensure_ascii=False), encoding="utf-8")

    result = run_mod.extract_review_from_trace("test-task", trace_file)
    assert result is not None
    if should_find == "fallback":
        assert "投资组合诊断" in result
    else:
        assert any(kw in result for kw in ["最终结论", "关键发现", "建议操作"])
