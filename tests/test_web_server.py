"""web_server 的 trace 读取边界 —— `?id=` 不得逃出 outputs/traces。"""

import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

_BASE = Path(__file__).parent.parent
if str(_BASE) not in sys.path:
    sys.path.insert(0, str(_BASE))

import web_server  # noqa: E402

_VALID_ID = "trace_20260101_000000_000_aaaaaaaaaaaa"


@pytest.fixture
def trace_dir(tmp_path, monkeypatch):
    d = tmp_path / "outputs" / "traces"
    d.mkdir(parents=True)
    (d / f"{_VALID_ID}.json").write_text(
        json.dumps({"verdict": "PASS", "started_at": "2026-01-01T00:00:00", "total_cycles": 1}),
        encoding="utf-8",
    )
    # 目录外的敏感 JSON：越界读到的就是它
    (tmp_path / "secret.json").write_text(json.dumps({"token": "hunter2"}), encoding="utf-8")
    (tmp_path / "outputs" / "nested.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(web_server, "TRACE_DIR", d)
    return d


def test_id_reads_the_trace_inside_the_directory(trace_dir):
    data = web_server.list_traces(id=_VALID_ID)
    assert data["verdict"] == "PASS"


@pytest.mark.parametrize(
    "bad_id",
    [
        "../secret",  # 上一级
        "../../secret",  # 逃到项目外
        "/etc/passwd",  # 绝对路径
        "trace/../../secret",  # 藏在中间
        "nested/trace",  # 子目录分隔符
        "..",
        ".",
    ],
)
def test_id_outside_the_directory_is_404(trace_dir, bad_id):
    """回归：原实现直接拼 `TRACE_DIR/{id}.json`，`../../` 可读任意 .json；
    trace 内含完整持仓，越界必须按「不存在」返回 404，而不是读取。"""
    with pytest.raises(HTTPException) as exc:
        web_server.list_traces(id=bad_id)
    assert exc.value.status_code == 404


def test_symlink_out_of_the_directory_is_404(trace_dir, tmp_path):
    """只校验文件名不够：目录内指向外部的符号链接同样会读到别处的文件。"""
    link = trace_dir / "trace_link.json"
    try:
        link.symlink_to(tmp_path / "secret.json")
    except (OSError, NotImplementedError):
        pytest.skip("当前文件系统不支持符号链接")

    with pytest.raises(HTTPException) as exc:
        web_server.list_traces(id="trace_link")
    assert exc.value.status_code == 404
