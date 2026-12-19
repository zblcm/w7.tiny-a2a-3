# {{PROJECT}}

<!-- 指南: 一段话画像 -- 项目是什么, 核心模块各管什么. 让刚进门的 Agent 30 秒建立整体印象, 细节交给 docs/. -->

## 文档地图

| 文档 | 回答什么 | 何时更新 |
| :--- | :--- | :--- |
| [docs/CONTEXT.md](docs/CONTEXT.md) | 是什么, 在哪: 代码地图, 数据流, 接口 | 改代码时同轮同步 |
| [docs/DESIGN.md](docs/DESIGN.md) | 为什么: 定位与非目标, 关键取舍, 不变量 | 设计变化时 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 往哪走: 方向与想法池 | 方向变化时 |
| [docs/ISSUES.md](docs/ISSUES.md) | 还没解决的: 已知限制, 遗留观察 | 发现或解决时 |
| `docs/WorkingPlan.md` | 这次怎么做: 大需求的共享上下文 | 大需求期间临时存在 |

<!-- 指南: 项目长出新文档时 (如 docs/integrations/), 登记到上表. -->

## 工作方式

本项目采用外层目录 + git worktree 布局, 日常开发在 `main/` 中进行.

<!-- 指南: 标准命令写在这里, 比如安装, 测试, 运行. 技术栈确定后补上. -->

需求较大时 (跨多轮, 或多 Agent 编排), 主 Agent 先创建 `docs/WorkingPlan.md` 作为共享上下文, 繁简自行判断. 通常值得写的: 目标与验收标准, 分工, 进度, 关键决策, 以及收口时哪些结论该沉淀到哪个正式文档. WorkingPlan 随分支提交, 让各 worktree 中的 sub-agents 读到同一份计划; 主 Agent 合并全部工作后, 把长期结论沉淀进正式文档, 删除 WorkingPlan, 交付最终 commit.

<!-- 指南: 项目特有的规则和经验放这里 (比如"遇到协议疑问先本机隔离实测"). 用户全局规则里已有的通用约定不必重复. -->
