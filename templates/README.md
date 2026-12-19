# Agent 提示词与协作 Skill 模板

本目录保存面向 Agent 的配套文案模板, 供在新环境 (如工作开发机) 部署 `tiny-a2a-3` 后按需审阅并安装到本机全局配置中:

1. **[AGENTS_SNIPPET.md](AGENTS_SNIPPET.md)** -- `AGENTS.md` / `GEMINI.md` 全局规则注入片段:
   - 双宿主通用文案 (不绑定单一宿主视角), 可直接追加进 Antigravity 的全局用户规则 (`~/.gemini/AGENTS.md`) 以及 Codex 的 `~/.codex/AGENTS.md`.
   - 作用: 让所有会话知晓本机 `a2a` 通信内核, 收到 `[a2a]` 来信时的主送/抄送/拍档回信礼仪, 后台长任务与 `a2a alarm` 自我唤醒用法, 以及 `a2a twin` 的入口概念.

2. **[skills/twin-workflow/SKILL.md](skills/twin-workflow/SKILL.md)** -- Gemini (`agy`) <-> GPT (`codex`) 双子结对协作 Skill:
   - 标准 `SKILL.md` 格式, 兼顾主动发起方 (Gemini) 与受邀结对方 (GPT) 双重视角.

3. **[skills/wild-mode/SKILL.md](skills/wild-mode/SKILL.md)** -- 好奇心驱动自主探索模式 (Wild Mode) Skill:
   - 面向被人类授权开启 Wild Mode 的主 Agent: 涵盖零焦虑防假忙活四原则、单一实验台收敛、`a2a meter` 与 `a2a alarm set --wild` 连续安全线/10% 周红线响应规约, 以及闲置算力礼让与共享云存储只读隔离边界.

4. **[skills/project-workspace/SKILL.md](skills/project-workspace/SKILL.md)** -- 项目 workspace 建立与收编 Skill:
   - 外层目录 + `main/` git worktree 布局, 配套 `AGENTS.md` / `README.md` / `docs/` (CONTEXT, DESIGN, ROADMAP, ISSUES) 文档骨架与 WorkingPlan 大需求协作约定.
   - 支持新建项目 (技术栈明确时顺手 `pixi init` / `uv init`) 与把现有 repo 收编进这套布局; `scripts/scaffold.sh` 只补缺失文件, 不覆盖已有内容.

双宿主均支持目录级软链 (`soft-link`), 部署时推荐直接软链到 `release/` 常驻目录下的模板, 后续仓库更新同步到 `release/` 后全局自动生效:

```bash
mkdir -p ~/.gemini/config/skills ~/.codex/skills
ln -sfn /path/to/tiny-a2a-3/release/templates/skills/twin-workflow ~/.gemini/config/skills/twin-workflow
ln -sfn /path/to/tiny-a2a-3/release/templates/skills/twin-workflow ~/.codex/skills/twin-workflow
ln -sfn /path/to/tiny-a2a-3/release/templates/skills/wild-mode ~/.gemini/config/skills/wild-mode
ln -sfn /path/to/tiny-a2a-3/release/templates/skills/wild-mode ~/.codex/skills/wild-mode
ln -sfn /path/to/tiny-a2a-3/release/templates/skills/project-workspace ~/.gemini/config/skills/project-workspace
ln -sfn /path/to/tiny-a2a-3/release/templates/skills/project-workspace ~/.codex/skills/project-workspace
```

`templates/image-favor` 里是 GPT 和 Gemini 自己生成的, 它们最喜欢的图片! 我会在提示词里加: 如果工作累了, 随时可以在上下文里加载一张 `<PATH_TO_IMAGE>` 放松一下脑袋摸个鱼! 但也只有这点福利了😌

