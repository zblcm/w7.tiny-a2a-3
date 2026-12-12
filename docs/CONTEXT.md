# 仓库代码地图与数据流

`tiny-a2a-3` 采用单机单守护进程架构: 本机 `a2ad` (`a2a/daemon.py`) 监听 `0600` 权限的 `${XDG_STATE_HOME:-~/.local/state}/tiny-a2a-3/a2a.sock`, 对上服务 `a2a` CLI 与 Python SDK, 对下在进程内直连 `AgyAdapter` 与 `CodexAdapter`, 并将 `names` / `groups` / `twins` 指针原子持久化在 `state.json` 中.

```text
Agent / Human 终端 (CLI & Python SDK)
        │  Unix HTTP+JSON (0600 a2a.sock, 附带 X-A2A-Endpoint / AGY 凭证顺带刷新)
        ▼
  Daemon (a2a/daemon.py) ──► Registry (state.json) + PairingConfig (config.toml)
        │
   ┌────┴────┐
   ▼         ▼
AgyAdapter  CodexAdapter
```

## 文件索引

| 文件 | 职责概览 |
| :--- | :--- |
| `a2a/identity.py` | `Endpoint` (`<harness>:<thread_id>`) 解析、终端环境变量自动探测、保留词校验与 `[a2a]` 消息信封格式化. |
| `a2a/config.py` | 热读取 `${XDG_CONFIG_HOME:-~/.config}/tiny-a2a-3/config.toml`, 执行双宿主模型与思考强度双向配对推导. |
| `a2a/registry.py` | `state.json` 原子持久层: 维护 `names` (1v1)、`twins` (对称 1v1)、`groups` 及统一选择器 (`self`/`twin`/`name`/`@group`/`endpoint`) 解析. |
| `a2a/agy.py` | 对接 AGY `ConversationService` Connect RPC、`transcript.jsonl` 当前模型与最新回复提取, 以及 `agentapi send-message` 投递. |
| `a2a/codex.py` | 对接 `codex app-server` Unix WebSocket, 完成顶层会话孵化、归档状态识别 (`archived_sessions`)、`start`/`steer` 投递与归档. |
| `a2a/daemon.py` | 本地 Unix socket HTTP 服务: 串联身份解析、配对推导、两阶段无竞态孵化、并发投递与双 `idle` 连坐归档. |
| `a2a/client.py` | Python SDK (`AsyncClient` / `Client` / `current_endpoint`): 暴露细粒度自身命名、twin 查询与会话编排 API. |
| `a2a/cli.py` | `a2a` 命令行入口: 默认输出紧凑易读文本, 支持 `--raw`/`--endpoint` 脚本单值直出与 `--json`. |
| `tests/` | 无外部网络依赖的隔离测试集 (模拟 Codex WS 桩与 AGY HTTP+agentapi 桩). |
