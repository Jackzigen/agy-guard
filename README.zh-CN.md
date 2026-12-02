# agy-guard

**Antigravity CLI 报了 `SUCCESS`，却什么也没产出。这个工具专抓这种情况。**

[![CI](https://github.com/Jackzigen/agy-guard/actions/workflows/tests.yml/badge.svg)](https://github.com/Jackzigen/agy-guard/actions/workflows/tests.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![Zero deps](https://img.shields.io/badge/dependencies-0-brightgreen)](agy_guard/__init__.py)
[![MIT](https://img.shields.io/badge/license-MIT-lightgrey)](LICENSE)

<img src="docs/hero.png" alt="agy 报 SUCCESS 但输出为空；agy-guard 读取会话记录并报出悬空（dangling）的工具调用" width="100%">

> 非官方社区临时方案，与 Google 无关。

[English](README.md) | 简体中文

无头模式下的 `agy -p` 可能静默失败：**exit 0、`status: SUCCESS`，却没有任何输出**。上游 issue [#794](https://github.com/google-antigravity/antigravity-cli/issues/794) 自 2026 年 8 月起一直未关闭——在 macOS 和 Windows 的 1.1.20 → 1.5.3 版本上均可复现。

agy-guard 不信 exit code。它直接读取 `~/.gemini/antigravity/brain/` 下的会话记录，只回答一个问题：**模型到底跑完了没有？**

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

零第三方依赖，单模块实现。只要安装的 Antigravity Desktop 自带 `agentapi` 就能用。

## 安装

```console
$ pipx install agy-guard-cli          # 推荐（Homebrew Python 因 PEP 668 禁止直接运行 pip）
$ agy-guard --version
agy-guard 0.1.0
```

也可以直接从 GitHub 安装：`pipx install git+https://github.com/Jackzigen/agy-guard.git`

需要**先运行 Antigravity Desktop**（agy-guard 通过其本地 `agentapi` 通信，并读取它的会话记录）。已在 macOS 上测试，路径为 Unix 风格。Windows 上也有 #794 的报告，但本工具尚未在 Windows 上测试。

> PyPI 上的 `agy-guard`（不带 `-cli`）是另一个无关项目。本工具的包名是 `agy-guard-cli`。

## 30 秒零风险自检

已经装了 Antigravity？看看过去那些后台任务里，有多少悄悄挂了：

```console
$ agy-guard list
✅ 68da1239  steps=4   idle=   219s  Completed normally.
✅ c461d676  steps=2   idle=   388s  Completed normally.
❌ 8b496ee9  steps=9   idle=  1303s  Last step issued 7 tool calls, 0 returned. Dangling: read_file ×5, run_command ×2. Typical…
⏳ 7c7d474f  steps=17  idle=    12s  Last step issued 3 tool calls, 2 returned. Dangling: read_file…
```

✅ 完成 · ❌ 挂起（静默超过 120 s） · ⏳ 仍在运行——稍后再查。
`list` 和 `check` 都是只读操作。

## 检测原理

每个会话对应一个 `transcript.jsonl`。agy-guard 只看**最后一条** `PLANNER_RESPONSE` 以及它之后的记录。规则按下列顺序依次检查，命中第一条即定论：

| 序号 | 条件 | 判定 |
|---|---|---|
| 1 | 没有可读行（会话记录缺失，或每一行都已损坏） | ❌ 空 |
| 2 | 根本没有 `PLANNER_RESPONSE` | ❌ 空壳——模型一步都没走 |
| 3 | 最后一步**没有工具调用**，有文本 | ✅ 完成 |
| 3 | 最后一步**没有工具调用**，也没有文本 | ❌ 空手而归 |
| 4 | 最后一步有工具调用，其后的工具返回数**少于**调用数 | ❌ 悬空（dangling）——有工具一直没返回 |
| 5 | 最后一步有工具调用，全部返回，但其中有结果带错误状态 | ❌ 工具报错 |
| 6 | 最后一步有工具调用，全部正常返回，但后面没有新的模型步骤 | ❌ 卡死（wedged）——模型拿到结果后停住了 |

最后一步如果**既有文本又有工具调用**，绝不算“完成”：那段文本通常只是“我先查一下……”之类的过程说明，而工具返回就是整个会话的终点——明显只跑了一半。

有两件事它坚决不做：

- **不信 `status`。** 目前见过的每一次挂起，会话记录里都报 `DONE`。
- **不读工具返回文本找线索。** 早期版本曾 grep 过“denied”，结果把一篇只是提到这个词的 README 给误判了。现在只看结构。

这些规则是从真实会话（正常完成的和挂起的）里逆向总结出来的，不是照着文档写的。单元测试直接回放这些形态：`tests/test_diagnose.py` 中共 27 个用例。

## 用法

```
agy-guard run <prompt-file|-> [--model M] [--timeout 900] [--stall 300] [--out FILE] [--poll 5]
agy-guard check <cid>            # diagnose one conversation (id or unique prefix)
agy-guard list                   # 15 most recent conversations
agy-guard nudge <cid> [--message MSG] [--wait N]     # alias: awake
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--model` | `gemini-4-neon-xhigh` | 你的 Antigravity 账号可用的任意模型 ID；如默认模型不同可自行覆盖 |
| `--timeout` | 900 s | 硬性上限；超时后报 `Timed out`，exit code 为 1 |
| `--stall` | 300 s | 超过这段时间没有写入会话记录即报 `Stalled`，exit code 为 1。推理模型面对大型工具结果时可能沉默 3 分钟以上（实测 neon-xhigh 到过 210 s）；该值要高于你耗时最长的单条命令 |
| `--out` | stdout | 未指定 `--out` 时，最终答复输出到 stdout；进度始终走 stderr，因此 stdout 可直接接管道 |
| exit code | | `0` 拿到真正答复 · `1` 挂起 / 卡死（wedged） / 超时 |

`run` 通过 `agentapi new-conversation` 启动会话，之后轮询会话记录——绝不看 exit code。它**不会**透传任意 `agy` 参数，传入的提示词就是整条消息。

### 催一下（nudge）

`nudge` 会向挂起的会话发送一条消息（调用 Antigravity Desktop 自带的 `agentapi send-message`）。默认消息为：*“继续。如果上一个工具调用一直没有返回，请跳过它，直接给出最终答复来完成任务。”*

如实说明局限：如果会话**卡在沙箱审批上，这条消息送不进去**——请打开 Antigravity 手动批准或取消。`nudge` 只对“拿到工具结果后卡死（wedged）”这一类有效，对“等待审批”这一类没用。

## 它不做什么

- 不会杀掉挂起的会话。`agentapi` 没有这个命令；会话会一直开着，直到你在 Antigravity 里关掉它。
- 脱离 Antigravity Desktop 无法运行。没有无头服务端可连。
- 不能跑在标准 CI runner 里。它依赖桌面客户端的本地守护进程和会话记录——适用场景是本机 cron、自托管桌面 runner，或者你电脑上的多 Agent 流水线。

## 开发

```console
$ python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'   # quote the extras: zsh globs [dev]
$ .venv/bin/pytest tests/ -q                                   # 27 passed
```

单元测试直接回放从真实会话采集到的记录形态——正常完成、悬空（dangling）、结果回填后卡死（wedged）、尾部损坏——没有一条是凭空猜的。

基于带 `agentapi` 的 Antigravity Desktop 构建（2026 年 12 月）。如果上游改了会话记录格式，修复会第一时间落在 `tests/test_diagnose.py`——欢迎提 PR。

MIT
