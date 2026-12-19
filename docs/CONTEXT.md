# 仓库代码地图与数据流

`tiny-a2a-3` 采用单机单守护进程架构: 本机 `a2ad` ([a2a/daemon.py](../a2a/daemon.py)) 监听 `0600` 权限的 `${XDG_STATE_HOME:-~/.local/state}/tiny-a2a-3/a2a.sock`, 对上服务 `a2a` CLI 与 Python SDK, 对下在进程内直连 `AgyAdapter` 与 `CodexAdapter`, 并将 `names` / `groups` / `twins` 纯指针关系原子持久化在 `state.json` 中. 守护进程无后台轮询协程, 空闲时零 CPU 消耗.

```text
Agent / Human 终端 (CLI & Python SDK)
        │  Unix HTTP+JSON (0600 a2a.sock, 附带 X-A2A-Endpoint / X-A2A-Cwd 与 AGY 凭证刷新)
        ▼
  Daemon (a2a/daemon.py) ──► Registry (state.json) + PairingConfig (config.toml)
        │
   ┌────┴────┐
   ▼         ▼
AgyAdapter  CodexAdapter
```

---

## 1. 文件级索引

| 文件 | 核心职责与关键入口 |
| :--- | :--- |
| [a2a/__init__.py](../a2a/__init__.py) | 顶层 SDK 导出: `Endpoint`, `IdentityError`, `A2AError`, `Client`, `AsyncClient`, `current_endpoint`. |
| [a2a/identity.py](../a2a/identity.py) | `Endpoint` (`<harness>:<thread_id>`) 校验, 终端环境变量自动探测 (`current_endpoint`), `self`/`twin` 保留词检查与逐收件人 `[a2a]` 信封格式化 (`format_envelope`). |
| [a2a/config.py](../a2a/config.py) | 按请求热加载 `config.toml` (`PairingConfig`), 校验双向模型唯一性并执行模型与 `effort` 推导 (`infer`). |
| [a2a/registry.py](../a2a/registry.py) | `state.json` 纯指针表 (`Registry`): 基于 `draft()` 不可变副本与 `atomic_json` (`NamedTemporaryFile` + `fsync` + `os.replace`) 维护 `names`, `groups`, `twins` 及选择器解析 (`resolve` / `one` / `expand`). |
| [a2a/alarm.py](../a2a/alarm.py) | `alarms.json` 唤醒状态存储 (`AlarmStore`) 与时间解析: 维护单次 (`--in` / `--at`) 及有界周期 (`--every` + `--count` / `--until`) 闹钟快照、`--wild` 标记与重启 `Persistent=no` 推进. |
| [a2a/meter.py](../a2a/meter.py) | 双宿主统一额度窗口归一化、连续安全线与行动建议计算 (`evaluate_quota_advice`) 及本机 CPU / 内存 / 磁盘 / GPU 资源采集 (`collect_host_resources`). |
| [a2a/agy.py](../a2a/agy.py) | `AgyAdapter`: 对接 AGY `ConversationService` Connect RPC (探测 `runState` / `archived` / `isSubagent`, 匹配 `projectId` 创建空会话, 设归档), 逆序分块读取 `transcript.jsonl` 提取模型与最新回复, 调用 `agy usage --json` 查询额度, 调用干净环境 `agentapi send-message` 投递. |
| [a2a/codex.py](../a2a/codex.py) | `CodexAdapter`: 自动发现并连接 `codex app-server` Unix WS, 实现 `thread/start` + `thread/name/set` 物化, `account/rateLimits/read` 额度查询, `archived_sessions` 防诈尸识别, `notLoaded` 恢复与 `start`/`steer` 投递, 按需分页提取 `lastReply` 及 `force` 中断归档. |
| [a2a/daemon.py](../a2a/daemon.py) | `Service` 与 Unix HTTP 路由 (`create_app` / `serve`): 维护 `state.lock` + `socket.lock` 双进程锁, 全局结构写锁 `write_lock` 与按端点索引的 `endpoint_locks`, 管理双宿主 single-flight 额度缓存, 编排两阶段孵化锁交接, 并发投递, 整批准入归档与失效指针 `gc`. |
| [a2a/client.py](../a2a/client.py) | Python SDK (`AsyncClient` 与同步包装 `Client`): 同一连接内自动顺带同步 AGY 运行凭证并调用 `/v1/*` 接口. |
| [a2a/cli.py](../a2a/cli.py) | `a2a` 命令行入口: 各级子命令共享 `--json` / `--as` / `--socket`, 支持 `--endpoint` / `--raw` 裸值输出与紧凑状态/资源额度视图. |
| [templates/](../templates/README.md) | 面向 Agent 的配套文案样例: 双宿主通用 `AGENTS.md` 规则片段 ([AGENTS_SNIPPET.md](../templates/AGENTS_SNIPPET.md))、双子协作工作流 ([twin-workflow](../templates/skills/twin-workflow/SKILL.md)) , 自主探索工作流 ([wild-mode](../templates/skills/wild-mode/SKILL.md)) 与项目 workspace 建立/收编工作流 ([project-workspace](../templates/skills/project-workspace/SKILL.md)). |
| [tests/](../tests/) | 隔离单元与端到端测试集 (`fakes.py` 模拟双宿主协议桩, `asyncio.Event` 并发锁时序验证与真实子进程重启测试). |

---

## 2. 本地 Unix HTTP 路由与三条关键流转路径

- **只读接口**: `GET /v1/whoami`, `GET /v1/twin` (`?inspect=true|false&full=true|false`), `GET /v1/groups`, `GET /v1/models` (`?harness=...`), `GET /v1/meter` (`?refresh=true|false`).
- **动作与变更接口**: `POST /v1/resolve`, `POST /v1/status`, `POST /v1/send`, `POST /v1/spawn`, `POST /v1/archive`, `POST /v1/gc`, `POST /v1/name/{get,set,rm}`, `POST /v1/group/{set,rm}`, `POST /v1/twin/{bind,unbind}`, `POST /v1/{alarms,alarm/set,alarm/cancel}` 以及凭证刷新 `POST /local/harnesses/agy`.

1. **零竞态孵化与首投锁交接 (`POST /v1/spawn`)**:
   - 在 `write_lock` 内校验调用方顶层状态, 旧 `twin` 活性 (若旧 `twin` 已在宿主 `archived`/`missing` 则自动回收失效指针), 模型配对规则与 `name` 冲突; 调适配器创建空会话并复核后原子落盘 `state.json`.
   - 落盘后**先获取新端点的 `endpoint_lock` 再释放 `write_lock`**, 随后仅持新端点锁投递首条 `prompt`, 既杜绝外部 `send` 插队在首条消息之前, 又允许新会话被唤醒的第一时间无阻塞回查 `whoami` / `twin` 或回信.
2. **快照一致性并发投递 (`POST /v1/send`)**:
   - 从当前已发布的不可变 `Registry` 快照一次性展开 `to` 与 `cc` (`to` 优先去重, 全省时默认 `[caller]`), 按每个实际收件人独立生成 `[a2a]` 信封头 (仅当收件人确为发送方 `twin` 时带 `"twin": true`), 各目标仅争用自身 `endpoint_lock` 在 5 秒单调时钟截止期内并发投递.
3. **整批准入, 逐端回执的归档 (`POST /v1/archive`)**:
   - 按 `write_lock -> sorted(endpoints)` 固定锁序拿齐所有目标及其连坐 `twin` 的会话锁 (禁止归档调用方自身); 先并行 `probe` 确认全员非 `active`/`unavailable` (`--force` 仅放宽 `active`), 通过后再执行宿主归档, 并按实际归档成功的端点一次性清理 `Registry` 关系.
