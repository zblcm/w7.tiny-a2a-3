# Codex app-server 接入笔记

- **本地身份探测与连接**: 读取终端环境变量 `CODEX_THREAD_ID` -> `codex:<thread_id>`; 默认通过 `codex app-server daemon version` 发现本机 Unix WebSocket `socketPath`.
- **状态、顶层判定、模型与归档识别**: 调用 `thread/read {threadId, includeTurns: false}`:
  - `thread.path` 包含 `archived_sessions` 目录段 -> `status = "archived"` (投递前优先拦截, 严禁对已归档会话调用 `thread/resume` 造成诈尸).
  - `parentThreadId != null` 或 `canAcceptDirectInput == false` -> 标记为宿主内置 sub-agent (`isSubagent = true`).
  - 直接读取 `thread.model`、`thread.reasoningEffort`、`thread.cwd` 与 `thread.status.type` (`idle` / `active` / `notLoaded`).
- **孵化、投递与归档**:
  - `thread/start` 传入 `approvalPolicy: "never"` 与 `sandbox: "danger-full-access"` 后紧接 `thread/name/set` 物化 rollout 文件.
  - `deliver`: 非归档的 `notLoaded` 先 `thread/resume`, `idle` 走 `turn/start`, `active` 读取最新 `inProgress` 轮次走 `turn/steer` (`expectedTurnId`).
  - `archive`: 若 `active` (仅 `--force` 时触发) 先 `turn/interrupt`, 再调用 `thread/archive`.
