# Antigravity (AGY) 接入笔记

- **本地身份探测**: 读取终端环境变量 `ANTIGRAVITY_CONVERSATION_ID` -> `agy:<conversation_id>`.
- **运行时凭证同步**: 客户端检测到 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN` 时自动顺带推送至 `POST /local/harnesses/agy`, 缓存在 `0600` 的 `agy-runtime.json`; 亦支持 `a2a agy-sync` sidecar 同步.
- **状态、顶层判定与归档识别**: 调用 `ConversationService/GetConversation`:
  - `annotations.archived == true` -> `status = "archived"` (拒绝投递).
  - `metadata.rootConversationId` 存在且不等于 `id` -> 标记为宿主内置 sub-agent (`isSubagent = true`).
  - `state.runState`: `RUN_STATE_RUNNING` / `RUN_STATE_CANCELLING` -> `active`, 其余/`RUN_STATE_IDLE` -> `idle`.
- **当前模型与最新回复读取**: 从 `<appDataDir>/brain/<id>/.system_generated/logs/transcript.jsonl` 尾部逆序扫描提取最新 `model` slug (拆解为基础模型与 `low/medium/high` 档位) 及最新 `DONE` 状态的 `PLANNER_RESPONSE`.
- **孵化、投递与归档**: `CreateConversation` 按最长路径前缀匹配 `~/.gemini/config/projects/*.json` 的 `projectId`; `agentapi send-message` 在干净最小环境中执行 `start` / `steer`; `UpdateConversation` 写入 `annotations.archived = true` 完成归档.
