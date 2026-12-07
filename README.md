# agy-guard

**Antigravity CLI says `SUCCESS`. It produced nothing. This catches that.**

[![CI](https://github.com/Jackzigen/agy-guard/actions/workflows/tests.yml/badge.svg)](https://github.com/Jackzigen/agy-guard/actions/workflows/tests.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![Zero deps](https://img.shields.io/badge/dependencies-0-brightgreen)](agy_guard/__init__.py)
[![MIT](https://img.shields.io/badge/license-MIT-lightgrey)](LICENSE)

<img src="docs/hero.png" alt="agy reports SUCCESS with empty output; agy-guard reads the transcript and reports the dangling tool call" width="100%">

> Unofficial community workaround. Not affiliated with Google.

[English](README.md) | [简体中文](README.zh-CN.md)

`agy -p` in headless mode can fail silently: **exit 0, `status: SUCCESS`, no output**.
Upstream issue [#794](https://github.com/google-antigravity/antigravity-cli/issues/794) has been open since Aug 2026 —
reproduced on 1.1.20 → 1.5.3 across macOS and Windows.

agy-guard does not trust the exit code. It reads the conversation transcript under
`~/.gemini/antigravity/brain/` and answers one question: **did the model actually finish?**

```console
$ agy-guard run task.md --out SUMMARY.md
[agy-guard] cid=8b496ee9-36d2-4a4a-ba5b-13a844f4777c model=gemini-4-neon-xhigh
[agy-guard] ❌ Stalled: no transcript writes for 305s. Last step issued 7 tool calls, 0 returned.
    Dangling: read_file ×5, run_command ×2. Typical causes: command blocked by sandbox
    awaiting approval (#794), path outside the session workspace, or a network call hung. (318s)
[agy-guard] transcript: ~/.gemini/antigravity/brain/8b496ee9-36d2-4a4a-ba5b-13a844f4777c/.system_generated/logs/
[agy-guard] the conversation is still open inside Antigravity. Open it and approve or cancel
    the pending tool call — agy-guard does not kill it.
[agy-guard] nudge (only helps when nothing is awaiting approval): agy-guard nudge 8b496ee9
$ echo $?
1
```

Zero third-party dependencies. Single module. Works with any Antigravity Desktop install that ships `agentapi`.

## Install

```console
$ pipx install agy-guard-cli          # recommended (PEP 668 blocks bare pip on Homebrew Python)
$ agy-guard --version
agy-guard 0.1.0
```

Or straight from GitHub: `pipx install git+https://github.com/Jackzigen/agy-guard.git`

Requires **Antigravity Desktop running** (agy-guard talks to its local `agentapi` and reads its transcripts).
Tested on macOS; the paths are Unix-style. Windows reports of #794 exist, but this tool is untested there.

> The PyPI package `agy-guard` (no `-cli`) is an unrelated project. This one is `agy-guard-cli`.

## 30-second check, zero risk

Already have Antigravity? See how many of your past background runs silently died:

```console
$ agy-guard list
✅ 68da1239  steps=4   idle=   219s  Completed normally.
✅ c461d676  steps=2   idle=   388s  Completed normally.
❌ 8b496ee9  steps=9   idle=  1303s  Last step issued 7 tool calls, 0 returned. Dangling: read_file ×5, run_command ×2. Typical…
⏳ 7c7d474f  steps=17  idle=    12s  Last step issued 3 tool calls, 2 returned. Dangling: read_file…
```

✅ finished · ❌ stalled (silent longer than 120 s) · ⏳ still moving — re-check later.
`list` and `check` are read-only.

## How detection works

Each conversation is a `transcript.jsonl`. agy-guard looks at the **last** `PLANNER_RESPONSE` and the rows after it. Rules are checked in this order; the first match wins:

| # | Condition | Verdict |
|---|---|---|
| 1 | no readable rows (transcript missing, or every line corrupt) | ❌ empty |
| 2 | no `PLANNER_RESPONSE` at all | ❌ empty shell — model never took a step |
| 3 | last step has **no tool calls**, has text | ✅ done |
| 3 | last step has **no tool calls**, no text | ❌ empty-handed |
| 4 | last step has tool calls, **fewer** tool results than calls after it | ❌ dangling — a tool never returned |
| 5 | last step has tool calls, all returned, a result carries an error status | ❌ tool errored |
| 6 | last step has tool calls, all returned OK, no later model step | ❌ wedged — model stopped after seeing the results |

A last step that has text **and** tool calls is never "done": the text is usually "let me check…" and the tool results are the end of the story — a half-finished run.

Two things it refuses to do:

- **Trust `status`.** The transcript reports `DONE` on every stalled run seen so far.
- **Read tool-result text for clues.** An early version grepped for "denied" and flagged a README that merely mentioned the word. Structure only.

The rules were reverse-engineered from real conversations (finished and stalled), not from documentation.
The unit tests replay those shapes: 27 cases in `tests/test_diagnose.py`.

## Usage

```
agy-guard run <prompt-file|-> [--model M] [--timeout 900] [--stall 300] [--out FILE] [--poll 5]
agy-guard check <cid>            # diagnose one conversation (id or unique prefix)
agy-guard list                   # 15 most recent conversations
agy-guard nudge <cid> [--message MSG] [--wait N]     # alias: awake
```

| Flag | Default | Meaning |
|---|---|---|
| `--model` | `gemini-4-neon-xhigh` | any model id your Antigravity account can use; override if yours differs |
| `--timeout` | 900 s | hard ceiling; then `Timed out`, exit 1 |
| `--stall` | 300 s | no transcript write for this long → `Stalled`, exit 1. Reasoning models can sit 3+ min on a big tool result (neon-xhigh measured at 210 s); keep it above your longest single command |
| `--out` | stdout | final answer goes to stdout unless `--out` is given; progress always goes to stderr, so stdout is pipeable |
| exit code | | `0` real answer · `1` stalled / wedged / timed out |

`run` launches via `agentapi new-conversation` and then polls the transcript — never the exit code.
It does **not** forward arbitrary `agy` flags; the prompt is the whole message.

### Nudge

`nudge` sends a message into the stalled conversation (`agentapi send-message`, bundled with Antigravity Desktop).
Default text: *"Continue. If the previous tool call never returned, skip it and finish the task with a final answer."*

Honest limits: if the session is **blocked on a sandbox approval, the message will not get through** — open it in
Antigravity and approve or cancel. Nudge helps for the "wedged after a tool result" shape, not the "waiting for approval" shape.

## What it does not do

- Kill the stalled conversation. `agentapi` has no such command; it stays open until you close it in Antigravity.
- Work without Antigravity Desktop. There is no headless server to talk to.
- Run in a standard CI runner. It needs the Desktop app's local daemon and transcripts — think local cron,
  self-hosted desktop runners, or multi-agent pipelines on your own machine.

## Development

```console
$ python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'   # quote the extras: zsh globs [dev]
$ .venv/bin/pytest tests/ -q                                   # 27 passed
```

The tests replay transcript shapes captured from real conversations — finished, dangling,
wedged-after-fill, corrupt tail — none of them guess.

Built against Antigravity Desktop with `agentapi` (Dec 2026). If the transcript format changes upstream,
`tests/test_diagnose.py` is where a fix lands first — PRs welcome.

## Related tools

- [agy-doctor](https://github.com/Jackzigen/agy-doctor) — Antigravity/Gemini **access** failures (exit-region blocks, IP misjudgment, proxy gaps, account locks): read-only diagnosis skill with a zero-dependency probe. agy-guard watches your sessions; agy-doctor explains why you can't start one.
- [agy-relay](https://github.com/Jackzigen/agy-relay) — quota **failover**: when Antigravity hits its cap, relay the session to the official `agy` API-key mode (burning your idle monthly credits) or Jules with a deterministic context pack. agy-guard tells you the session is stuck; agy-relay moves the work somewhere with quota.

MIT
