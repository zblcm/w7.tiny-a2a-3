# Antigravity (AGY) 接入笔记

- **本地身份与凭证同步**:
  - 终端环境变量 `ANTIGRAVITY_CONVERSATION_ID` 识别为 `agy:<conversation_id>`.
  - 客户端在检测到 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN` 时, 在同一 Unix socket 连接内自动顺带调用 `POST /local/harnesses/agy`, 原子缓存至 `0600` 的 `agy-runtime.json`; 亦可通过 `a2a agy-sync --interval 30` 作为 sidecar 常驻同步.
- **状态, 顶层判定与防诈尸 (`GetConversation`)**:
  - `annotations.archived == true` -> 优先判定为 `status = "archived"` (`deliver` 直接拒绝投递).
  - HTTP 错误码 `code == "not_found"` -> `status = "missing"`; 其他网关/超时/未知 `runState` 枚举一律归为 `status = "unavailable"`, 防止误删关系.
  - `metadata.parentConversationId` 存在, 或 `metadata.rootConversationId` 存在且不等于 `id` -> `isSubagent = true` (拒绝绑定 `twin`).
  - `state.runState`: `RUN_STATE_RUNNING` 与 `RUN_STATE_CANCELLING` 均视为 `active` 参与归档保护, 但仅 `RUN_STATE_RUNNING` 允许 `steer` 投递; 缺省或 `RUN_STATE_IDLE` 视为 `idle`.
- **模型档位拆分与孵化 (`CreateConversation`)**:
  - 固定档模型 (`gpt-oss-120b-medium`, `pro`, `flash`, `flash_lite`) 优先精确匹配, 不拆后缀且拒绝显式设置 `--effort`; 可调模型按 `<base>-<low|medium|high>` 组装 RPC `model` slug (未指定 `effort` 时取默认档 `medium`, 同时兼容解析 `transcript.jsonl` 中的 `-tiered-<effort>` 历史后缀).
  - 扫描 `~/.gemini/config/projects/*.json` 按最长路径前缀匹配 `cwd` 所属 `projectId`; 未匹配任何 AGY Project 时直接返回 HTTP `400 invalid_request`.
  - 按需从 `<appDataDir>/brain/<id>/.system_generated/logs/transcript.jsonl` 尾部逆序分块读取当前 `(model, effort)` 与最近一条 `DONE` 状态的 `PLANNER_RESPONSE`.
- **干净环境投递 (`agentapi send-message`) 与额度查询 (`agy usage --json`)**:
  - 投递时构造最小子进程环境变量白名单并显式注入缓存的 `LS_ADDRESS` 与 `CSRF_TOKEN`, 剥离调用方 `ANTIGRAVITY_CONVERSATION_ID`, 防止发件身份串扰.
  - 额度查询按 `ANTIGRAVITY_CLI_EXE` -> `~/.gemini/bin/agy` -> `~/.local/bin/agy` -> `PATH` 查找官方 CLI, 保留 `XDG_{RUNTIME_DIR,CONFIG_HOME,CACHE_HOME,STATE_HOME}`、`DBUS_SESSION_BUS_ADDRESS` (Keyring 鉴权) 与代理环境变量并剥离会话/LS 凭证, 以单次 `25s` 超时 (首次 `<5s` 快速失败时自动重试 1 次) 调用 `agy usage --json` 严格读取 `Gemini Models` 组的 `weekly` 与 `5h` 剩余比例及 `reset_time`.
