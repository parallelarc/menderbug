# 安全说明

Menderbug 专为个人开发者在受控主机（如 Mac mini）上自动化处理可信仓库设计，采用**「受控读入 + 沙箱执行 + 受控写出」**三层隔离防止提示词注入与越权操作。

## 1. 物理级防提示词注入（白名单主控串）

- **不向模型直接暴露不可信评论**：Agent 不会运行 `gh` / `glab` 裸读线上页面。所有需求与讨论只能通过免安装脚本 `mb.py context` 向本地协调器获取。
- **严格白名单过滤**：协调器仅提取 `projects.toml` 中 `trusted_users` 白名单成员以及本服务已登记的 `Dev Agent` / `Review Agent` 发言；任何非白名单路人评论在进入模型上下文前即被物理丢弃。
- **非白名单作者防护**：若公开仓库的某个 Issue 由非白名单账号创建，即便被误指派给机器人，其原始标题与正文也会被自动隐藏，直到白名单维护者在评论区亲自下达指令；非白名单作者的外部/Fork PR 一律不自动检出与执行。

## 2. 执行与凭证隔离

- **无令牌工作区与净化环境变量**：远端 Git 同步与推送均由协调守护进程在本地裸仓库缓存上通过临时 HTTP 头完成；Agent 所在的独立工作区（`state/worktrees/`）仅指向本地裸仓库，`.git/config` 与 `codex app-server` 子进程环境变量中均剥离平台访问令牌与 SSH Agent 套接字。
- **原生 Seatbelt 读隔离沙箱**：通过 `codex app-server` 启动与恢复的会话强制绑定自定义权限档案 `permissions.menderbug`（基于 `:workspace`，默认 `network.enabled = false`），对守护进程 `.env`、`projects.toml`、`state/`（含 `tasks/`、`repos/` 及其他任务工作区/信箱）、`logs/` 以及宿主 `~/.ssh`、`~/.config/gh`、`~/.config/glab-cli`、`~/.codex/auth.json` 等敏感路径施加内核级 `deny` 读拒绝；仅开放当前任务工作区（`.git/` 保持只读保护）及 `.git/menderbug-mailbox` 指向的当前任务专属文件信箱。
- **最小角色权限**：
  - 不提供任何自动合并（Merge）接口，主分支合并权始终保留给人类（建议在 GitHub / GitLab 开启默认分支保护）；
  - `Review Agent` 检出独立只读提交快照，协调器拒绝其执行 `deliver` 或 `--push`；
  - `Dev Agent` 仅允许推送任务绑定的特性分支，拒绝直接推送默认分支。

## 3. 令牌管理

- `.env` 强制校验 `0600` 私有权限，由 `config.parse_dotenv` 纯文本逐行解析，绝不作为 Shell 脚本执行。
- 所有协调器错误输出与上下文文本均经过 `redact_secrets` 脱敏，防止已知密钥或 `ghp_` / `github_pat_` / `glpat-` / `sk-` 模式外泄。
