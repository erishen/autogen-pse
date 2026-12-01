"""日志初始化测试 — 保证 info 级（带 run_id）日志真的会输出。"""

import logging

import pytest

from src.autogen_pse.logging_config import configure_logging, line_tag, resolve_log_level


@pytest.fixture(autouse=True)
def _restore_logging():
    """保存/还原 root 与第三方 logger 的状态，避免测试互相污染。

    不主动清空 root.handlers：pytest 的日志插件会在用例期间挂自己的 handler，
    清掉会破坏 “Captured log” 报告（也可能在夹具之后又挂回来）。
    """
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    noisy = {name: logging.getLogger(name).level for name in ("httpx", "openai")}
    try:
        yield root
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        for name, lvl in noisy.items():
            logging.getLogger(name).setLevel(lvl)


def test_env_level_is_used(monkeypatch):
    monkeypatch.setenv("PSE_LOG_LEVEL", "debug")
    assert resolve_log_level() == logging.DEBUG
    assert configure_logging() == logging.DEBUG
    assert logging.getLogger().level == logging.DEBUG


def test_invalid_level_falls_back_to_info(monkeypatch):
    monkeypatch.setenv("PSE_LOG_LEVEL", "chatty")
    assert resolve_log_level() == logging.INFO


def test_info_logs_are_actually_emitted(capfd, monkeypatch):
    """回归：没配 handler 时 info 会被 lastResort 丢弃，[run xxx] 日志不可见。

    用 `capfd`（fd 级捕获）而不是 capsys，且 `force=True` — pytest 的日志插件
    自己会在 root 上加 handler，默认的 “不夺权” 分支会因此跳过安装。
    """
    monkeypatch.setenv("PSE_LOG_LEVEL", "INFO")
    configure_logging(force=True)

    logging.getLogger("pse.test").info("[run abc123def456] 周报已保存")
    logging.getLogger().handlers[0].flush()

    assert "[run abc123def456]" in capfd.readouterr().err


def test_host_handler_is_preserved():
    """默认不夺权：宿主（pytest/uvicorn/被当库导入）已配 handler 时只对齐级别。"""
    root = logging.getLogger()
    host_handler = logging.StreamHandler()
    root.addHandler(host_handler)

    assert configure_logging(level="WARNING") == logging.WARNING

    assert host_handler in root.handlers
    assert root.level == logging.WARNING


def test_noisy_third_party_loggers_are_quieted(monkeypatch):
    monkeypatch.delenv("PSE_LOG_HTTP", raising=False)
    configure_logging(level="DEBUG")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("openai").level == logging.WARNING


def test_line_tag_follows_the_log_format():
    """Dashboard 靠这层映射把 INFO 进度和真正的 stderr 告警分开。"""
    assert line_tag("2026-12-01 10:00:00 INFO    [autogen_pse.orchestrator] 开始") == "[log]"
    assert line_tag("2026-12-01 10:00:00 WARNING [httpx] 重试") == "[warn]"
    assert line_tag("2026-12-01 10:00:00 ERROR   [x] 失败") == "[error]"
    # 不是本框架格式的行（第三方 traceback、裸 print）保持原标签
    assert line_tag("Traceback (most recent call last):") == "[stderr]"


def test_noisy_loggers_can_be_opened_explicitly(monkeypatch):
    monkeypatch.setenv("PSE_LOG_HTTP", "1")
    logging.getLogger("httpx").setLevel(logging.NOTSET)

    configure_logging(level="DEBUG")

    assert logging.getLogger("httpx").level == logging.NOTSET
