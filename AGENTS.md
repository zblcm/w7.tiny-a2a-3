# tiny-a2a-3

这是一个专注于本机多宿主 (`agy` 与 `codex`) Agent 协作的轻量通信与结对 (`twin`) 编排内核. 无中心服务器, 无 Web UI, 无消息历史库, 以物理 `Endpoint` (`<harness>:<thread_id>`) 为唯一底座, 在其上构建对称 1v1 结对 (`twin`) 与全局命名/群组 (`name` / `@group`) 路由层.

核心画像: `a2a/identity.py` 定义端点语法与环境探测, `a2a/config.py` 热读取模型与思考档位配对规则, `a2a/registry.py` 以原子 `state.json` 维护 `names` / `groups` / `twins` 纯指针表, `a2a/alarm.py` 以原子 `alarms.json` 维护单次与有界周期唤醒表 (支持 `--wild` 模式), `a2a/meter.py` 收束双宿主额度快照、连续安全线建议计算与本机资源采集, `a2a/agy.py` 与 `a2a/codex.py` 直连双宿主完成实时状态探测, 额度查询, 孵化, 投递与归档, `a2a/daemon.py` 在 `0600` 本地 Unix socket 上承载零轮询守护服务、额度 TTL 缓存与事件驱动闹钟调度, `a2a/client.py` 与 `a2a/cli.py` 对外暴露 SDK 与 CLI. 详细地图与机制见 [docs/CONTEXT.md](docs/CONTEXT.md) 与 [docs/DESIGN.md](docs/DESIGN.md).

本机采用 `main/` 开发 + `release/` 常驻的双 git worktree 布局. 日常开发与 `pixi run test` 均在 `main/` 中推进, 避免干扰线上活跃会话; 遇宿主协议疑问优先本机隔离实测, 不靠猜测堆砌兼容分支. 每个大需求开工先创建 `docs/WorkingPlan.md`, 作为临时上下文, 由主 Agent 独占维护并记录协作与验收; 完成后把长期结论沉淀入正式文档, 提交收口前删除 `docs/WorkingPlan.md`. 跨轮远期议题记入 [docs/ISSUES.md](docs/ISSUES.md).

交流, 文档和代码注释使用中文 (复杂逻辑约每 20 行配一句简明注释), 标点符号与技术术语使用英文. 严禁编写静默吞错的防御代码, 非法状态与越界操作应直接报错暴露, 从源头保持模块关系干净清晰.
