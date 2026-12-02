#!/usr/bin/env python3
"""
agy-guard: make Antigravity CLI background runs tell the truth.

`agy -p` in headless mode fails silently (upstream issue #794, open since Aug 2026):
exit 0 + status=SUCCESS + no output. This tool reads the transcript and tells you
what actually happened.
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field

BRAIN = os.path.expanduser("~/.gemini/antigravity/brain")
API = os.path.expanduser("~/.gemini/antigravity/bin/agentapi")


# ────────────────────────── data ──────────────────────────

@dataclass
class Verdict:
    ok: bool                    # True = a real final answer was produced
    reason: str                 # human-readable conclusion
    cid: str = ""
    text: str = ""              # model's final answer (set when ok=True)
    steps: int = 0
    pending_tools: list = field(default_factory=list)  # dangling tool-call names
    last_step_at: str = ""
    stalled_secs: int = 0       # seconds since transcript was last written


# ────────────────────────── transcript forensics ──────────────────────────

def _read_jsonl(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except (OSError, json.JSONDecodeError):
        return []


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
    """A GENERIC row that came back as a denial/error is not a healthy fill."""
    s = json.dumps(r, ensure_ascii=False).lower()
    return any(k in s for k in ('"status": "error"', '"status":"error"', "denied", "permission",
                                "rejected", "not allowed"))


def diagnose(cid, rows=None):
    """
    Rules (reverse-engineered from real stalled sessions, not guessed):
      - done:    last PLANNER_RESPONSE has non-empty content and no tool_calls
      - dangling: last PLANNER_RESPONSE has tool_calls but fewer GENERIC rows after it
      - denied:  tool_calls all filled but every fill is an error/denial
      - empty:   no PLANNER_RESPONSE at all
    The official `status` field is always DONE — even for stalled runs. Never trust it.
    """
    rows = rows if rows is not None else read_transcript(cid)
    v = Verdict(ok=False, reason="", cid=cid, steps=len(rows))
    if not rows:
        v.reason = "Transcript missing or empty: agy may never have started. Check Antigravity is running."
        return v

    planners = _planners(rows)
    if not planners:
        v.reason = "No model response at all: request was sent but the model never took a step (auth/quota?)."
        return v

    last = planners[-1]
    v.text = (last.get("content") or "").strip()
    v.last_step_at = last.get("created_at", "")

    pending = _tool_names(last)
    if pending:
        idx = rows.index(last)
        fills = [r for r in rows[idx + 1:] if r.get("type") == "GENERIC"]
        if len(fills) < len(pending):
            v.pending_tools = pending[len(fills):]
            v.reason = (f"Last step issued {len(pending)} tool call(s), only {len(fills)} came back. "
                        f"Dangling: {', '.join(v.pending_tools)}. "
                        "Typical cause: command blocked by sandbox awaiting approval (#794), or a network call hung.")
            return v
        if fills and all(_is_error_result(f) for f in fills):
            v.reason = (f"All {len(fills)} tool call(s) in the last step were denied or errored, "
                        "and the model produced no final text. This is the #794 shape.")
            return v

    if v.text:
        v.ok = True
        v.reason = "Completed normally."
        return v

    v.reason = "Last step had neither text nor tool calls: model ended empty-handed."
    return v


def stall_seconds(cid):
    """Seconds since the transcript was last written — the only reliable 'hung' signal."""
    p = transcript_path(cid)
    try:
        return int(time.time() - os.path.getmtime(p))
    except OSError:
        return -1


# ────────────────────────── launch + guard ──────────────────────────

def _hub_env():
    hubs = sorted(glob.glob(os.path.expanduser("~/.gemini/antigravity/daemon/hub_*.json")),
                  key=os.path.getmtime, reverse=True)
    if not hubs:
        sys.exit("No hub_*.json found: Antigravity isn't running. Open it first.")
    h = json.load(open(hubs[0]))
    e = dict(os.environ)
    e["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{h['httpPort']}"
    e["ANTIGRAVITY_CSRF_TOKEN"] = h["csrfToken"]
    return e


def launch(prompt, model, title):
    """Start a new conversation via agentapi; return the conversation id."""
    r = subprocess.run([API, "new-conversation", f"--model={model}", f"--title={title}", prompt],
                       env=_hub_env(), capture_output=True, text=True, timeout=120)
    try:
        resp = json.loads(r.stdout)
    except json.JSONDecodeError:
        sys.exit(f"agentapi returned non-JSON: {r.stdout[:200]} {r.stderr[:200]}")
    if resp.get("error"):
        sys.exit(f"agentapi error: {resp['error']}")
    return resp["response"]["newConversation"]["conversationId"]


def wait(cid, timeout, stall_limit, poll=5):
    """Poll until truly done / judged hung / timed out. Returns a Verdict."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        rows = read_transcript(cid)
        v = diagnose(cid, rows)
        if v.ok:
            return v
        s = stall_seconds(cid)
        if s >= stall_limit:
            v.stalled_secs = s
            v.reason = f"Stalled: no transcript writes for {s}s. " + v.reason
            return v
        time.sleep(poll)
    v = diagnose(cid)
    v.reason = f"Timed out after {timeout}s. " + v.reason
    return v


# ────────────────────────── CLI ──────────────────────────

def main():
    ap = argparse.ArgumentParser(
        prog="agy-guard",
        description="False-success detector and stall watchdog for Antigravity CLI background runs.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="Launch a task and guard it (wraps agentapi new-conversation)")
    r.add_argument("prompt_file", help="path to a file containing the prompt")
    r.add_argument("--model", default="gemini-4-neon-xhigh")
    r.add_argument("--title", default=None)
    r.add_argument("--timeout", type=int, default=900, help="hard timeout in seconds (default 900)")
    r.add_argument("--stall", type=int, default=120, help="seconds without transcript writes to call it hung (default 120)")
    r.add_argument("--out", default=None, help="write the final answer to this file")

    c = sub.add_parser("check", help="Diagnose an existing conversation")
    c.add_argument("cid", help="conversation id (directory name under brain/)")

    sub.add_parser("list", help="List recent conversations and diagnose each")

    a = sub.add_parser("awake", help="Nudge a stalled conversation with a message")
    a.add_argument("cid")
    a.add_argument("--message", default="Continue. If the previous tool call never returned, skip it and finish the task with a final answer.")

    args = ap.parse_args()

    if args.cmd == "run":
        prompt = open(args.prompt_file, encoding="utf-8").read()
        title = args.title or os.path.basename(args.prompt_file)[:40]
        cid = launch(prompt, args.model, title)
        print(f"[agy-guard] cid={cid} model={args.model}", flush=True)
        t0 = time.time()
        v = wait(cid, args.timeout, args.stall)
        took = int(time.time() - t0)
        if v.ok:
            print(f"[agy-guard] ✅ done in {took}s · {v.steps} steps", file=sys.stderr)
            if args.out:
                open(args.out, "w", encoding="utf-8").write(v.text)
                print(f"[agy-guard] written to {args.out}", file=sys.stderr)
            else:
                print(v.text)
            sys.exit(0)
        print(f"[agy-guard] ❌ {v.reason} ({took}s)", file=sys.stderr)
        print(f"[agy-guard] transcript: {BRAIN}/{v.cid}/.system_generated/logs/", file=sys.stderr)
        print(f"[agy-guard] nudge: agy-guard awake {v.cid}", file=sys.stderr)
        sys.exit(1)

    elif args.cmd == "check":
        v = diagnose(args.cid)
        v.stalled_secs = stall_seconds(args.cid)
        tag = "✅ done" if v.ok else "❌ false success / stalled"
        print(f"{tag} cid={v.cid} steps={v.steps} stalled={v.stalled_secs}s")
        print(f"  {v.reason}")
        if v.ok and v.text:
            print("  ── final answer ──")
            print(v.text[:800])
        sys.exit(0 if v.ok else 1)

    elif args.cmd == "list":
        dirs = sorted(glob.glob(f"{BRAIN}/*/"), key=os.path.getmtime, reverse=True)[:15]
        for d in dirs:
            cid = os.path.basename(d.rstrip("/"))
            if cid.startswith("temp"):
                continue
            v = diagnose(cid)
            s = stall_seconds(cid)
            idle = f"{s}s" if s >= 0 else "n/a"
            flag = "✅" if v.ok else "❌"
            print(f"{flag} {cid[:8]}  steps={v.steps:<3} idle={idle:>7}  {v.reason[:70]}")

    elif args.cmd == "awake":
        r = subprocess.run([API, "send-message", args.cid, args.message],
                           env=_hub_env(), capture_output=True, text=True, timeout=60)
        try:
            ok = bool(json.loads(r.stdout).get("response", {}).get("sendMessage"))
        except json.JSONDecodeError:
            ok = False
        if ok:
            print(f"[agy-guard] message delivered to {args.cid[:8]}. "
                  "Note: if the session is blocked on sandbox approval, the message will NOT get through — "
                  "approve or kill it inside Antigravity.")
        else:
            print(f"[agy-guard] send failed: {(r.stderr or r.stdout)[:200]}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
