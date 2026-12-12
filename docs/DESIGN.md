# 核心机制与设计取舍

本文记录 `tiny-a2a-3` 核心机制的设计初衷与不变量约定.

## 1. Endpoint 唯一底座与上层纯指针 Alias

`tiny-a2a-3` 不区分"正式注册成员"与"免注册临时会话":
- 底层唯一物理实体是 `Endpoint` (`<harness>:<thread_id>`), 统一使用一套 `spawn`、`send`、`status`、`archive`.
- `twin` (相对于当前会话的对称 1v1 结对) 与 `name` / `@group` (面向多 Agent 分工的全局别名) 均只是浮在 `Endpoint` 之上的纯指针映射 (`state.json`).
- 系统不复制宿主的会话状态或历史记录: 会话是 `idle`、`active` 还是 `archived`, 全部在操作当下向宿主实时读取.

## 2. Twin 配对推导与顶层会话边界

- **模型与档位自动映射**: `twin spawn` 未显式指定 `--model` 时, 实时读取调用方当前模型与思考强度, 按 `config.toml` 推导互补宿主的配对模型与档位; 若调用方模型不在映射表中则明确报错要求传 `--model`, 绝不静默瞎猜.
- **仅限顶层会话结对**: 宿主内置原生 sub-agent (如 Codex `canAcceptDirectInput = false` / `parentThreadId != null`, 或 AGY `rootConversationId != id`) 不允许绑定 `twin`; 需要可结对的子任务时, 由编排者通过 `a2a spawn` 创建顶层会话后再分配 `twin`.
- **两阶段无竞态孵化**: 先在宿主创建空闲会话并将 `twin` / `name` 写入 `state.json`, 再投递首条任务消息, 确保新会话首轮被唤醒执行 `a2a whoami` 或 `a2a send --to twin` 时关系已就绪.

## 3. 归档防诈尸与双 Idle 连坐归档

- **宿主单边归档感知**: 适配器显式识别宿主侧已归档状态 (AGY `annotations.archived == true`, Codex rollout 路径位于 `archived_sessions/`). 向已归档会话 `send` 直接报错拒绝, 防止 `thread/resume` 意外诈尸; 若旧 `twin` 已在宿主归档或消失, 重新 `twin spawn` 可直接覆盖失效指针.
- **连坐归档与单独遣散**: `a2a archive <target>` 默认将目标及其 `twin` 视为原子整体, 必须双方均非 `active` (除非 `--force`) 且不包含调用方自身才执行归档并解绑; 主 Agent 在任务收尾时可通过 `a2a twin archive` 单独归档已 `idle` 的拍档.
