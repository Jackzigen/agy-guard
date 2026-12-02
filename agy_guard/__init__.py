#!/usr/bin/env python3
"""
agy-guard: 让 Antigravity CLI 的后台派活说真话。

agy -p 在 headless 模式下失败会伪装成成功（官方 issue #794，3 个月未修）：
exit 0 + status=SUCCESS + 空输出。本工具读 transcript 做法医，告诉你真相。
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field

BRAIN = os.path.expanduser("~/.gemini/antigravity/brain")
API = os.path.expanduser("~/.gemini/antigravity/bin/agentapi")


# ────────────────────────── 数据结构 ──────────────────────────

@dataclass
class Verdict:
    ok: bool                    # True = 真的产出了最终回答
    reason: str                 # 人话结论
    cid: str = ""
    text: str = ""              # 模型最终回答（ok=True 时有值）
    steps: int = 0
    pending_tools: list = field(default_factory=list)  # 悬空工具调用名
    last_step_at: str = ""
    stalled_secs: int = 0       # 距 transcript 最后一次写入


# ────────────────────────── transcript 法医 ──────────────────────────

def _read_jsonl(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except (OSError, json.JSONDecodeError):
        return []


def transcript_path(cid):
    """优先 full（content 不截断），没有就退普通版。"""
    base = f"{BRAIN}/{cid}/.system_generated/logs"
    full = f"{base}/transcript_full.jsonl"
    return full if os.path.exists(full) else f"{base}/transcript.jsonl"


def read_transcript(cid):
    return _read_jsonl(transcript_path(cid))


def _planners(rows):
    return [r for r in rows if r.get("type") == "PLANNER_RESPONSE"]


def _tool_names(p):
    return [tc.get("name", "?") for tc in (p.get("tool_calls") or [])]


def diagnose(cid, rows=None):
    """
    判定规则（从真实挂起会话逆向出来的，不是猜的）：
      - 真完成：最后一个 PLANNER_RESPONSE 有非空 content 且没有 tool_calls
      - 悬空：  最后一个 PLANNER_RESPONSE 有 tool_calls，但后续没有足够的 GENERIC 回填
      - 空壳：  连 PLANNER_RESPONSE 都没有
    官方的 status 字段全是 DONE，不能用。
    """
    rows = rows if rows is not None else read_transcript(cid)
    v = Verdict(ok=False, reason="", cid=cid, steps=len(rows))
    if not rows:
        v.reason = "transcript 不存在或为空：agy 可能根本没启动，检查 Antigravity 是否在跑"
        return v

    planners = _planners(rows)
    if not planners:
        v.reason = "没有任何模型回复：请求发出去了但模型一步都没走（多半是鉴权/配额问题）"
        return v

    last = planners[-1]
    v.text = (last.get("content") or "").strip()
    v.last_step_at = last.get("created_at", "")

    # 悬空工具调用：这一步发了 N 个 tool_calls，之后 GENERIC 回填不足 N 个
    pending = _tool_names(last)
    if pending:
        idx = rows.index(last)
        filled = sum(1 for r in rows[idx + 1:] if r.get("type") == "GENERIC")
        if filled < len(pending):
            v.pending_tools = pending[filled:]
            v.reason = (f"最后一步发了 {len(pending)} 个工具调用，只回填 {filled} 个，"
                        f"悬空：{', '.join(v.pending_tools)}。"
                        "典型原因：命令被沙箱拦截等人批准（#794）、或外网请求挂死")
            return v

    if v.text:
        v.ok = True
        v.reason = "正常完成"
        return v

    v.reason = "最后一步没有文字输出也没有工具调用：模型空转结束，什么都没产出"
    return v


def stall_seconds(cid):
    """transcript 文件多久没写入了——判断「挂着」的唯一可靠信号。"""
    p = transcript_path(cid)
    try:
        return int(time.time() - os.path.getmtime(p))
    except OSError:
        return -1


# ────────────────────────── 派活 + 守护 ──────────────────────────

def _hub_env():
    hubs = glob.glob(os.path.expanduser("~/.gemini/antigravity/daemon/hub_*.json"))
    if not hubs:
        sys.exit("找不到 hub_*.json：Antigravity 没在跑，先 open -a Antigravity")
    h = json.load(open(hubs[0]))
    e = dict(os.environ)
    e["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{h['httpPort']}"
    e["ANTIGRAVITY_CSRF_TOKEN"] = h["csrfToken"]
    return e


def launch(prompt, model, title):
    """通过 agentapi 派一个新会话，返回 cid。"""
    r = subprocess.run([API, "new-conversation", f"--model={model}", f"--title={title}", prompt],
                       env=_hub_env(), capture_output=True, text=True, timeout=60)
    try:
        resp = json.loads(r.stdout)
    except json.JSONDecodeError:
        sys.exit(f"agentapi 返回非 JSON：{r.stdout[:200]} {r.stderr[:200]}")
    if resp.get("error"):
        sys.exit(f"agentapi 报错：{resp['error']}")
    return resp["response"]["newConversation"]["conversationId"]


def wait(cid, timeout, stall_limit, poll=5):
    """轮询直到真完成 / 判定挂起 / 超时。返回 Verdict。"""
    t0 = time.time()
    last_n, stable = -1, 0
    while time.time() - t0 < timeout:
        rows = read_transcript(cid)
        v = diagnose(cid, rows)
        if v.ok:
            return v
        # 行数稳定 ≠ 完成（挂起时行数也不变），只用来配合 stall 判定
        if len(rows) == last_n:
            stable += 1
        else:
            stable, last_n = 0, len(rows)
        if stable >= 4 and stall_seconds(cid) >= stall_limit:
            v.stalled_secs = stall_seconds(cid)
            v.reason = f"挂起 {v.stalled_secs}s 无进展。" + v.reason
            return v
        time.sleep(poll)
    v = diagnose(cid)
    v.reason = f"超过 {timeout}s 总超时。" + v.reason
    return v


# ────────────────────────── CLI ──────────────────────────

def main():
    ap = argparse.ArgumentParser(prog="agy-guard",
                                 description="Antigravity CLI 后台派活的假成功检测器 + 挂起救活器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="派活并守护（包住 agentapi new-conversation）")
    r.add_argument("prompt_file", help="prompt 文件路径")
    r.add_argument("--model", default="gemini-4-neon-xhigh")
    r.add_argument("--title", default=None)
    r.add_argument("--timeout", type=int, default=900, help="总超时秒数（默认 900）")
    r.add_argument("--stall", type=int, default=120, help="多久没进展算挂起（默认 120s）")
    r.add_argument("--out", default=None, help="把最终回答写到这个文件")

    c = sub.add_parser("check", help="诊断一个已有会话")
    c.add_argument("cid", help="conversation id（brain/ 下的目录名）")

    sub.add_parser("list", help="列出最近会话并逐个诊断")

    a = sub.add_parser("awake", help="给挂起的会话发消息推一把")
    a.add_argument("cid")
    a.add_argument("--message", default="继续。如果上一步的工具调用没返回，跳过它，用其他方式完成任务并给出最终回答。")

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
            print(f"[agy-guard] ✅ 真完成 {took}s · {v.steps} 步", file=sys.stderr)
            if args.out:
                open(args.out, "w", encoding="utf-8").write(v.text)
                print(f"[agy-guard] 已写入 {args.out}", file=sys.stderr)
            else:
                print(v.text)
            sys.exit(0)
        print(f"[agy-guard] ❌ {v.reason}（{took}s）", file=sys.stderr)
        print(f"[agy-guard] transcript: {BRAIN}/{v.cid}/.system_generated/logs/", file=sys.stderr)
        print(f"[agy-guard] 救活：agy-guard awake {v.cid}", file=sys.stderr)
        sys.exit(1)

    elif args.cmd == "check":
        v = diagnose(args.cid)
        v.stalled_secs = stall_seconds(args.cid)
        tag = "✅ 真完成" if v.ok else "❌ 假成功/挂起"
        print(f"{tag} cid={v.cid} steps={v.steps} stalled={v.stalled_secs}s")
        print(f"  {v.reason}")
        if v.ok and v.text:
            print("  ── 最终回答 ──")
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
            age = f"{s}s" if s >= 0 else "n/a"
            flag = "✅" if v.ok else "❌"
            print(f"{flag} {cid[:8]}  steps={v.steps:<3} idle={age:>7}  {v.reason[:70]}")

    elif args.cmd == "awake":
        r = subprocess.run([API, "send-message", args.cid, args.message],
                           env=_hub_env(), capture_output=True, text=True, timeout=60)
        try:
            ok = bool(json.loads(r.stdout).get("response", {}).get("sendMessage"))
        except json.JSONDecodeError:
            ok = False
        if ok:
            print(f"[agy-guard] 消息已送达 {args.cid[:8]}。注意：若卡在沙箱审批，消息进不去，需到 Antigravity 里手动处理")
        else:
            print(f"[agy-guard] 发送失败：{(r.stderr or r.stdout)[:200]}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
