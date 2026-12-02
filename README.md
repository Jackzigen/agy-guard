# agy-guard

<img src="docs/hero.png" alt="agy says SUCCESS but produced nothing; agy-guard catches the stall" width="100%">

**Antigravity CLI says it succeeded. It produced nothing.**

```
$ agy -p "refactor this module and run tests" --json-schema schema.json
{"status": "SUCCESS"}          ← exit 0
$ cat output.json
                               ← empty
```

This is upstream issue [#794](https://github.com/google-antigravity/antigravity-cli/issues/794): in headless mode, when a tool call is auto-denied by the sandbox, `agy` still returns **exit 0 + status=SUCCESS + no output**. Opened August 2026. Maintainers said "fixed in 1.1.16". Users reproduced it on 1.1.20, 1.2.7, 1.2.17, 1.4.10, 1.5.3 — three months, five versions, macOS and Windows. No reply since.

The other trap: when a background run hits a command that needs sandbox approval, it **hangs silently**. The transcript stops updating. No error, no notification. You wait 25 minutes and get an empty file.

`agy-guard` reads Antigravity's transcript and tells you the truth:

```
$ agy-guard run task.md --out result.md
[agy-guard] cid=8b496ee9 model=gemini-4-neon-xhigh
[agy-guard] ❌ Stalled: no transcript writes for 127s. Last step issued 7 tool call(s), only 0 came back.
  Dangling: read_file, read_file, read_file, read_file, read_file, run_command, run_command.
  Typical cause: command blocked by sandbox awaiting approval (#794), or a network call hung.
[agy-guard] nudge: agy-guard awake 8b496ee9-...
```

**Exit 1, not a false success.** Which step, which tool, how long it's been stuck — all spelled out.

## How it decides (not guessed)

The rules were reverse-engineered from real stalled sessions. Zero false positives across 15 real conversations:

| Shape | Last step has text | Last step has tool_calls | Verdict |
|---|---|---|---|
| Normal completion | ✓ | none | ✅ |
| Used tools mid-run | ✓ (last step) | earlier, all filled | ✅ |
| **Dangling** | ✗ | yes, fewer fills than calls | ❌ |
| **All denied** | ✗ | yes, all fills are denials | ❌ |
| **Empty shell** | ✗ | none | ❌ |

The official `status` field in the transcript is **always `DONE`** — even for stalled runs. So it's ignored.

## Install

```bash
pip install agy-guard        # Python ≥ 3.9, zero third-party dependencies
```

Requires: Antigravity Desktop running (reads `~/.gemini/antigravity/`), `agy` CLI logged in.

## Usage

### Launch and guard

```bash
agy-guard run prompt.md --out answer.md --timeout 900 --stall 120
```

- `--stall 120`: if the transcript has no new writes for 120 s, call it hung and return immediately
- Exit code: 0 = genuinely done, 1 = false success / stalled (diagnosis on stderr)
- Without `--out`, the answer goes to stdout — pipe-friendly

### Diagnose existing sessions

```bash
agy-guard list                     # last 15 conversations, each marked ✅/❌
agy-guard check 8b496ee9-...       # detail on one conversation
```

### Nudge

```bash
agy-guard awake 8b496ee9-...
```

Sends a message to a stalled session (via `agentapi send-message`). Default text tells it to skip the stuck call and finish.

**Honest note:** if the stall is a sandbox approval (`run_command` dangling), the message **will not get through** — the session is waiting for a human click inside the IDE. `awake` works for "model ended empty-handed" and "network call hung then recovered". For sandbox blocks, the fix is prevention: make sure your task's commands don't need approval, or use `check` to find exactly which session to approve.

## When to use it

- Wiring Antigravity into cron / CI / multi-agent pipelines
- Batch `agy -p` runs — don't flip through transcripts to find the empty ones
- Long-running tasks — know whether it's working or hung

## What it doesn't do

- Doesn't bypass the sandbox (that's `--dangerously-skip-permissions`, use at your own risk)
- Doesn't modify any Antigravity file — read-only on `~/.gemini/antigravity/brain/`
- No guarantee the `agentapi` protocol stays stable (undocumented; built against the Dec 2026 `hub_*.json` + `agentapi` binary)

## License

MIT
