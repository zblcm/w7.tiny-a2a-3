# 核心机制与设计取舍

本文记录 `tiny-a2a-3` 关键机制背后的设计原因与边界不变量.

---

## 1. Endpoint 唯一底座与不可变快照 `Registry`

系统彻底取消"正式注册成员"与"免注册临时会话"的双轨划分:
- 物理会话的唯一标识是 `Endpoint` (`<harness>:<thread_id>`), 所有会话共享同一套 `spawn`, `send`, `status`, `archive`.
- `twin` (对称 1v1 结对) 与 `name` / `@group` (全局命名与群组) 仅作为纯指针存放在 `state.json` 中; 系统不缓存会话运行态或消息历史, 会话状态始终向宿主实时读取.
- **写时复制与严格加载**: 所有结构变更均在 `Registry.draft()` 副本上校验并经同目录 `0600` 临时文件 `fsync` + `os.replace` 原子提交后才替换内存引用, 读请求与 `send` 无需加写锁即可拿到一致快照. 启动加载严格拒绝重复键, 一对多名字, 悬空组成员或非对称 `twin` 边, 不做静默吞错修复.
- **改名与抢占语义**: `name` 与 `Endpoint` 保持 1v1 双向唯一. 已命名端点改名时原地更新各 `group` 引用并保序去重; 目标 `name` 已被占用时必须显式 `--force` 抢占 (接手该 `name` 原有群籍, 原持有端退回无名状态, 双方 `twin` 不受影响). 仅 `name rm`, `archive`, `gc` 及确证已归档/消失的旧 `twin` 自动替换时才从群组级联移除成员与空组.

---

## 2. Twin 配对推导与顶层会话边界

- **双向模型与有向档位映射**: `config.toml` 用单表 `[models]` 生成 AGY <-> Codex 双向唯一模型映射, 用 `[agy_to_codex]` 与 `[codex_to_agy]` 两张有向表表达思考档位映射 (允许 Codex 多档位多对一映射至 AGY `high`). 未传 `--model` 时实时读取调用方当前模型, 未命中配对表直接报错提示显式传 `--model`, 绝不静默套用兜底模型.
- **仅限顶层会话结对**: 宿主内置原生 sub-agent (Codex `parentThreadId != null` 或 `canAcceptDirectInput == false`; AGY `parentConversationId` 存在或 `rootConversationId != id`) 无法保证稳定的外部直投契约, 系统在 `twin spawn` 与 `twin bind` 时对双方均做前置拦截; 需要可结对的子任务时, 统一由编排者通过 `a2a spawn` 创建顶层会话再绑定 `twin`.
- **逐收件人 `twin: true` 标记**: 同一封群发/抄送消息中, `[a2a]` 信封头的 `"twin": true` 按每个实际目标端点单独判定, 防止抄送第三方时误导非伙伴收件人.

---

## 3. 锁序, 防诈尸与"整批准入, 逐端回执"归档

- **死锁免疫的固定锁序**: 守护进程统一管理全局 `write_lock` 与按端点索引的 `endpoint_locks` (适配器内部不自持锁). 任何需同时持有多把锁的操作严格遵循 `write_lock -> sorted(endpoint_locks)` 顺序; `spawn` 在 `state.json` 提交后先拿新端点锁再释放 `write_lock` 完成首投交接; 进程间通过 `state.lock` 与 `<socket>.lock` 双 `flock` 隔离.
- **宿主单边归档防诈尸**:
  - Codex 会话在 TUI 归档后 `thread/read` 仍可能返回 `notLoaded`, 但 `thread.path` 位于 `archived_sessions/` (或 `archived == true`); AGY 归档后返回 `annotations.archived == true`.
  - 适配器优先将其识别为 `archived`, `deliver` 遇到 `archived` 立即拒绝, 严禁调用 `thread/resume` 将已归档会话诈尸唤醒.
  - 仅宿主确证目标不存在 (AGY `GetConversation` 返回 `not_found`, Codex 返回 `thread not found`) 才记为 `missing`; 超时, 鉴权失败或新建空会话的 `no rollout found` 一律记为 `unavailable`, 绝不误触发 `gc` 或自动替换.
- **整批准入, 按实清理的归档**: 双宿主间不存在跨进程分布式事务. `archive` 在持齐全部目标会话锁后先做整批 `probe` 准入 (任一端 `active`/`unavailable` 则整批零副作用拒绝; `--force` 仅放宽 `active`, 绝不绕过调用方自锁与 `unavailable`), 准入通过后再逐端执行归档, 最终仅对确证归档成功的端点清理 `Registry` 指针与活跃 `AlarmStore` 条目并诚实返回逐端回执.

---

## 4. 事件驱动有界唤醒 (`a2a alarm`) 与连续额度护栏 (`a2a meter`)

- **零轮询与有界约束**: `a2ad` 在单协程内按最近一次 `nextFireAt` 事件睡眠唤醒 (`asyncio.Event`), 无闹钟时完全挂起不唤醒; 周期模式 (`--every`) 强制要求 `--count` 或 `--until` 上界, 从源头杜绝无界僵尸定时器.
- **锁序与防诈尸**: `alarm set` 前置实时 `probe` 校验目标存活且可直投; 到点触发时先持目标 `endpoint_lock` 投递并在释放会话锁后再拿 `write_lock` 更新 `alarms.json`, 严格服从全局锁序; 若目标在宿主侧已被归档/删除或经 `archive` / `gc` 清理, 自动联动清除对应闹钟, 绝不诈尸唤醒. 重启恢复遵循 `Persistent=no`, 跳过停机期间错过的历史周期点而不积压轰炸.
- **与 `twin` 解耦的 Wild 额度护栏及单飞缓存**:
  - **解耦语义**: `--wild` 仅绑定在具体 `alarm` 条目上 (`alarms.json`). 触发时针对目标自身宿主计算行动建议, 并按同一套连续安全线与 `10%` 周红线附带拍档宿主 (已绑定的异宿主 `twin` 或默认互补宿主, 同宿主结对则不重复显示) 的纯客观水位提示而不越界下达停机建议; 普通 `send` 仅在涉及宿主周额度 `< 5%` 时向收发双方附带纯客观低额度提醒.
  - **三级连续阈值**: 单一纯函数 `evaluate_quota_advice` 统一计算: ① 周额度 `< 10%` 建议收束并退出 wild mode (`5h` 耗尽不强制退野); ② 距窗口重置 $\Delta t$ 秒内的连续滑动安全线 (`agy` 周额度每天 `5%`、5h 每小时 `10%`; `codex` 周额度每天 `10%`、5h 若存在则每小时 `10%`), 跌破时在秒域精确计算预计回升等待分钟数并建议静候; ③ `a2a meter` 主动查询时给出 `"如果你当前处于 wild mode, ..."` 条件建议.
  - **SWR、Last-Known-Good 回退与跨重置失效**: 守护进程按宿主维护 `180s` TTL single-flight 内存缓存; 普通 `send` 热缓存走 `0ms` Stale-While-Revalidate 后台刷新, 到期 `--wild` 闹钟遇冷缓存异步拉取且不阻塞普通到期闹钟; 当刷新遭遇瞬时超时或上游限流失败时, 若此前已有未跨过 `resetsAt` 且在有效期 (`1h`) 内的成功快照则自动回退保留该 Last-Known-Good 快照并标注 `stale` 与刷新错误摘要 (配合 `60s` 失败重试冷却避免忙循环); 任一窗口到达 `resetsAt` 即刻失效剔除, 杜绝跨重置点误报旧低额度.
