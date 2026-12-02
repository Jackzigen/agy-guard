import io
import json
import os
import time

import pytest

import agy_guard
from agy_guard import diagnose, resolve_cid, transcript_age, transcript_path, wait


def _input(text="do it"):
    return {"source": "MODEL", "type": "USER_INPUT", "content": text, "created_at": "2026-12-02T18:00:00+08:00"}


def _planner(content="", tools=None, at="2026-12-02T18:00:05+08:00"):
    return {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": content, "created_at": at,
            "tool_calls": [{"name": t, "arguments": {}} for t in (tools or [])]}


def _generic(step, body="ok", status="DONE"):
    return {"source": "MODEL", "type": "GENERIC", "step_index": step, "status": status,
            "content": f"Created At: x\nCompleted At: y\n{body}"}


def _brain(tmp_path, monkeypatch, cid, rows, full=False):
    """Write a fake conversation under a tmp brain dir; point agy_guard at it."""
    root = tmp_path / "brain"
    d = root / cid / ".system_generated" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    name = "transcript_full.jsonl" if full else "transcript.jsonl"
    with open(d / name, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    monkeypatch.setattr(agy_guard, "BRAIN", str(root))
    return root


# ── diagnose: the shapes seen in real conversations ──

def test_done_last_step_text_only(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "ok1", [_input(), _planner(content="final answer")])
    v = diagnose("ok1")
    assert v.ok and v.text == "final answer" and v.steps == 2


def test_dangling_fewer_fills_than_calls(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "d1", [_input(), _planner(content="running it", tools=["curl", "read_file"]),
                                         _generic(1)])
    v = diagnose("d1")
    assert not v.ok and v.pending_tools == ["read_file"] and "Dangling: read_file" in v.reason


def test_aggregates_repeated_tool_names(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "d2", [_input(), _planner(tools=["read_file"] * 5 + ["run_command"] * 2)])
    assert "Dangling: read_file ×5, run_command ×2" in diagnose("d2").reason


def test_text_plus_tools_all_filled_is_not_done(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "r4", [_input(), _planner(content="Let me check.", tools=["run_command"]),
                                         _generic(1)])
    v = diagnose("r4")
    assert not v.ok and "never took another step" in v.reason and not v.pending_tools


def test_text_only_with_trailing_error_generic_is_done(tmp_path, monkeypatch):
    # a trailing GENERIC error row belongs to an earlier step when the last step has no tool calls
    _brain(tmp_path, monkeypatch, "r4b", [_input(), _planner(tools=["run_command"]), _generic(1),
                                           _planner(content="recovered, here is the answer"),
                                           _generic(1, status="ERROR")])   # trailing error row AFTER the text step
    v = diagnose("r4b")
    assert v.ok and "error status" not in v.reason


def test_tool_error_status_after_last_step(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "e1", [_input(), _planner(tools=["read_file"]), _generic(1, status="ERROR")])
    v = diagnose("e1")
    assert not v.ok and "error status" in v.reason and "Tools: read_file" in v.reason


def test_error_status_not_guessed_from_content(tmp_path, monkeypatch):
    # a README that merely contains the word 'denied' must not be flagged as a denial
    _brain(tmp_path, monkeypatch, "e2", [_input(), _planner(tools=["read_file"]),
                                         _generic(1, body="when a tool call is denied by the sandbox")])
    v = diagnose("e2")
    assert not v.ok and "error status" not in v.reason and "never took another step" in v.reason


def test_empty_handed(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "h1", [_input(), _planner(content="", tools=[])])
    v = diagnose("h1")
    assert not v.ok and "empty-handed" in v.reason


def test_no_planner_response(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "n1", [_input()])
    assert "never took a step" in diagnose("n1").reason


def test_missing_transcript(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_guard, "BRAIN", str(tmp_path))
    assert "may never have started" in diagnose("nope").reason


def test_prefers_transcript_full(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "f1", [_input(), _planner(content="short")])
    _brain(tmp_path, monkeypatch, "f1", [_input(), _planner(content="full version")], full=True)
    assert "full" in transcript_path("f1")
    assert diagnose("f1").text == "full version"


# ── corrupt rows must not void the transcript ──

def test_corrupt_tail_line_keeps_other_rows(tmp_path, monkeypatch):
    root = _brain(tmp_path, monkeypatch, "c1", [_input(), _planner(content="answer")])
    with open(transcript_path("c1"), "a") as f:
        f.write('{"source": "MODEL", "type": "PLANNER_RES')
    v = diagnose("c1")
    assert v.ok and v.corrupt_lines == 1 and "corrupt" in v.reason


def test_all_corrupt_is_reported_as_corrupt(tmp_path, monkeypatch):
    root = _brain(tmp_path, monkeypatch, "c2", [])
    with open(transcript_path("c2"), "w") as f:
        f.write("{not json\n{also not\n")
    v = diagnose("c2")
    assert not v.ok and "every line is corrupt" in v.reason


# ── resolve_cid ──

def test_resolve_cid_short_prefix(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "705fef21-493a", [])
    _brain(tmp_path, monkeypatch, "705abcde-1111", [])
    assert resolve_cid("705fef21") == "705fef21-493a"
    with pytest.raises(SystemExit):
        resolve_cid("705")


# ── wait(): stall clock ──

def test_wait_returns_immediately_when_done(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "w1", [_input(), _planner(content="done!")])
    assert wait("w1", 5, 100, poll=0).ok


def test_wait_stalls_on_old_silence(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "w3", [_input(), _planner(tools=["curl"])])
    old = time.time() - 1000
    os.utime(transcript_path("w3"), (old, old))
    t = time.time()
    v = wait("w3", 5, 100, poll=0)
    assert not v.ok and "Stalled" in v.reason and time.time() - t < 2


def test_wait_since_ignores_pre_existing_silence(tmp_path, monkeypatch):
    # nudge --wait: the transcript is already stale, the clock must start at `since`
    _brain(tmp_path, monkeypatch, "w4", [_input(), _planner(tools=["curl"])])
    old = time.time() - 1000
    os.utime(transcript_path("w4"), (old, old))
    t = time.time()
    v = wait("w4", 0.3, 100, poll=0.05, since=time.time())
    assert "Timed out" in v.reason and "Stalled" not in v.reason


def test_wait_no_transcript_yet_clock_starts_now(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_guard, "BRAIN", str(tmp_path))
    v = wait("never", 0.3, 100, poll=0.05)
    assert "Timed out" in v.reason and "Stalled" not in v.reason


def test_wait_no_transcript_still_honors_stall_limit(tmp_path, monkeypatch):
    # regression: transcript_age used to return -1 for a missing file, making idle<0 and --stall a no-op
    monkeypatch.setattr(agy_guard, "BRAIN", str(tmp_path))
    t = time.time()
    v = wait("never2", 10, 0.2, poll=0.05)
    assert "Stalled" in v.reason and time.time() - t < 5


def test_list_marks_missing_transcript_as_running(tmp_path, monkeypatch, capsys):
    root = _brain(tmp_path, monkeypatch, "bbbbbbbb00000000", [_input(), _planner(content="fine")])
    (root / "aaaaaaaa00000000").mkdir()               # conversation dir, no transcript yet
    monkeypatch.setattr("sys.argv", ["agy-guard", "list"])
    agy_guard.main()
    out = capsys.readouterr().out
    assert "⏳ aaaaaaaa" in out and "idle=    n/a" in out and "✅ bbbbbbbb" in out


def test_wait_detects_completion_mid_poll(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch, "w5", [_input(), _planner(tools=["curl"])])
    orig_sleep = time.sleep

    def fake_sleep(_):
        # the model finishes while we are "sleeping"
        with open(transcript_path("w5"), "a") as f:
            f.write(json.dumps(_planner(content="late answer")) + "\n")
        orig_sleep(0)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    assert wait("w5", 5, 100, poll=1).ok


# ── CLI ──

def test_version_flag_exits_zero(capsys):
    monkey = pytest.MonkeyPatch()
    monkey.setattr("sys.argv", ["agy-guard", "--version"])
    try:
        with pytest.raises(SystemExit) as e:
            agy_guard.main()
    finally:
        monkey.undo()
    assert e.value.code == 0 and "agy-guard 0.1" in capsys.readouterr().out


def test_run_stdout_is_pure_answer(tmp_path, monkeypatch, capsys):
    _brain(tmp_path, monkeypatch, "w2", [_input(), _planner(content="pure answer")])
    monkeypatch.setattr(agy_guard, "launch", lambda p, m, t: "w2")
    monkeypatch.setattr("sys.argv", ["agy-guard", "run", "-", "--poll", "0"])
    monkeypatch.setattr("sys.stdin", io.StringIO("do it"))
    with pytest.raises(SystemExit) as e:
        agy_guard.main()
    out, err = capsys.readouterr()
    assert e.value.code == 0 and out.strip() == "pure answer" and "cid=w2" in err


def test_run_exit_1_on_dangling(tmp_path, monkeypatch, capsys):
    _brain(tmp_path, monkeypatch, "w6", [_input(), _planner(tools=["curl"])])
    monkeypatch.setattr(agy_guard, "launch", lambda p, m, t: "w6")
    monkeypatch.setattr("sys.argv", ["agy-guard", "run", "-", "--timeout", "0"])
    monkeypatch.setattr("sys.stdin", io.StringIO("x"))
    with pytest.raises(SystemExit) as e:
        agy_guard.main()
    assert e.value.code == 1 and "Dangling: curl" in capsys.readouterr().err


def test_wait_since_with_fresh_write_counts_from_write(tmp_path, monkeypatch):
    # nudge, then the model writes a new (still unfinished) step: idle must be measured from that write, not from `since`
    _brain(tmp_path, monkeypatch, "w8", [_input(), _planner(tools=["curl"])])
    old = time.time() - 1000
    os.utime(transcript_path("w8"), (old, old))
    since = time.time() - 50            # nudge was 50s ago
    with open(transcript_path("w8"), "a") as f:
        f.write(json.dumps(_planner(tools=["read_file"])) + "\n")
    v = wait("w8", 0.2, 30, poll=0.05, since=since)
    assert "Stalled" not in v.reason     # fresh write → idle ≈ 0 < 30


def test_check_missing_transcript_is_running_not_stalled(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(agy_guard, "BRAIN", str(tmp_path))
    (tmp_path / "deadbeef00000000").mkdir()   # conversation dir exists, no transcript yet
    monkeypatch.setattr("sys.argv", ["agy-guard", "check", "deadbeef00000000"])
    with pytest.raises(SystemExit) as e:
        agy_guard.main()
    assert e.value.code == 1 and "⏳ running" in capsys.readouterr().out


def test_check_old_dangling_is_stalled(tmp_path, monkeypatch, capsys):
    _brain(tmp_path, monkeypatch, "w7", [_input(), _planner(tools=["curl"])])
    old = time.time() - 1000
    os.utime(transcript_path("w7"), (old, old))
    monkeypatch.setattr("sys.argv", ["agy-guard", "check", "w7"])
    with pytest.raises(SystemExit) as e:
        agy_guard.main()
    assert e.value.code == 1 and "❌ false success" in capsys.readouterr().out
