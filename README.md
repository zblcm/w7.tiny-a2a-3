# tiny-a2a-3

专注于单机多宿主 (`agy`, `codex`) 协作的极简 Agent 通信与双子结对 (`twin`) 编排系统.

- **Endpoint 统一底座**: 所有会话在底层统一表示为 `<harness>:<thread_id>`, 无正式/临时分裂账本, 无消息历史库与 Web UI, 会话活性与归档状态 100% 以宿主实时状态为唯一真相.
- **Twin 对称结对**: 每个顶层 Agent 可一键拉起互补宿主的专属双子搭档 (`a2a twin spawn`), 按 `config.toml` 自动推导配对模型与思考档位, 双方直接通过 `twin` 互相指代通信.
- **轻量全局 Alias**: 按需为长期分工会话绑定 1v1 `name` 与 `@group` 群发列表, 仅维护单份肉眼可读的 `state.json` 指针文件 (`name` 与 `twin` 正交可叠加).
- **零轮询守护与独立开发接口**: 单进程 `a2ad` 监听本机 `0600` Unix socket (`a2a.sock`), 空闲时 0 后台轮询, 0% CPU 占用; CLI (`a2a`) 与 Python SDK (`import a2a`) 均暴露独立的自身身份, 命名, `twin` 与选择器解析接口, 方便外部 Agent CLI 工具直接集成.

---

## 1. 运行拓扑与配置

本机采用 **`main/` 开发 + `release/` 常驻** 的双 git worktree 布局 (依赖 Linux, Python 3.12 与 `pixi`):

- **运行时状态目录**: `${A2A_STATE_DIR:-${XDG_STATE_HOME:-~/.local/state}/tiny-a2a-3}` (`0700`)
  - `a2a.sock`: 本地 `0600` HTTP+JSON 守护套接字 (可由 `--socket` 或 `A2A_SOCKET` 覆盖).
  - `state.json`: 原子持久化 `names`, `groups` 与 `twins` 纯指针表.
  - `alarms.json`: 原子持久化尚未完结的单次与有界周期唤醒 (`a2a alarm`).
  - `agy-runtime.json`: 动态缓存 AGY `ConversationService` 地址与 CSRF 凭证 (AGY 终端调用 `a2a` 时自动顺带刷新).
  - `state.lock` / `a2a.sock.lock`: 进程级 `flock`, 防止双写或端口抢占.
- **热加载配对配置**: `${A2A_CONFIG:-${XDG_CONFIG_HOME:-~/.config}/tiny-a2a-3/config.toml}`
  - 文件缺省时使用内置规则; 存在时按请求实时读取, 修改后无需重启 `a2ad` (每段显式出现时整段替换该段内置表):

```toml
[models]
"gemini-4-carbon" = "gpt-6.3-astra"
"gemini-4-neon" = "gpt-6.2-sol"
"gemini-4-hydrogen" = "gpt-6.1-terra"

[agy_to_codex]
low = "low"
medium = "medium"
high = "high"

[codex_to_agy]
low = "low"
medium = "medium"
high = "high"
xhigh = "high"
max = "high"
ultra = "high"
persistent = "high"
```

### 启动守护进程与发布同步

```bash
# 在 release/ 下启动本地守护服务 (可交由 systemd --user 常驻):
pixi run --manifest-path /home/chengming/work/projects_self/tiny-a2a-3/release/pixi.toml daemon

# 日常在 main/ 开发测试通过后, 快进同步至 release/:
git -C /home/chengming/work/projects_self/tiny-a2a-3/release merge --ff-only main
```

---

## 2. CLI 常用速查

全局选项 `--json`, `--as <harness>:<id>`, `--socket <path>` 可放在任意子命令前或后.

```bash
# 自身身份, 命名, twin 裸值直出 (专为 Shell 脚本与外部 Agent 工具设计, 未绑定时退出码为 1):
a2a whoami
a2a whoami --endpoint
a2a name --raw
a2a twin --endpoint
a2a resolve twin

# 一键拉起互补宿主 twin, 或与已有顶层会话静默绑定双向 twin:
a2a twin spawn -m "请审阅当前架构方案并通过 a2a send -t twin 回复."
a2a twin bind backend-1
a2a twin
a2a twin --full
a2a send -t twin -m "已更新接口定义, 请继续检查边界条件."
a2a twin unbind
a2a twin archive

# 通用顶层会话孵化, 全局命名, @group 群发, 状态巡检与双 idle 连坐归档:
a2a spawn --harness codex --model gpt-6.3-astra --effort high --name backend-1 -m "请运行测试套件."
a2a name set gemini-lead
a2a group set dev gemini-lead backend-1
a2a send -t backend-1 --cc @dev -m "请同步最新进展."
a2a status
a2a models
a2a meter
a2a meter --refresh
a2a archive backend-1
a2a gc

# 省略 --to 与 --cc 时默认发给当前会话自身 (常用于长任务后台脚本结束时自我唤醒):
a2a send -m "后台批处理已结束, 请检查输出产物."

# 双宿主通用的单次延时与有界周期唤醒 (支持 --wild 自动注入自身与拍档额度水位及自身行动建议):
a2a alarm set --in 15m -m "检查构建产物"
a2a alarm set --every 30m --count 12 -m "巡检远端训练进度"
a2a alarm set --wild --every 30m --count 24 -m "Wild Mode 周期自主探索"
a2a alarm ls
a2a alarm cancel --all
```

---

## 3. Python SDK 示例

```python
import a2a

# 纯本地环境变量探测 (不访问 daemon socket):
print(a2a.current_endpoint())

client = a2a.Client()
print(client.whoami())
print(client.my_name())
print(client.twin_endpoint())

# 拉起 twin, 双向发信并在伙伴空闲后单独归档遣散:
spawned = client.spawn_twin(prompt="请协助 review 核心模块并回信.")
print(client.my_twin())
client.send("补充一个并发边界说明.", to="twin")
client.archive_twin()
```

*(事件循环内请使用 `a2a.AsyncClient()`, 方法签名与 `Client` 完全一致.)*

---

## 4. 文档索引与测试

- [仓库代码地图与数据流 (CONTEXT.md)](docs/CONTEXT.md): 模块职责, Unix HTTP 接口路由与关键请求路径.
- [核心机制与设计取舍 (DESIGN.md)](docs/DESIGN.md): 纯指针关系模型, 锁序与归档准入, 配对推导及防诈尸边界.
- [Antigravity 接入笔记 (integrations/agy.md)](docs/integrations/agy.md): `ConversationService` RPC, 凭证同步与 `transcript.jsonl` 解析.
- [Codex 接入笔记 (integrations/codex.md)](docs/integrations/codex.md): `codex app-server` WebSocket 协议与 `archived_sessions` 识别.
- [后续演进观察 (ISSUES.md)](docs/ISSUES.md): 跨轮保留的宿主协议观察.
- [Agent 规则注入与 Twin 协作 Skill 模板 (templates/)](templates/README.md): 可直接复制到双宿主全局配置的 `AGENTS.md` 片段与 `twin-workflow` / `wild-mode` / `project-workspace` skill 样例.
- [开发协作规约 (AGENTS.md)](AGENTS.md): 仓库布局, `WorkingPlan.md` 流程与工程品味约定.

运行全套无外部宿主副作用的隔离测试集:

```bash
pixi run test
```
