#!/usr/bin/env python3
"""
agy-guard: make Antigravity CLI background runs tell the truth.

`agy -p` in headless mode fails silently (upstream issue #794, open since Aug 2026):
exit 0 + status=SUCCESS + empty output. agy-guard reads the conversation transcript
instead of trusting the exit code, and tells you whether the model actually finished,
is still running, or is wedged on a tool call that never came back.

Zero third-party dependencies. Reads ~/.gemini/antigravity/brain/<cid>/.system_generated/logs/.
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field

__version__ = "0.1.0"

BRAIN = os.path.expanduser("~/.gemini/antigravity/brain")
API = os.path.expanduser("~/.gemini/antigravity/bin/agentapi")
RUNNING_GRACE = 120  # a non-finished conversation silent for less than this is "running", not "stalled"
DEFAULT_STALL = 300  # reasoning models can sit >3 min on a big tool result (neon-xhigh measured 210 s+)


# ────────────────────────── data ──────────────────────────

@dataclass
class Verdict:
    ok: bool                    # True = a real final answer was produced
    reason: str                 # human-readable conclusion
    cid: str = ""
    text: str = ""              # model's final answer (filled by diagnose(); ok=True means nothing needs attention)
    steps: int = 0
    pending_tools: list = field(default_factory=list)  # dangling tool-call names
    last_step_at: str = ""
    stalled_secs: int = 0       # seconds since transcript was last written
    corrupt_lines: int = 0      # jsonl rows that failed to parse


# ────────────────────────── transcript forensics ──────────────────────────

def _read_jsonl(path):
    """Parse a jsonl file row by row. A half-written or corrupt line must not
    void the rest of the transcript — a crash mid-write is exactly the situation
    this tool exists to diagnose."""
    rows, bad = [], 0
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    bad += 1
    except OSError:
        return [], 0
    return rows, bad


def transcript_path(cid):
    """Prefer transcript_full (untruncated content); fall back to the regular one."""
    base = f"{BRAIN}/{cid}/.system_generated/logs"
    full = f"{base}/transcript_full.jsonl"
    return full if os.path.exists(full) else f"{base}/transcript.jsonl"


def read_transcript(cid):
    return _read_jsonl(transcript_path(cid))


def _planners(rows):
    return [r for r in rows if r.get("type") == "PLANNER_RESPONSE"]


def _tool_names(p):
    return [tc.get("name", "?") for tc in (p.get("tool_calls") or [])]


def _is_error_result(r):
    """A GENERIC row whose status is not a healthy completion is not a fill to count on.
    Only the structured status field is inspected; free-text matching produced a real
    false positive (a README containing the word 'denied' was flagged as a denial)."""
    return str(r.get("status", "")).upper() not in ("", "DONE", "OK", "SUCCESS")


def _summarize_tools(names):
    """['read_file','read_file','run_command'] → 'read_file ×2, run_command'"""
    c = Counter(names)
    return ", ".join(f"{n} ×{k}" if k > 1 else n for n, k in c.items())


def diagnose(cid, rows=None, bad=0):
    """
    Rules, in the order they are checked (reverse-engineered from real sessions, not guessed):
      1. no rows          → empty: transcript missing, or every line corrupt
      2. no PLANNER_RESPONSE → empty shell: model never took a step
      3. last step has no tool calls
           text           → done
           no text        → empty-handed
      4. tool calls, fewer results than calls → dangling: a tool never returned
      5. tool calls, all returned, one with an error status → tool errored
      6. tool calls, all returned OK, no later step → wedged: model stopped after seeing the results
    A last step that has text *and* tool_calls is never "done": the text is usually
    "let me check…" and the tool results are the end of the story — a half-finished run.
    The official `status` field reads DONE even for stalled runs. Never trust it.
    """
    if rows is None:
        rows, bad = _read_jsonl(transcript_path(cid))
    v = Verdict(ok=False, reason="", cid=cid, steps=len(rows), corrupt_lines=bad)
    tail = f" ({bad} corrupt line(s) skipped in the transcript)" if bad else ""
    if not rows:
        v.reason = ("Transcript exists but every line is corrupt: Antigravity crashed mid-write."
                    if bad else "Transcript missing or empty: agy may never have started. Check Antigravity is running.")
        return v

    planners = _planners(rows)
    if not planners:
        v.reason = "No model response at all: request was sent but the model never took a step (auth/quota?)" + tail
        return v

    last_idx = max(i for i, r in enumerate(rows) if r.get("type") == "PLANNER_RESPONSE")
    last = rows[last_idx]
    v.text = (last.get("content") or "").strip()
    v.last_step_at = last.get("created_at", "")

    pending = _tool_names(last)
    fills = [r for r in rows[last_idx + 1:] if r.get("type") == "GENERIC"]
    n = len(pending)
    if not n:
        # No tool calls on the last step: trailing GENERIC rows (if any) belong to earlier steps.
        if v.text:
            v.ok = True
            v.reason = "Completed normally." + tail
        else:
            v.reason = "Last step had neither text nor tool calls: model ended empty-handed." + tail
        return v

    if len(fills) < n:
        v.pending_tools = pending[len(fills):]
        v.reason = (f"Last step issued {n} tool call{'s' if n != 1 else ''}, {len(fills)} returned. "
                    f"Dangling: {_summarize_tools(v.pending_tools)}. "
                    "Typical causes: command blocked by sandbox awaiting approval (#794), "
                    "path outside the session workspace, or a network call hung." + tail)
        return v
    if any(_is_error_result(f) for f in fills):
        # all calls returned, at least one with an error status: nothing is pending
        v.reason = f"Tool result(s) after the last step carry an error status. Tools: {_summarize_tools(pending)}." + tail
        return v
    v.reason = (f"Tool result(s) for {_summarize_tools(pending)} came back, but the model never took another step "
                "after receiving them. The run is wedged mid-task." + tail)
    return v


def resolve_cid(prefix):
    """Accept a short id prefix and expand it to the full directory name."""
    if os.path.isdir(f"{BRAIN}/{prefix}"):
        return prefix
    hits = [d for d in glob.glob(f"{BRAIN}/{prefix}*/")
            if not os.path.basename(d.rstrip("/")).startswith("temp")]
    if len(hits) == 1:
        return os.path.basename(hits[0].rstrip("/"))
    sys.exit(f"cid prefix {prefix!r} matched {len(hits)} conversations; be more specific." if hits
             else f"No conversation under {BRAIN} starts with {prefix!r}.")


def transcript_age(cid):
    """Seconds since the transcript file was last written. None if there is no transcript yet
    (the conversation exists but the model has not written anything — measured from now)."""
    try:
        return int(time.time() - os.path.getmtime(transcript_path(cid)))
    except OSError:
        return None


# ────────────────────────── agentapi ──────────────────────────

def _hub_env():
    """Newest hub_*.json first: with several Antigravity windows the stale one
    points at a dead port. Never print the returned env — it carries the csrf token."""
    hubs = sorted(glob.glob(os.path.expanduser("~/.gemini/antigravity/daemon/hub_*.json")),
                  key=os.path.getmtime, reverse=True)
    if not hubs:
        sys.exit("No hub_*.json found: Antigravity isn't running. Open it first.")
    with open(hubs[0], encoding="utf-8") as f:
        h = json.load(f)
    e = dict(os.environ)
    e["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{h['httpPort']}"
    e["ANTIGRAVITY_CSRF_TOKEN"] = h["csrfToken"]
    return e


def _scrub(text, env):
    """Strip the csrf token from anything we are about to print."""
    tok = env.get("ANTIGRAVITY_CSRF_TOKEN", "")
    return text.replace(tok, "***") if tok else text


def _agentapi(args, env, timeout=120):
    try:
        r = subprocess.run([API, *args], env=env, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        sys.exit(f"agentapi not found at {API}: install Antigravity Desktop first.")
    except subprocess.TimeoutExpired:
        sys.exit(f"agentapi {args[0]} timed out after {timeout}s.")
    try:
        resp = json.loads(r.stdout)
    except json.JSONDecodeError:
        sys.exit("agentapi returned non-JSON: " + _scrub(f"{r.stdout[:200]} {r.stderr[:200]}", env))
    if resp.get("error"):
        sys.exit("agentapi error: " + _scrub(str(resp["error"]), env))
    return resp


def launch(prompt, model, title):
    """Start a new conversation via agentapi; return the conversation id."""
    resp = _agentapi(["new-conversation", f"--model={model}", f"--title={title}", "--", prompt], _hub_env())
    cid = (resp.get("response") or {}).get("newConversation", {}).get("conversationId")
    if not cid:
        sys.exit("agentapi created the conversation but returned no conversationId: "
                 + json.dumps(resp)[:300])
    return cid


def wait(cid, timeout, stall_limit, poll=5, since=None):
    """Poll until truly done / judged hung / timed out. Returns a Verdict.

    Stall is measured from the transcript's own mtime, so a conversation that has been
    silent for an hour *before* we started watching is judged immediately. Pass `since`
    (a timestamp) to ignore silence older than that moment — `nudge --wait` does, because
    the conversation is by definition already stale when the nudge is sent."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = diagnose(cid)
        if v.ok:
            return v
        age = transcript_age(cid)
        if age is None:
            idle = int(time.time() - t0)                 # never wrote a transcript → clock starts now
        elif since is not None and age > time.time() - since:
            idle = int(time.time() - since)              # last write predates the nudge → clock starts at `since`
        else:
            idle = age                                   # normal: since the last transcript write
        if idle >= stall_limit:
            v.stalled_secs = idle
            v.reason = f"Stalled: no transcript writes for {idle}s. " + v.reason
            return v
        time.sleep(poll)
    v = diagnose(cid)
    if v.ok:
        return v
    v.reason = f"Timed out after {timeout}s. " + v.reason
    return v


# ────────────────────────── CLI ──────────────────────────

DEFAULT_NUDGE = ("Continue. If the previous tool call never returned, skip it and finish "
                 "the task with a final answer.")


def _print_failure(v, took=None):
    t = f" ({took}s)" if took is not None else ""
    print(f"[agy-guard] ❌ {v.reason}{t}", file=sys.stderr)
    print(f"[agy-guard] transcript: {BRAIN}/{v.cid}/.system_generated/logs/", file=sys.stderr)
    if v.pending_tools:
        print("[agy-guard] the conversation is still open inside Antigravity. "
              "Open it and approve or cancel the pending tool call — agy-guard does not kill it.",
              file=sys.stderr)
    print(f"[agy-guard] nudge (only helps when nothing is awaiting approval): "
          f"agy-guard nudge {v.cid[:8]}", file=sys.stderr)


def main():
    # emoji in output must not explode on a non-UTF-8 pipe (Windows CI); fail-safe, 3.9-compatible
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(
        prog="agy-guard",
        description="False-success detector and stall watchdog for Antigravity CLI background runs.")
    ap.add_argument("--version", action="version", version=f"agy-guard {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="Launch a task and guard it (wraps agentapi new-conversation)")
    r.add_argument("prompt_file", help="path to a file containing the prompt (use - for stdin)")
    r.add_argument("--model", default="gemini-4-neon-xhigh", help="model id known to your Antigravity account")
    r.add_argument("--title", default=None)
    r.add_argument("--timeout", type=int, default=900, help="hard timeout in seconds (default 900)")
    r.add_argument("--stall", type=int, default=DEFAULT_STALL,
                   help="seconds without a transcript write to call it hung (default 300). "
                        "Reasoning models can sit 3+ min on a big tool result; keep this above "
                        "your longest single command")
    r.add_argument("--out", default=None, help="write the final answer to this file")
    r.add_argument("--poll", type=int, default=5, help="seconds between transcript checks")

    c = sub.add_parser("check", help="Diagnose an existing conversation")
    c.add_argument("cid", help="conversation id or an unambiguous prefix")

    sub.add_parser("list", help="List recent conversations and diagnose each")

    a = sub.add_parser("nudge", aliases=["awake"], help="Send a message into a stalled conversation")
    a.add_argument("cid", help="conversation id or prefix")
    a.add_argument("--message", default=DEFAULT_NUDGE,
                   help="text to send (default asks the model to skip the stuck call and finish)")
    a.add_argument("--wait", type=int, default=0,
                   help="after sending, wait up to N seconds for a final answer")

    args = ap.parse_args()

    if args.cmd == "run":
        try:
            prompt = sys.stdin.read() if args.prompt_file == "-" else open(args.prompt_file, encoding="utf-8").read()
        except OSError as e:
            sys.exit(f"cannot read prompt file: {e}")
        if not prompt.strip():
            sys.exit("prompt is empty")
        title = args.title or (os.path.basename(args.prompt_file)[:40] if args.prompt_file != "-" else "agy-guard")
        cid = launch(prompt, args.model, title)
        print(f"[agy-guard] cid={cid} model={args.model}", file=sys.stderr, flush=True)
        t0 = time.time()
        v = wait(cid, args.timeout, args.stall, args.poll)
        took = int(time.time() - t0)
        if v.ok:
            print(f"[agy-guard] ✅ done in {took}s · {v.steps} steps", file=sys.stderr)
            if args.out:
                with open(args.out, "w", encoding="utf-8") as f:
                    f.write(v.text)
                print(f"[agy-guard] written to {args.out}", file=sys.stderr)
            else:
                print(v.text)
            sys.exit(0)
        _print_failure(v, took)
        sys.exit(1)

    elif args.cmd == "check":
        cid = resolve_cid(args.cid)
        v = diagnose(cid)
        age = transcript_age(cid)
        if v.ok:
            tag = "✅ done"
        elif age is None:
            tag = "⏳ running (no transcript yet; re-check in a moment)"
        elif age < RUNNING_GRACE:
            tag = f"⏳ running (idle {age}s < {RUNNING_GRACE}s grace; re-check later)"
        else:
            tag = "❌ false success / stalled"
        print(f"{tag} cid={cid} steps={v.steps} idle={'n/a' if age is None else f'{age}s'}")
        print(f"  {v.reason}")
        if v.ok and v.text:
            print("  ── final answer ──")
            print(v.text[:800])
        sys.exit(0 if v.ok else 1)

    elif args.cmd == "list":
        dirs = sorted(glob.glob(f"{BRAIN}/*/"), key=os.path.getmtime, reverse=True)
        shown = 0
        for d in dirs:
            cid = os.path.basename(d.rstrip("/"))
            if cid.startswith("temp"):
                continue
            v = diagnose(cid)
            age = transcript_age(cid)
            idle = f"{age}s" if age is not None else "n/a"
            flag = "✅" if v.ok else ("⏳" if age is None or age < RUNNING_GRACE else "❌")
            reason = v.reason[:70] + ("…" if len(v.reason) > 70 else "")
            print(f"{flag} {cid[:8]}  steps={v.steps:<3} idle={idle:>7}  {reason}")
            shown += 1
            if shown >= 15:
                break

    elif args.cmd in ("nudge", "awake"):
        cid = resolve_cid(args.cid)
        env = _hub_env()
        _agentapi(["send-message", cid, args.message], env, timeout=60)
        print(f"[agy-guard] message delivered to {cid[:8]}.", file=sys.stderr)
        if args.wait:
            v = wait(cid, args.wait, args.wait, 5, since=time.time())
            if v.ok:
                print(f"[agy-guard] ✅ recovered · {v.steps} steps", file=sys.stderr)
                print(v.text)
                sys.exit(0)
            print(f"[agy-guard] ❌ still not done. {v.reason}", file=sys.stderr)
            sys.exit(1)
        print("[agy-guard] note: if the session is blocked on sandbox approval, the message will NOT get "
              "through — approve or cancel it inside Antigravity.", file=sys.stderr)


if __name__ == "__main__":
    main()
