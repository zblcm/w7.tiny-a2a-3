# tiny-a2a-3

专注于单机多宿主 (`agy`、`codex`) 协作的极简 Agent 通信与双子结对 (`twin`) 编排系统.

- **Endpoint 统一底座**: 所有会话在底层统一表示为 `<harness>:<thread_id>`, 无正式/临时两套分裂账本, 会话状态 100% 以宿主实时状态为唯一真相.
- **Twin 对称结对**: 每个顶层 Agent 可一键拉起互补宿主的专属双子搭档 (`a2a twin spawn`), 按 `config.toml` 自动映射配对模型与思考档位, 双方直接通过 `twin` 互相指代通信.
- **轻量全局 Alias**: 按需为长期会话绑定 1v1 `name` 与 `@group` 群发列表, 仅维护单份肉眼可读的 `state.json` 指针文件.
- **零轮询守护服务**: 单进程 `a2ad` 监听本机 `0600` Unix socket (`a2a.sock`), 空闲时 0 后台轮询、0% CPU 占用, 同时提供开箱即用的 CLI (`a2a`) 与 Python SDK (`import a2a`).

*(详细使用速查与架构文档随首次实现收口完善, 参阅 [docs/CONTEXT.md](docs/CONTEXT.md) 与 [docs/DESIGN.md](docs/DESIGN.md)).*
