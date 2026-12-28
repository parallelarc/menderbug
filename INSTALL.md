# 安装 Menderbug

这份指南写给能在目标 Mac / Linux 主机上执行命令、编辑文件的编程 Agent。收到安装请求后，**由你完成安装、配置和预检**；用户只需说明要接入的仓库链接与白名单账号，并在必要时提供令牌文件路径或完成本机 Codex 登录。

## 1. 检查本机环境

独立运行 Menderbug 需要以下环境：
- **Python 3.11+**（支持 `.venv/bin/python`、系统 `python3.11+` 或 `uv`）
- **Git**
- **Codex CLI**（已登录 `~/.codex/auth.json`，与桌面端 `Codex.app` 共享本机 `app-server`）

如需复用已运行的共享 Codex 服务，在守护进程所用的 Python 环境中安装可选包 `websockets`（提供 `websockets.sync.client.unix_connect`）。例如，已有项目虚拟环境时可运行 `uv pip install --python .venv/bin/python websockets`。连接方式和验收日志见[启动与预检](docs/operations.md#启动与预检)。

```sh
umask 077
git --version
codex --version
PYTHONPATH=src python3 -m menderbug secret init
```

*(若系统默认 `/usr/bin/python3` 版本低于 3.11，可使用 `.venv/bin/python` 或 `uv run --no-project python` 代替 `python3`。)*

`secret init` 会在当前目录创建权限为 `600` 的空 `.env`、`projects.toml` 以及权限为 `700` 的 `state/` 与 `logs/`，不会覆盖已有配置。

## 2. 根据链接配置仓库

先通过只读 API 核对仓库的数字 `project_id` 与规范路径（不要猜测编号）：
- **GitHub**：`GET https://api.github.com/repos/owner/repo` $\rightarrow$ 取 `id` 与 `full_name`，参考 [examples/github.toml](examples/github.toml)。
- **GitLab**：`GET https://gitlab.example.com/api/v4/projects/group%2Frepo` $\rightarrow$ 取 `id` 与 `path_with_namespace`，参考 [examples/projects.toml](examples/projects.toml)（并在 `.env` 中设置 `GITLAB_HOST`）。

在 `projects.toml` 中写入 `[[projects]]` 表，明确设置：
- `bot_login`：触发工作的指派目标账号（可以是个人主账号或独立机器人账号）；
- `trusted_users`：允许参与主控串讨论并唤醒 Agent 的人类白名单用户名列表；
- `features`：`["review", "issues"]`（或按用户授权只开 `["review"]`）。

## 3. 从标准输入导入令牌

请用户将细粒度仓库令牌（GitHub Fine-grained PAT 或 GitLab Project Access Token，仅限目标仓库、无需主分支合并权限）保存在本机私有文件中，通过标准输入导入（更新已有项加 `--replace`）：

```sh
PYTHONPATH=src python3 -m menderbug secret token github 67890 < /private/path/github-token
PYTHONPATH=src python3 -m menderbug secret token gitlab 12345 < /private/path/gitlab-token
PYTHONPATH=src python3 -m menderbug secret token gitlab-service 24680 < /private/path/service-token
```

切勿在聊天、命令行参数或日志中直接打印令牌或 `.env` 内容。

## 4. 预检与启动

先运行只读预检 `--check`（验证本机 `codex app-server` 握手、`.env` 权限、平台令牌身份与仓库编号匹配，不调用模型、不发评论）：

```sh
PYTHONPATH=src python3 -m menderbug --check
```

预检输出 `OK ...` 后即可启动常驻守护进程（可通过 `launchd`、`tmux` 或后台服务托管）：

```sh
PYTHONPATH=src python3 -m menderbug
```

启动后核对 `logs/menderbug.log` 中出现 `CODEX_CONNECTED` 与对应仓库的 `READY project=...` 即代表监听就绪。当 Issue 或 PR/MR 指派给机器人账号时，桌面端 `Codex.app` 侧边栏会实时出现 `[Dev] ...` 与 `[Review] ...` 原生会话。
