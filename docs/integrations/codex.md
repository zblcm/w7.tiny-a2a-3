# Codex app-server 接入笔记

- **本地身份与连接**:
  - 终端环境变量 `CODEX_THREAD_ID` 识别为 `codex:<thread_id>`.
  - 默认通过 `codex app-server daemon version` 自动发现当前用户的本机 Unix WebSocket `socketPath`, 每次操作按需建立短连接并声明 `optOutNotificationMethods` 屏蔽流式 delta 噪音.
- **状态, 顶层判定与防诈尸 (`thread/read`)**:
  - 实测 Codex (`0.177.3`) 在 TUI 归档后的会话调用 `thread/read` 仍可能返回 `status.type == "notLoaded"`, 但 rollout 文件路径 `thread.path` 位于 `~/.codex/archived_sessions/...` (或 `thread.archived == true`). 适配器优先将其识别为 `status = "archived"`, **在 `deliver` 中严禁对已归档会话调用 `thread/resume`**, 彻底杜绝归档会话诈尸.
  - 仅 `thread not found` 判定为 `status = "missing"`; `no rollout found` 等协议错误归为 `unavailable`, 避免误触发 `gc`.
  - `parentThreadId != null` 或 `canAcceptDirectInput == false` 标记为 `isSubagent = true` (拒绝绑定 `twin`, 且不可外部直投).
  - 直接从 `thread` 元数据提取 `model`, `reasoningEffort` 与 `cwd`; `status` / `twin` 详情查询时按需通过 `thread/turns/list (itemsView="notLoaded")` + `thread/items/list` 逆序读取最近一条已完成的非空 `agentMessage` (`notLoaded` 会话亦可直接读取).
- **孵化, 投递, 归档与额度查询**:
  - `spawn`: 调用 `thread/start` (`approvalPolicy: "never"`, `sandbox: "danger-full-access"`) 创建空会话后, 紧接调用 `thread/name/set` 物化 rollout 文件, 确保短连接断开后仍可正常恢复.
  - `deliver`: 非归档 `notLoaded` 会话先 `thread/resume {excludeTurns: true}`; `idle` 走 `turn/start`, `active` 读取当前 `inProgress` 轮次走 `turn/steer` (`expectedTurnId`) 并校验回执 `turnId`.
  - `archive`: 执行前在端点锁内二次复核状态; 非 `force` 模式下若会话已变为 `active` 直接失败拒绝, 仅 `force=True` 时先 `turn/interrupt` 再 `thread/archive`.
  - `quota`: 调用 `account/rateLimits/read` (`excludeResetCreditDetails: true`), 优先读取 `rateLimitsByLimitId.codex` 并严格按 `windowDurationMins` (`10080` -> `weekly`, `300` -> `fiveHour`) 归一化剩余百分比与 `resetsAt` (套餐无独立 `5h` 桶时保持 `fiveHour = null`).
