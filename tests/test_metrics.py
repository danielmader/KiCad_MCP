"""Tests for the JSONL metrics adapter."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from kicad_mcp.adapters import metrics  # noqa: E402


def test_metrics_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, "_LOG", tmp_path / "metrics.jsonl")
    metrics.record("cache", kind="board", hit=True, key="a")
    metrics.record("cache", kind="board", hit=False, key="b")

    @metrics.track("demo_tool")
    def demo_tool():
        return 1

    assert demo_tool() == 1
    summary = metrics.summary()
    assert summary["cache_hits"] == 1
    assert summary["cache_misses"] == 1
    assert summary["cache_hit_rate"] == 0.5
    assert summary["tools"]["demo_tool"]["count"] == 1
    assert summary["slowest_tools"][0]["name"] == "demo_tool"


def test_metrics_records_tool_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, "_LOG", tmp_path / "metrics.jsonl")

    @metrics.track("failing_tool")
    def failing_tool():
        raise ValueError("boom")

    try:
        failing_tool()
    except ValueError:
        pass
    lines = (tmp_path / "metrics.jsonl").read_text(encoding="utf-8").splitlines()
    entry = next(item for item in map(metrics.json.loads, lines) if item.get("event") == "tool")
    assert entry["tool"] == "failing_tool"
    assert entry["ok"] is False
    assert entry["error_type"] == "ValueError"
    assert "boom" in entry["error"]


def test_tool_middleware_logs_success_and_error(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setattr(metrics, "_LOG", tmp_path / "metrics.jsonl")
    middleware = metrics.ToolMetricsMiddleware()
    ctx = SimpleNamespace(message=SimpleNamespace(name="demo_tool"))

    async def ok_next(_context):
        return "ok"

    async def bad_next(_context):
        raise RuntimeError("broken")

    assert asyncio.run(middleware.on_call_tool(ctx, ok_next)) == "ok"
    try:
        asyncio.run(middleware.on_call_tool(ctx, bad_next))
    except RuntimeError:
        pass
    entries = [
        metrics.json.loads(line)
        for line in (tmp_path / "metrics.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [entry["ok"] for entry in entries] == [True, False]
    assert entries[1]["error_type"] == "RuntimeError"
    assert entries[0]["source"] == "middleware"
