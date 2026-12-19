---
name: project-workspace
description: >-
  建立或整理项目 workspace: 外层目录 + `main/` git worktree 布局, 配套 AGENTS.md / README.md /
  docs (CONTEXT, DESIGN, ROADMAP, ISSUES) 文档体系与 WorkingPlan 大需求协作约定.
  当用户要新建项目, 或想把一个现有 repo 收编成这套布局时, 激活此 skill.
---

# Project Workspace

这个 skill 帮你给项目搭一个能长期生长的家: 目录布局让多 worktree 协作自然, 文档体系让以后的 Agent (包括未来的你) 一进门就知道东西在哪, 为什么这样, 往哪走. 下面是背景, 经验和建议, 不是死流程 -- 按项目实际情况裁剪.

## 1. 目录布局

```text
<project>/                # 外层目录, 不是 repo, 是各个 worktree 的容器
├── main/                 # 主 worktree (.git 在这里), 日常开发
├── release/              # (以后需要时) 稳定版常驻: git worktree add ../release -b release
└── <其他 worktree>/      # (按需) 编排模式下 sub-agents 各自的 worktree 也可以放这里
```

为什么这样: 项目一旦有了常驻版本或多 Agent 并行, 就需要多个 worktree. 让它们一开始就有一个共同的父目录, 比事后把 repo 往下挪一层省事得多. 初始只建 `main/`, 别的等真正需要时再加.

## 2. 文档体系

| 文档 | 回答什么 | 变化节奏 |
| :--- | :--- | :--- |
| `AGENTS.md` | 给 Agent 的入口: 一段话画像, 文档地图, 项目特有的工作方式 | 少而稳 |
| `README.md` | 给人看: 是什么, 怎么装, 怎么用 | 随功能变 |
| `docs/CONTEXT.md` | **是什么, 在哪**: 代码地图, 数据流, 接口 | 跟代码同步 |
| `docs/DESIGN.md` | **为什么**: 定位与非目标, 关键取舍, 不变量 | 很稳定 |
| `docs/ROADMAP.md` | **往哪走**: 方向 (可以很模糊) 与想法池 | 方向变时 |
| `docs/ISSUES.md` | **还没解决的**: 已知限制, 等外部条件的事, 跨轮观察 | 来来去去 |
| `docs/WorkingPlan.md` | **这次怎么做**: 大需求期间的共享上下文 | 临时, 收口时删除 |

模板在 [template/](template/), 每个文件里用 `<!-- -->` 写了这份文档该放什么, 不该放什么. 一些经验:

- **只写已知的, 不编.** 新项目第一天很多章节写不出来, 留着指南注释即可. 编出来的空洞内容比空白更有害, 会让人误以为"已经有文档了".
- **指南注释是写给以后的 Agent 的.** 内容充实后可以删掉, 也可以留着当路标, 你判断.
- **按需长出新文档.** 比如对接外部系统多了, 可以长出 `docs/integrations/`; 不需要提前建空目录. 新文档记得登记进 `AGENTS.md` 的文档地图.
- **不替用户定语言和代码风格.** 文档和注释的语言, 注释密度等, 跟随用户自己的全局偏好; 模板里没写这类规则是有意的. 如果用户为这个项目特别提了要求, 再写进 `AGENTS.md`.
- **`AGENTS.md` 保持短.** 它是路由, 不是百科. 全局规则里已有的通用约定不要在项目里重复抄一遍.

## 3. 新建项目

1. 和用户对齐: 项目名, 放在哪 (用户没说就问, 别猜一个默认路径), 一句话定位, 技术栈是否已经明确.
2. 搭骨架: `scripts/scaffold.sh <project>/main [项目名]`. 目录不存在时它会建目录并 `git init -b main`, 然后把模板中缺失的文件复制进去 (已有文件一律跳过并报告).
3. 技术栈已明确就顺手初始化, 比如在 `main/` 里 `pixi init` 或 `uv init`, 跑通一次, 把标准命令 (测试, 运行) 写进 `AGENTS.md`. 还没明确就跳过, 不要替用户选.
4. 把对话里已经知道的东西填进去: `AGENTS.md` 的画像, `README.md` 的简介, `DESIGN.md` 的定位与非目标, `ROADMAP.md` 的方向. 用户往往只有模糊的大方向, 照实写一两句就很好.
5. 首次 commit.

## 4. 收编现有项目

目标是把已有 repo 变成 `<project>/main/`, 并补齐文档体系, 同时不丢任何东西.

**先调查, 再动手.** 移动目录前看清楚:

- 有没有未提交的改动, 已有的 linked worktree (`git worktree list`), 子模块.
- 有没有东西依赖这个 repo 的绝对路径: 虚拟环境 (`.pixi/`, `.venv/` 里常带绝对路径, 挪完一般需要重建), 软链, 正在运行的进程或服务, 别的配置里写死的路径.
- 现有文档都有哪些, 内容各自对应文档体系里的哪个角色.

把调查结果和打算怎么做告诉用户, 确认后再移动. 移动本身通常就是:

```bash
mv <repo> <repo>.tmp && mkdir <repo> && mv <repo>.tmp <repo>/main
git -C <repo>/main worktree repair <各 linked worktree 路径...>   # 有 linked worktree 时修复双向指针
```

然后 `scripts/scaffold.sh <repo>/main` 补齐缺失的文档. 对已有文档要**融合而不是覆盖**: 比如旧 README 里混着设计理由, 可以把那部分搬进 `DESIGN.md`; 旧的 TODO 列表可以分流到 `ROADMAP.md` (想做的) 和 `ISSUES.md` (遗留问题). 动作大的重组先问用户. 最后重建环境, 跑一遍测试, commit.

## 5. 给后续开发者的约定

模板 `AGENTS.md` 里已经写了这些约定, 这里补充背景:

- **WorkingPlan**: 需求够大时 (跨多轮, 或多 Agent 编排), 主 Agent 建 `docs/WorkingPlan.md` 作为共享上下文, 繁简自定. 它**要提交**, 因为编排模式下 sub-agents 在各自的 worktree 里工作, 需要从分支上读到同一份计划. 主 Agent 合并完所有工作后, 把长期结论沉淀进正式文档, 删除 WorkingPlan, 交付最终 commit.
- **改代码时同轮同步 `CONTEXT.md`**: 代码地图过期是文档腐烂最常见的起点.
