# Agent 提示词与 Twin 工作流 Skill 模板

本目录保存面向 Agent 的两份配套文案模板, 供在新环境 (如工作开发机) 部署 `tiny-a2a-3` 后按需审阅并安装到本机全局配置中:

1. **[AGENTS_SNIPPET.md](AGENTS_SNIPPET.md)** -- `AGENTS.md` / `GEMINI.md` 全局规则注入片段:
   - 双宿主通用文案 (不绑定单一宿主视角), 可直接追加进 Antigravity 的全局用户规则 (`~/.gemini/AGENTS.md`) 以及 Codex 的 `~/.codex/AGENTS.md`.
   - 作用: 让所有会话知晓本机 `a2a` 通信内核, 收到 `[a2a]` 来信时的主送/抄送/拍档回信礼仪, 后台长任务自我唤醒用法, 以及 `a2a twin` 的入口概念.

2. **[skills/twin-workflow/SKILL.md](skills/twin-workflow/SKILL.md)** -- Gemini (`agy`) <-> GPT (`codex`) 双子结对协作 Skill:
   - 标准 `SKILL.md` 格式, 兼顾主动发起方 (Gemini) 与受邀结对方 (GPT) 双重视角.
   - 双宿主均支持目录级软链 (`soft-link`), 推荐直接软链到 `release/` 常驻目录下的模板, 后续仓库更新同步到 `release/` 后全局自动生效:
     ```bash
     mkdir -p ~/.gemini/config/skills ~/.codex/skills
     ln -sfn /path/to/tiny-a2a-3/release/templates/skills/twin-workflow ~/.gemini/config/skills/twin-workflow
     ln -sfn /path/to/tiny-a2a-3/release/templates/skills/twin-workflow ~/.codex/skills/twin-workflow
     ```
