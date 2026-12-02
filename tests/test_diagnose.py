import json
import os
import time

import pytest

from agy_guard import Verdict, diagnose, stall_seconds, transcript_path, BRAIN


def _tmp_brain(monkeypatch, cid, rows):
    d = f"/tmp/agy_guard_test/{cid}/.system_generated/logs"
    os.makedirs(d, exist_ok=True)
    with open(f"{d}/transcript.jsonl", "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    monkeypatch.setattr("agy_guard.BRAIN", "/tmp/agy_guard_test")


# ── 真实会话的最小复刻（从 ~/.gemini/antigravity/brain 逆向） ──

def _input():
    return {"source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "任务"}


def _planner(content="", tools=None, status="DONE"):
    r = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": status, "content": content,
         "created_at": "2026-12-02T08:00:00Z", "step_index": 1}
    if tools:
        r["tool_calls"] = [{"name": t} for t in tools]
    return r


def _generic(n=1):
    return [{"source": "MODEL", "type": "GENERIC", "status": "DONE", "content": f"ok{i}"} for i in range(n)]


def test_normal_completion(monkeypatch):
    _tmp_brain(monkeypatch, "ok1", [_input(), _planner(content="这是最终回答")])
    v = diagnose("ok1")
    assert v.ok and v.text == "这是最终回答" and v.reason == "正常完成"


def test_tool_then_text_is_ok(monkeypatch):
    # 中间有工具调用但都回填了，最后一步有文字 → 正常
    rows = [_input(), _planner(tools=["read_file"]), *_generic(1), _planner(content="做完了")]
    _tmp_brain(monkeypatch, "ok2", rows)
    assert diagnose("ok2").ok


def test_dangling_tool_calls(monkeypatch):
    # 今天实撞的形态：最后一步 7 个 tool_calls，0 回填
    _tmp_brain(monkeypatch, "bad1", [_input(), _planner(tools=["read_file", "run_command"])])
    v = diagnose("bad1")
    assert not v.ok
    assert v.pending_tools == ["read_file", "run_command"]
    assert "#794" in v.reason


def test_partial_dangling(monkeypatch):
    # 4 个调用只回填 1 个 → 悬空剩下 3 个
    rows = [_input(), _planner(tools=["a", "b", "c", "d"]), *_generic(1)]
    _tmp_brain(monkeypatch, "bad2", rows)
    v = diagnose("bad2")
    assert not v.ok and v.pending_tools == ["b", "c", "d"]


def test_empty_shell(monkeypatch):
    _tmp_brain(monkeypatch, "bad3", [_input()])
    v = diagnose("bad3")
    assert not v.ok and "一步都没走" in v.reason


def test_no_transcript(monkeypatch):
    monkeypatch.setattr("agy_guard.BRAIN", "/tmp/agy_guard_test_nonexistent")
    assert not diagnose("nope").ok


def test_planner_no_text_no_tools(monkeypatch):
    _tmp_brain(monkeypatch, "bad4", [_input(), _planner(content="   ")])
    v = diagnose("bad4")
    assert not v.ok and "空转" in v.reason


def test_status_DONE_is_not_trusted(monkeypatch):
    # 官方 status 全是 DONE，连挂起的也是——判定不能看它
    rows = [_input(), _planner(tools=["x"], status="DONE")]
    _tmp_brain(monkeypatch, "bad5", rows)
    assert not diagnose("bad5").ok


def test_full_transcript_preferred(monkeypatch):
    _tmp_brain(monkeypatch, "f1", [_input(), _planner(content="short")])
    full = transcript_path("f1").replace("transcript.jsonl", "transcript_full.jsonl")
    with open(full, "w") as f:
        f.write(json.dumps(_input()) + "\n")
        f.write(json.dumps(_planner(content="full-version-text")) + "\n")
    assert diagnose("f1").text == "full-version-text"


def test_stall_seconds(monkeypatch):
    _tmp_brain(monkeypatch, "s1", [_input(), _planner(content="x")])
    assert 0 <= stall_seconds("s1") < 5


# ── wait() 状态机 ──

def test_wait_detects_stall(monkeypatch):
    _tmp_brain(monkeypatch, "w1", [_input(), _planner(tools=["curl"])])
    # 把 mtime 拨到 10 分钟前模拟挂起
    p = transcript_path("w1")
    old = time.time() - 600
    os.utime(p, (old, old))
    monkeypatch.setattr("agy_guard.time.sleep", lambda s: None)
    import agy_guard
    v = agy_guard.wait("w1", timeout=30, stall_limit=120, poll=0)
    assert not v.ok and "挂起" in v.reason and v.stalled_secs >= 600


def test_wait_returns_on_ok(monkeypatch):
    _tmp_brain(monkeypatch, "w2", [_input(), _planner(content="done")])
    import agy_guard
    v = agy_guard.wait("w2", timeout=5, stall_limit=120, poll=0)
    assert v.ok


def test_wait_timeout(monkeypatch):
    _tmp_brain(monkeypatch, "w3", [_input(), _planner(tools=["x"])])
    monkeypatch.setattr("agy_guard.time.sleep", lambda s: None)
    import agy_guard
    v = agy_guard.wait("w3", timeout=0, stall_limit=99999, poll=0)
    assert not v.ok and "总超时" in v.reason
