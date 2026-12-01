"""编排层测试 — 判决检测、循环控制、trace 文件。"""

import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from autogen_agentchat.messages import TextMessage

from src.autogen_pse import orchestrator
from src.autogen_pse.orchestrator import (
    MAX_FAIL_RETRIES,
    MAX_PARTIAL_RETRIES,
    TURNS_PER_CYCLE,
    _detect_outcome,
    _task_brief,
    create_pse_team,
)


class TestTaskBrief:
    def test_skips_markdown_heading_for_a_useful_label(self):
        """回归：取首行会得到固定标题 `# 投资周报分析`，每次运行日志一样；
        正文首行才带数据截止日期，能区分跑的是哪份数据。"""
        task = (
            "# 投资周报分析\n\n"
            "你是投资顾问团队。以下投资数据截止 2026年11月28日。\n"
        )
        assert _task_brief(task) == "你是投资顾问团队。以下投资数据截止 2026年11月28日。"

    def test_falls_back_to_empty_for_heading_only_task(self):
        assert _task_brief("# 只有标题\n\n---\n") == ""


class TestDetectOutcome:
    def test_planner_delivered_without_evaluator_pass_not_pass(self):
        """Planner 单独说"交付完成"但没有 Evaluator PASS 判决 → 不应判 PASS。

        回归测试：免费模型第一轮规划时误抄 prompt 的"交付完成"字样，
        曾导致流水线提前终止、Specialist 从未发言。
        """
        msgs = [TextMessage(content="交付完成", source="Planner")]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome != "PASS"

    def test_planner_delivered_after_evaluator_pass(self):
        """Planner 在 Evaluator 给出 PASS 判决后宣布"交付完成" → PASS。"""
        msgs = [
            TextMessage(content="## 判决: PASS\n**原因码**: OK", source="Evaluator"),
            TextMessage(content="✅ 交付完成", source="Planner"),
        ]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "PASS"
        assert reason == "OK"

    def test_evaluator_delivered(self):
        """Evaluator 直接宣布"交付完成" → PASS。"""
        msgs = [TextMessage(content="验证通过，交付完成", source="Evaluator")]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "PASS"
        assert reason == "OK"

    def test_blocked(self):
        msgs = [TextMessage(content="BLOCKED: 无法完成", source="Planner")]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome != "BLOCKED"  # 无 Evaluator BLOCKED 判决在先 → 误抄，忽略

    def test_evaluator_blocked(self):
        msgs = [TextMessage(content="## 判决: BLOCKED", source="Evaluator")]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "BLOCKED"
        assert reason == "UNKNOWN"

    def test_evaluator_fail(self):
        msgs = [TextMessage(content="FAIL: 关键数据错误", source="Evaluator")]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "FAIL"
        assert reason == "FAIL"  # 无原因码时 fallback 到判决名

    def test_specialist_complete_report_without_evaluator_pass(self):
        """Evaluator 只发工具调用、没留文本判决，但 Specialist 已交付完整报告
        → 记 PASS/SPECIALIST_DELIVERY，而不是 TIMEOUT（2026-11-30 实况）。"""
        report = "## 🎯 最终结论\n\n### 市场回顾\n" + "内容" * 500 + "\n\n### 关键发现\n" + "发现" * 500
        msgs = [TextMessage(content=report, source="Specialist")]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "PASS"
        assert reason == "SPECIALIST_DELIVERY"

    def test_short_specialist_reply_is_not_delivery(self):
        msgs = [TextMessage(content="你好！有什么我可以帮你吗？", source="Specialist")]
        outcome, _reason, _summary = _detect_outcome(msgs)
        assert outcome == "TIMEOUT"

    def test_evaluator_partial(self):
        msgs = [TextMessage(content="PARTIAL: 第3项数据不符", source="Evaluator")]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "PARTIAL"
        assert reason == "PARTIAL"  # 无原因码时 fallback

    def test_reason_code_extraction(self):
        """从结构化格式中提取原因码。"""
        msgs = [TextMessage(
            content="## 判决: PARTIAL\n**原因码**: DATA_MISMATCH\n**问题**: 合计误差500元",
            source="Evaluator",
        )]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "PARTIAL"
        assert reason == "DATA_MISMATCH"

    def test_reason_code_fail_rule_violation(self):
        msgs = [TextMessage(
            content="## 判决: FAIL\n**原因码**: RULE_VIOLATION\n**问题**: 建议卖出亏损<30%的红利产品",
            source="Evaluator",
        )]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "FAIL"
        assert reason == "RULE_VIOLATION"

    def test_evaluator_pass(self):
        """Evaluator 输出 ## 判决: PASS 应被识别。"""
        msgs = [TextMessage(
            content="验证通过\n\n## 判决: PASS\n**原因码**: OK\n**问题**: 无",
            source="Evaluator",
        )]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "PASS"
        assert reason == "OK"

    def test_pass_after_partial(self):
        """如果有 PASS 也有 PARTIAL，PASS 胜出。"""
        msgs = [
            TextMessage(content="PARTIAL: 小问题", source="Evaluator"),
            TextMessage(content="Specialist 已修复", source="Specialist"),
            TextMessage(content="PASS: 验证通过，交付完成", source="Evaluator"),
            TextMessage(content="交付完成", source="Planner"),
        ]
        outcome, reason, _summary = _detect_outcome(msgs)
        assert outcome == "PASS"

    def test_timeout_when_no_verdict(self):
        msgs = [TextMessage(content="正在分析数据...", source="Planner")]
        outcome, reason, summary = _detect_outcome(msgs)
        assert outcome == "TIMEOUT"
        assert reason == "UNKNOWN"
        assert "正在分析" in summary

    def test_summary_truncated(self):
        msgs = [TextMessage(content="FAIL: " + "X" * 3000, source="Evaluator")]
        outcome, _reason, summary = _detect_outcome(msgs)
        assert outcome == "FAIL"
        assert len(summary) == 2000


class TestTraceFiles:
    def test_two_writes_in_same_millisecond_get_distinct_files(self, tmp_path, monkeypatch):
        """回归：trace 文件名曾只精确到秒，同一毫秒内两次写会互相覆盖，
        并发任务因此串台（读到别人的 Specialist 输出）。"""

        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 1, 2, 3, 4, 5, 123456)

        monkeypatch.setattr(orchestrator, "TRACE_DIR", tmp_path)
        monkeypatch.setattr(orchestrator, "datetime", _FrozenDatetime)

        report = orchestrator.TokenReport()
        first = orchestrator._write_trace("t0", "PASS", 1, [], report, "task")
        second = orchestrator._write_trace("t0", "PASS", 1, [], report, "task")

        assert first != second
        assert first.is_file() and second.is_file()
        assert first.name.startswith("trace_20260102_030405_123_")
        assert second.name.startswith("trace_20260102_030405_123_")
        assert first.parent == tmp_path and second.parent == tmp_path
        # 文件名后缀就是 run_id，并与 trace JSON 里的一致（日志 / 页脚靠它对齐）
        first_id = json.loads(first.read_text())["run_id"]
        second_id = json.loads(second.read_text())["run_id"]
        assert len(first_id) == 12 and len(second_id) == 12
        assert first_id != second_id
        assert first.name == f"trace_20260102_030405_123_{first_id}.json"
        assert second.name == f"trace_20260102_030405_123_{second_id}.json"
        # 原子写：不应残留临时文件
        assert list(tmp_path.glob(".trace_*.tmp")) == []

    def test_cleanup_skips_files_that_vanished(self, tmp_path, monkeypatch):
        """回归：并发清理时 glob 出来的文件可能在 stat 前就被另一个进程删掉。
        旧实现每题都 stat 一次，FileNotFoundError 会把一轮已写完 trace 的
        运行打挂；现在应跳过已消失的文件而不是抛异常。"""
        surviving = tmp_path / "trace_20260101_000000_000_aaaaaaaaaaaa.json"
        surviving.write_text("{}", encoding="utf-8")
        gone = tmp_path / "trace_20260101_000001_000_bbbbbbbbbbbb.json"  # 故意不创建

        real_glob = Path.glob

        def fake_glob(self, pattern):
            if self == tmp_path and pattern == "trace_*.json":
                return iter([surviving, gone])
            return real_glob(self, pattern)

        monkeypatch.setattr(Path, "glob", fake_glob)
        monkeypatch.setattr(orchestrator, "TRACE_DIR", tmp_path)

        orchestrator._cleanup_old_traces()  # 不应抛异常

        assert surviving.exists()

    def test_run_task_returns_trace_path_it_wrote(self, tmp_path, monkeypatch):
        """回归：run_task 必须显式返回本次 trace 路径，调用方不再依赖
        模块级 LAST_TRACE_FILE，也不会误取目录里别的任务的 trace。"""
        monkeypatch.setattr(orchestrator, "TRACE_DIR", tmp_path)

        async def fake_cycle(team, task, verbose):
            messages = [{"source": "Specialist", "content": "报告正文"}]
            return orchestrator.CycleResult(
                "PASS", "ok", orchestrator.TokenReport(), messages, reason="OK"
            )

        monkeypatch.setattr(orchestrator, "_run_one_cycle", fake_cycle)

        result, _report, trace_file = asyncio.run(
            orchestrator.run_task(MagicMock(), "测试任务", verbose=False)
        )

        assert trace_file.parent == tmp_path
        assert trace_file.is_file()
        assert trace_file.name.startswith("trace_")
        data = json.loads(trace_file.read_text())
        assert data["task"] == "测试任务"
        assert data["cycles"][0]["outcome"] == "PASS"
        # run_id 从 run_task 生成，并同时出现在文件名和 trace JSON 里
        assert data["run_id"] and trace_file.stem.endswith(data["run_id"])
        assert sorted(p.name for p in tmp_path.glob("trace_*.json")) == [trace_file.name]

        # TaskResult 带上本次运行的消息，报告提取不必再读 trace 文件
        assert [m.source for m in result.messages] == ["Specialist"]
        assert result.messages[0].content == "报告正文"

    def test_result_messages_cover_all_cycles(self, tmp_path, monkeypatch):
        """回归：循环在 PARTIAL/FAIL 后会继续跑下一轮，最后交付的那轮可能比
        前一轮短。消息路径必须能看见所有轮次，否则抽出的周报会比 trace 路径短。"""
        monkeypatch.setattr(orchestrator, "TRACE_DIR", tmp_path)
        outcomes = iter(["PARTIAL", "PASS"])

        async def fake_cycle(team, task, verbose):
            outcome = next(outcomes)
            messages = [{"source": "Specialist", "content": f"轮次{outcome}"}]
            return orchestrator.CycleResult(
                outcome, "ok", orchestrator.TokenReport(), messages
            )

        monkeypatch.setattr(orchestrator, "_run_one_cycle", fake_cycle)

        result, _report, _trace = asyncio.run(
            orchestrator.run_task(MagicMock(), "测试任务", verbose=False)
        )

        assert [m.content for m in result.messages] == ["轮次PARTIAL", "轮次PASS"]

    def test_cleanup_removes_stale_tmp_not_fresh_one(self, tmp_path, monkeypatch):
        """回归：进程被杀会留下 `.trace_*.tmp`，_cleanup_old_traces 只扫
        `trace_*.json` 时它们会永远堆在目录里。按年龄清，但不能删掉并发
        运行正在写的临时文件。"""
        monkeypatch.setattr(orchestrator, "TRACE_DIR", tmp_path)

        stale = tmp_path / ".trace_abcd1234.tmp"
        fresh = tmp_path / ".trace_efgh5678.tmp"
        stale.write_text("{}", encoding="utf-8")
        fresh.write_text("{}", encoding="utf-8")
        two_hours_ago = time.time() - 2 * 3600
        os.utime(stale, (two_hours_ago, two_hours_ago))

        orchestrator._cleanup_old_traces()

        assert not stale.exists()
        assert fresh.exists()

    def test_concurrent_runs_keep_their_own_trace(self, tmp_path, monkeypatch):
        """回归：两个 run_task 交错执行时，各自拿到的 trace 必须是自己的
        （本轮传进去的消息 + 任务文本），不能互相串台。"""
        monkeypatch.setattr(orchestrator, "TRACE_DIR", tmp_path)

        async def fake_cycle(team, task, verbose):
            await asyncio.sleep(0.01)  # 让两个 run_task 真正交错
            messages = [{"source": "Specialist", "content": f"报告:{task}"}]
            return orchestrator.CycleResult(
                "PASS", "ok", orchestrator.TokenReport(), messages, reason="OK"
            )

        monkeypatch.setattr(orchestrator, "_run_one_cycle", fake_cycle)

        async def run_both():
            return await asyncio.gather(
                orchestrator.run_task(MagicMock(), "任务A", verbose=False),
                orchestrator.run_task(MagicMock(), "任务B", verbose=False),
            )

        (_, _, path_a), (_, _, path_b) = asyncio.run(run_both())

        assert path_a != path_b
        assert path_a.is_file() and path_b.is_file()
        data_a = json.loads(path_a.read_text())
        data_b = json.loads(path_b.read_text())
        assert data_a["task"] == "任务A"
        assert data_b["task"] == "任务B"
        assert data_a["cycles"][0]["messages"][0]["content"] == "报告:任务A"
        assert data_b["cycles"][0]["messages"][0]["content"] == "报告:任务B"


class TestLoopParams:
    def test_max_partial_retries(self):
        assert MAX_PARTIAL_RETRIES == 3

    def test_max_fail_retries(self):
        assert MAX_FAIL_RETRIES == 2

    def test_turns_per_cycle(self):
        assert TURNS_PER_CYCLE == 9


class TestCreateTeam:
    @patch("src.autogen_pse.orchestrator.OpenAIChatCompletionClient")
    @patch("src.autogen_pse.orchestrator.create_planner")
    @patch("src.autogen_pse.orchestrator.create_specialist")
    @patch("src.autogen_pse.orchestrator.create_evaluator")
    def test_default_task_is_none(self, mock_ev, mock_sp, mock_pl, mock_cl):
        mock_pl.return_value = MagicMock()
        mock_sp.return_value = MagicMock()
        mock_ev.return_value = MagicMock()
        mock_cl.return_value = MagicMock()

        team = create_pse_team()
        assert team is not None
        # 默认 task=None 时应该用 demo 提示词
        mock_pl.assert_called_once()
        args, _kwargs = mock_pl.call_args
        assert args[1] is None  # task=None

    @patch("src.autogen_pse.orchestrator.OpenAIChatCompletionClient")
    @patch("src.autogen_pse.orchestrator.create_planner")
    @patch("src.autogen_pse.orchestrator.create_specialist")
    @patch("src.autogen_pse.orchestrator.create_evaluator")
    def test_task_passed_through(self, mock_ev, mock_sp, mock_pl, mock_cl):
        mock_pl.return_value = MagicMock()
        mock_sp.return_value = MagicMock()
        mock_ev.return_value = MagicMock()
        mock_cl.return_value = MagicMock()

        create_pse_team(task="portfolio_review")
        args, _kwargs = mock_pl.call_args
        assert args[1] == "portfolio_review"
