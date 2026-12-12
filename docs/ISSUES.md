# 跨轮演进观察

## 1. AGY 模型列表的权威发现接口

目前 AGY `ConversationService` 尚未暴露独立的 `ListModels` RPC, `AgyAdapter.list_models()` 采用内置已知模型族 (`gemini-4-*`, `claude-*` 与固定档 `flash`/`pro`/`flash_lite`/`gpt-oss-120b-medium`) 结合本机最近 50 份 `transcript.jsonl` 实际观测到的模型 slug 汇总生成. 未来若 AGY `language_server` 开放正式的模型目录查询 RPC, 可直接替换为实时接口查询.

## 2. AGY 强制归档 (`--force`) 的运行态语义差异

Codex `app-server` 支持 `turn/interrupt`, 因此 `a2a archive --force` 归档处于 `active` 的 Codex 会话时会先中断当前运行轮再归档; 而 AGY `UpdateConversation` 仅写入 `annotations.archived = true`, 本身不终止正在执行的轮次 (同时 `RUN_STATE_CANCELLING` 期间不可 `steer`, 归档预检仍按 `active` 保护). 若后续 AGY `agentapi` 或 `ConversationService` 暴露标准中断 RPC, 可在 `AgyAdapter.archive(force=True)` 中对齐先中断再归档的行为.
