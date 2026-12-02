import json
import os
import time

import io

import pytest

from agy_guard import Verdict, diagnose, resolve_cid, stall_seconds, transcript_path, BRAIN


def _tmp_brain(monkeypatch, cid, rows):
    d = f"/tmp/agy_guard_test/{cid}/.system_generated/logs"
    os.makedirs(d, exist_ok=True)
    with open(f"{d}/transcript.jsonl", "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    monkeypatch.setattr("agy_guard.BRAIN", "/tmp/agy_guard_test")


# ── minimal replicas of real rows (reverse-engineered from ~/.gemini/antigravity/brain) ──

def _input():
    return {"source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "task"}


def _planner(content="", tools=None, status="DONE"):
    r = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": status, "content": content,
         "created_at": "2026-12-02T08:00:00Z", "step_index": 1}
    if tools:
        r["tool_calls"] = [{"name": t, "args": {}} for t in tools]
    return r


def _generic(n=1, body="ok", status="DONE"):
    return [{"source": "MODEL", "type": "GENERIC", "status": status, "content": f"{body}{i}"} for i in range(n)]


# ── completion shapes ──

def test_normal_completion(monkeypatch):
    _tmp_brain(monkeypatch, "ok1", [_input(), _planner(content="here is the answer")])
    v = diagnose("ok1")
    assert v.ok and v.text == "here is the answer" and v.reason == "Completed normally."


def test_tool_then_text_is_ok(monkeypatch):
    rows = [_input(), _planner(tools=["read_file"]), *_generic(1), _planner(content="all done")]
    _tmp_brain(monkeypatch, "ok2", rows)
    assert diagnose("ok2").ok


def test_denied_then_text_is_ok(monkeypatch):
    # a tool errored, then the model recovered and wrote a final answer → ok
    rows = [_input(), _planner(tools=["run_command"]), *_generic(1, status="ERROR"), _planner(content="did it another way")]
    _tmp_brain(monkeypatch, "ok3", rows)
    assert diagnose("ok3").ok


# ── stalled shapes ──

def test_text_alongside_tools_still_dangling(monkeypatch):
    # model said something AND issued tool calls; no fill → dangling, not ok
    rows = [_input(), _planner(content="let me check", tools=["run_command"])]
    _tmp_brain(monkeypatch, "bad0", rows)
    v = diagnose("bad0")
    assert not v.ok and v.pending_tools == ["run_command"]


def test_dangling_tool_calls(monkeypatch):
    # the exact shape hit today: last step 7 tool_calls, 0 fills
    _tmp_brain(monkeypatch, "bad1", [_input(), _planner(tools=["read_file", "run_command"])])
    v = diagnose("bad1")
    assert not v.ok
    assert v.pending_tools == ["read_file", "run_command"]
    assert "#794" in v.reason


def test_partial_dangling(monkeypatch):
    rows = [_input(), _planner(tools=["a", "b", "c", "d"]), *_generic(1)]
    _tmp_brain(monkeypatch, "bad2", rows)
    v = diagnose("bad2")
    assert not v.ok and v.pending_tools == ["b", "c", "d"]


def test_filled_but_no_next_step_is_wedged(monkeypatch):
    # real shape (cid 68da1239): read_file returned 96 lines, model never moved again
    rows = [_input(), _planner(tools=["read_file"]), *_generic(1, body="Showing lines 1-96 of 96 ...")]
    _tmp_brain(monkeypatch, "bad6", rows)
    v = diagnose("bad6")
    assert not v.ok and "never took another step" in v.reason


def test_file_content_mentioning_denied_is_not_a_denial(monkeypatch):
    # regression: a README containing the word 'denied' was flagged as a denial.
    # content body must never be inspected for keywords.
    body = "# agy-guard\nWhen a tool call is auto-denied by the sandbox, agy still returns exit 0."
    rows = [_input(), _planner(tools=["read_file"]), *_generic(1, body=body),
            _planner(content="review done, looks good")]
    _tmp_brain(monkeypatch, "ok5", rows)
    assert diagnose("ok5").ok


def test_error_status_in_fill_is_flagged(monkeypatch):
    rows = [_input(), _planner(tools=["run_command"]), *_generic(1, status="ERROR")]
    _tmp_brain(monkeypatch, "bad7", rows)
    v = diagnose("bad7")
    assert not v.ok and "error status" in v.reason


def test_empty_shell(monkeypatch):
    _tmp_brain(monkeypatch, "bad3", [_input()])
    v = diagnose("bad3")
    assert not v.ok and "never took a step" in v.reason


def test_no_transcript(monkeypatch):
    monkeypatch.setattr("agy_guard.BRAIN", "/tmp/agy_guard_test_nonexistent")
    assert not diagnose("nope").ok


def test_planner_no_text_no_tools(monkeypatch):
    _tmp_brain(monkeypatch, "bad4", [_input(), _planner(content="   ")])
    v = diagnose("bad4")
    assert not v.ok and "empty-handed" in v.reason


def test_status_DONE_is_not_trusted(monkeypatch):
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


# ── cid resolution ──

def test_resolve_cid_short_prefix(monkeypatch):
    monkeypatch.setattr("agy_guard.BRAIN", "/tmp/agy_guard_resolve")
    os.makedirs("/tmp/agy_guard_resolve/abcdef12-9999-1111", exist_ok=True)
    os.makedirs("/tmp/agy_guard_resolve/temp-xyz", exist_ok=True)
    assert resolve_cid("abcdef12") == "abcdef12-9999-1111"
    assert resolve_cid("abcdef12-9999-1111") == "abcdef12-9999-1111"


def test_resolve_cid_ambiguous_exits(monkeypatch):
    monkeypatch.setattr("agy_guard.BRAIN", "/tmp/agy_guard_resolve2")
    os.makedirs("/tmp/agy_guard_resolve2/aaaa1-x", exist_ok=True)
    os.makedirs("/tmp/agy_guard_resolve2/aaaa1-y", exist_ok=True)
    with pytest.raises(SystemExit):
        resolve_cid("aaaa1")


# ── wait() state machine ──

def test_wait_detects_stall(monkeypatch):
    _tmp_brain(monkeypatch, "w1", [_input(), _planner(tools=["curl"])])
    p = transcript_path("w1")
    old = time.time() - 600
    os.utime(p, (old, old))
    monkeypatch.setattr("agy_guard.time.sleep", lambda s: None)
    import agy_guard
    v = agy_guard.wait("w1", timeout=30, stall_limit=120, poll=0)
    assert not v.ok and "Stalled" in v.reason and v.stalled_secs >= 600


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
    assert not v.ok and "Timed out" in v.reason


def test_wait_does_not_stall_on_fresh_transcript(monkeypatch):
    # wedged shape but transcript is fresh → must NOT be called a stall yet; hits timeout instead
    _tmp_brain(monkeypatch, "w4", [_input(), _planner(tools=["x"]), *_generic(1)])
    monkeypatch.setattr("agy_guard.time.sleep", lambda s: None)
    import agy_guard
    v = agy_guard.wait("w4", timeout=0, stall_limit=99999, poll=0)
    assert "Stalled" not in v.reason


def test_wait_wedged_goes_stale_then_stall(monkeypatch):
    # fresh wedge → after stall_limit of silence it IS a stall
    _tmp_brain(monkeypatch, "w5", [_input(), _planner(tools=["x"]), *_generic(1)])
    p = transcript_path("w5")
    old = time.time() - 300
    os.utime(p, (old, old))
    monkeypatch.setattr("agy_guard.time.sleep", lambda s: None)
    import agy_guard
    v = agy_guard.wait("w5", timeout=30, stall_limit=120, poll=0)
    assert not v.ok and "Stalled" in v.reason and "never took another step" in v.reason


# ── corrupt rows must not void the transcript (R3) ──

def test_corrupt_tail_line_keeps_other_rows(monkeypatch):
    d = "/tmp/agy_guard_test/corrupt1/.system_generated/logs"
    os.makedirs(d, exist_ok=True)
    good = json.dumps(_planner(content="answer")) + "\n"
    with open(f"{d}/transcript.jsonl", "w") as f:
        f.write(json.dumps(_input()) + "\n" + good + '{"source": "MODEL", "type": "PLANNER_RES')
    monkeypatch.setattr("agy_guard.BRAIN", "/tmp/agy_guard_test")
    v = diagnose("corrupt1")
    assert v.ok and v.corrupt_lines == 1 and "corrupt" in v.reason


def test_all_corrupt_is_empty_transcript(monkeypatch):
    d = "/tmp/agy_guard_test/corrupt2/.system_generated/logs"
    os.makedirs(d, exist_ok=True)
    with open(f"{d}/transcript.jsonl", "w") as f:
        f.write("{not json\n{also not\n")
    monkeypatch.setattr("agy_guard.BRAIN", "/tmp/agy_guard_test")
    assert not diagnose("corrupt2").ok


# ── last step has text AND tools, all results returned → NOT done (R4) ──

def test_text_plus_tools_all_filled_is_not_done(monkeypatch):
    rows = [_input(), _planner(content="Let me check the results.", tools=["run_command"]),
            *_generic(1, body="tests passed")]
    _tmp_brain(monkeypatch, "r4", rows)
    v = diagnose("r4")
    assert not v.ok and "never took another step" in v.reason


# ── CLI ──

def test_version_flag_exits_zero(capsys):
    import agy_guard
    monkey = pytest.MonkeyPatch()
    monkey.setattr("sys.argv", ["agy-guard", "--version"])
    try:
        with pytest.raises(SystemExit) as e:
            agy_guard.main()
    finally:
        monkey.undo()
    assert e.value.code == 0
    assert "agy-guard 0.1" in capsys.readouterr().out


def test_run_stdout_is_pure_answer(monkeypatch, capsys):
    # `run -` reads the prompt from stdin; progress goes to stderr so stdout can be piped
    import agy_guard
    _tmp_brain(monkeypatch, "w2", [_input(), _planner(content="pure answer")])
    monkeypatch.setattr(agy_guard, "launch", lambda p, m, t: "w2")
    monkeypatch.setattr("sys.argv", ["agy-guard", "run", "-", "--poll", "0"])
    monkeypatch.setattr("sys.stdin", io.StringIO("do it"))
    with pytest.raises(SystemExit) as e:
        agy_guard.main()
    out, err = capsys.readouterr()
    assert e.value.code == 0
    assert out.strip() == "pure answer"
    assert "[agy-guard]" in err and "cid=w2" in err


def test_run_exit_1_on_dangling(monkeypatch, capsys):
    import agy_guard
    _tmp_brain(monkeypatch, "w6", [_input(), _planner(tools=["curl"])])
    monkeypatch.setattr(agy_guard, "launch", lambda p, m, t: "w6")
    monkeypatch.setattr("sys.argv", ["agy-guard", "run", "-", "--timeout", "0"])
    monkeypatch.setattr("sys.stdin", io.StringIO("x"))
    with pytest.raises(SystemExit) as e:
        agy_guard.main()
    assert e.value.code == 1
    assert "Dangling: curl" in capsys.readouterr().err
