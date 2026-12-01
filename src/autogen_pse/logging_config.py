"""统一日志初始化。

入口（任务脚本 / web_server）调用一次 `configure_logging()`。不配置时 Python
只在 WARNING 以上走 `lastResort`，带 run_id 的 info 日志（运行起止、周报保存）
会被静默丢弃，trace 与日志就无法对上同一次运行。

级别由 `PSE_LOG_LEVEL` 控制（DEBUG / INFO / WARNING / ERROR，大小写不敏感，
默认 INFO）；输出统一到 stderr，格式固定为「时间 级别 [logger 名] 消息」。

默认不覆盖宿主已配置的 handler（pytest、uvicorn、把本包当库导入的进程），
只对齐级别——`force=True` 才无条件换成这里的格式。
"""

import logging
import os
import re
import sys

LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
DEFAULT_LEVEL = logging.INFO

# 与 LOG_FORMAT 配套：Web Dashboard 把子进程 stderr 转成 SSE 时，靠它认出日志行
# 并区分级别（INFO 是正常进度，全标成 [stderr] 会让人以为出了错）。改格式要同步改。
_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} (DEBUG|INFO|WARNING|ERROR|CRITICAL)\b"
)
_LINE_TAGS = {
    "DEBUG": "[debug]",
    "INFO": "[log]",
    "WARNING": "[warn]",
    "ERROR": "[error]",
    "CRITICAL": "[error]",
}

# 第三方 SDK 在 DEBUG 档会逐请求刷屏（httpx 每个请求一行、openai 客户端每次
# 调用一行），会把真正想看的 orchestrator 消息级 debug 埋掉。默认压到 WARNING；
# 需要看 HTTP 细节时设 PSE_LOG_HTTP=1。
_NOISY_LOGGERS = ("httpx", "httpcore", "openai", "urllib3", "multipart")


def resolve_log_level(value: str | None = None) -> int:
    """解析日志级别：显式参数 > `PSE_LOG_LEVEL` > INFO；非法值回落 INFO。"""
    raw = (value if value is not None else os.environ.get("PSE_LOG_LEVEL", "")).strip()
    if not raw:
        return DEFAULT_LEVEL
    level = getattr(logging, raw.upper(), None)
    return level if isinstance(level, int) else DEFAULT_LEVEL


def line_tag(line: str) -> str:
    """一行子进程 stderr 文本对应的展示标签；不符合本框架格式的行记 `[stderr]`。"""
    m = _LINE_RE.match(line)
    return _LINE_TAGS[m.group(1)] if m else "[stderr]"


def _quiet_noisy_loggers() -> None:
    if os.environ.get("PSE_LOG_HTTP", "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def configure_logging(level: str | None = None, *, force: bool = False) -> int:
    """配置 root logger 并返回实际级别。

    默认幂等且不夺权：root 已有 handler（宿主/测试框架配过）时只设置级别，
    保留对方的格式与输出目标；进程内第一次调用（root 无 handler）时安装这里
    的 stderr handler。`force=True` 用于确定要接管输出的入口。
    """
    resolved = resolve_log_level(level)
    root = logging.getLogger()
    if force or not root.handlers:
        logging.basicConfig(
            level=resolved,
            format=LOG_FORMAT,
            datefmt=DATE_FORMAT,
            stream=sys.stderr,
            force=True,
        )
    else:
        root.setLevel(resolved)
    _quiet_noisy_loggers()
    return resolved
