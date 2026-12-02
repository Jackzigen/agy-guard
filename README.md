# agy-guard

<img src="docs/hero.png" alt="agy 说 SUCCESS 但什么都没产出，agy-guard 抓出挂起" width="100%">

**Antigravity CLI 说它成功了，其实什么都没干。**

```
$ agy -p "重构这个模块并跑测试" --json-schema schema.json
{"status": "SUCCESS"}          ← exit 0
$ cat output.json
                               ← 空的
```

这是官方 issue [#794](https://github.com/google-antigravity/antigravity-cli/issues/794)：headless 模式下工具调用被沙箱自动拒绝，`agy` 照样返回 **exit 0 + status=SUCCESS + 无输出**。2026 年 8 月开的，官方说「修了」，用户在 1.1.20 / 1.2.7 / 1.2.17 / 1.4.10 / 1.5.3 连续复现 3 个月，跨 macOS / Windows，官方再没回。

另一个坑：后台派活时命令卡在沙箱审批，会话**静默挂起**——transcript 停止写入，没有任何告警，派活方等半天拿到一个空输出。

`agy-guard` 读 Antigravity 的 transcript 做法医，告诉你真相：

```
$ agy-guard run task.md --out result.md
[agy-guard] cid=8b496ee9 model=gemini-4-neon-xhigh
[agy-guard] ❌ 最后一步发了 7 个工具调用，只回填 0 个，悬空：read_file, read_file, read_file, read_file, read_file, run_command, run_command。
  典型原因：命令被沙箱拦截等人批准（#794）、或外网请求挂死（127s）
[agy-guard] 救活：agy-guard awake 8b496ee9-...
```

**exit 1，不再是假成功。** 哪一步、哪个工具、卡了多久，全说清。

## 怎么判定（不是猜的）

从真实挂起会话逆向出来的规则，在 15 个真实会话上零误报：

| 形态 | 最后一步有文字 | 最后一步 tool_calls | 判定 |
|---|---|---|---|
| 正常完成 | ✓ | 0 | ✅ |
| 中间用了工具 | ✓（最后一步） | 前面有，全回填 | ✅ |
| **悬空** | ✗ | 有，回填数 < 调用数 | ❌ |
| **空壳** | ✗ | 0 | ❌ |

官方 transcript 里的 `status` 字段**全是 `DONE`**，挂起的也是——所以不能用。

## 安装

```bash
pip install agy-guard        # Python ≥ 3.9，零第三方依赖
```

要求：Antigravity Desktop 在跑（读 `~/.gemini/antigravity/`），`agy` CLI 已登录。

## 用法

### 派活 + 守护

```bash
agy-guard run prompt.md --out answer.md --timeout 900 --stall 120
```

- `--stall 120`：transcript 120 秒没新写入就判定挂起，立即返回
- 退出码：0 = 真完成，1 = 假成功/挂起，stderr 有诊断
- 不加 `--out` 直接把回答打到 stdout，可以接管道

### 诊断已有会话

```bash
agy-guard list                     # 最近 15 个会话，逐个 ✅/❌
agy-guard check 8b496ee9-...       # 单个会话详情
```

### 推一把

```bash
agy-guard awake 8b496ee9-...
```

给挂起的会话发消息（走 `agentapi send-message`），默认内容是「跳过需要批准的命令继续」。也可以 `--message` 自定义。

**诚实说明**：如果挂起原因是沙箱审批（`run_command` 悬空），实测新消息**也进不去**——会话在等 IDE 里的人工点击，`awake` 救不回来，只能去 Antigravity 里批准或杀掉会话。`awake` 对「模型空转结束」「外网请求挂死后恢复」这两种挂起有效。所以真正的解法是**提前避免**：派活时确保命令不需要审批，或者用 `check` 的输出快速定位要去哪批准。

## 什么时候用

- 把 Antigravity 接进 cron / CI / 多 agent 流水线
- 用 `agy -p` 跑批量任务，不想一个个翻 transcript 看哪个空了
- 长任务跑着，想知道它是在干活还是挂着

## 不做什么

- 不绕过沙箱（那是 `--dangerously-skip-permissions` 的事，后果自负）
- 不改 Antigravity 任何文件，只读 `~/.gemini/antigravity/brain/`
- 不保证 `agentapi` 协议不变（它没有公开文档，本工具基于 2026-12 的 `hub_*.json` + `agentapi` 二进制）

## License

MIT
