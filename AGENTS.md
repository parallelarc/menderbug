# Menderbug 工程约定

## 安装与维护任务

当用户要求安装、接入仓库、换密、升级或排查本机服务时，先读根目录的 [INSTALL.md](INSTALL.md)，在宿主机直接使用 Python 3.11+ 与本机 `codex` CLI 操作并验证结果。用户提供仓库链接，Agent 负责识别编号、配置和验收。只在缺少必要信息、登录或权限时请求用户介入。代码开发、阅读和审查任务不触发安装。

## 产品范围

为 Mac mini 上的个人开发者提供轻量、常驻的自动代码审查与 Issue 处理守护进程。零第三方 Python 依赖，直接通过本机 `codex app-server` 驱动持久化的原生 Codex 会话（在桌面端 `Codex.app` 中实时可见、保留本机 Skills 与子 Agent 能力）。PR/MR 与 Issue 均只在指派（Assign）给机器人账号时触发（接手点 `👀`，提交动作点 `🚀`）。`--check` 仅做只读预检诊断。合并始终由人类完成。

## 目录约定

[源码导览](docs/architecture.md) 标明各模块的职责。源码全部位于 `src/menderbug/`：
- `config.py`：`projects.toml` 与 `.env`（`0600` 权限）严格解析及敏感凭证脱敏；
- `providers.py`：GitHub 与 GitLab 统一 REST 适配层（含 `ETag` 缓存、分页与可选签名 Webhook）；
- `worktrees.py`：无凭证本地裸仓库缓存与 `Dev` / `Review` 独立克隆工作区；
- `codex_rpc.py`：直连本机 `codex app-server` 的 JSON-RPC 2.0 持久线程客户端；
- `coordinator.py`：单飞互斥 + `dirty` 信箱合并协调器、白名单主控串过滤、开发拒修挂起权与轮次硬熔断；
- `mb.py`：供 Codex Agent 在工作区内直接调用的免安装纯标准库脚本（`context` / `deliver` / `review` / `ask-human`）；
- `__main__.py`：守护进程、`--check` 预检与 `secret` 导密入口。

## 权限与防注入防扯皮原则

- **受控读入（物理防注入）**：Agent 运行在 Codex 原生 `[permissions.menderbug]` Seatbelt 沙箱中（继承 `:workspace`，默认 `network_access = false`，工作区 `.git/config` 与子进程环境变量均不含任何远端令牌，并显式 `deny` 守护进程的 `.env`、`projects.toml`、`state/`、`logs/` 及宿主用户凭证目录）。所有线上需求与主控串讨论只能通过 `mb.py context` 读取，协调器按 `trusted_users` 白名单物理过滤掉一切路人评论与非白名单作者的原始 Issue 标题及正文。
- **受控写出（角色最小权限）**：Agent 不直接持有平台令牌、不直接运行 `gh`/`glab` 或 `git push`，统一通过本地文件信箱调用 `mb.py`。系统不存在 `merge` 接口；`Review` 角色物理只读（拒绝 `deliver` 与 `--push`）；`Dev` 角色禁止直接推送默认主分支。
- **反扯皮双保险**：`Dev` 拥有对等的拒修挂起权（遇到过度设计或吹毛求疵的审查意见可直接 `mb.py ask-human [--push]` 停机交由维护者拍板）；外层强制执行 `max_rounds`（默认 3 轮）硬熔断，超限自动挂起等待人工裁决。
- **凭证保护**：禁止在源码、测试、日志或评论中暴露令牌。使用 `PYTHONPATH=src python3 -m menderbug secret token ... < /path/to/token` 从标准输入导入密钥，绝不在 Shell 中 `source .env`。

## 验证

在仓库根目录运行 `./tests/run`，与 GitHub Actions 使用同一套断网回归测试（`tests/test_*.py`）。变更用户可见行为时同步维护 [README.md](README.md)、[README.zh-CN.md](README.zh-CN.md)、[docs/](docs/) 和 [examples/](examples/)。
