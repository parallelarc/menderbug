# 升级与排查

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [本地数据](#本地数据) · [更新服务](#更新服务) · [运行状态与故障排查](#运行状态与故障排查)

可直接让本机 Agent 检查或更新已有服务。以下命令在原部署目录执行。首次部署参见[安装指南](../INSTALL.md)。

## 本地数据

| 位置 | 用途 |
| --- | --- |
| `.env`、`projects.toml`、`checks.toml` | 本机凭证、项目设置和测试策略，仅当前用户可读写（权限 `600` 或 `400`） |
| `state/` | 扫描状态、待办队列和 Git 裸仓库，可用 `MENDERBUG_DATA` 指定 |
| `reports/` | 按项目、请求和提交归档的审查报告、Issue 记录、待发意见和发送凭证 |
| `logs/` | 轮转的 `events.log` 和 `alerts.log`，可用 `MENDERBUG_LOGS` 指定 |
| `trusted-deps/` | 按项目与锁摘要归档的可信离线依赖输入（权限 `700`） |

Linux 上请先以配置文件所属的普通用户创建可写目录，确保容器用户能访问对应的挂载。不要让两个实例共用同一 `state/` 目录同时运行。

开发和审查各有 4 个并发名额。日志中的 `ISSUE_WORKERS_STARTED` 和 `REVIEW_WORKERS_STARTED` 会显示各自启动的线程数。常驻服务的内存上限为 4 GiB，包含按需使用的 3 GiB 临时目录，最多允许 384 个进程和线程。一次性容器另计资源。Agent 打包、候选工作区和测试归档使用已有状态卷内的私有 scratch 目录，请为并发检出和归档预留磁盘空间。任务结束自动清理，异常残留的候选工作区在下次持锁启动后清理。遇到文件名大小写冲突时回退到 Linux 临时目录。静态审查的完整差异上限为 8 MiB，差异通过有界管道读取。超限时记录 REVIEW_OVERSIZE，相同提交和比较范围不再重复执行静态审查。缩小变更或切换到允许的 Agent 模式后可重新审查。多个大仓库同时测试时可用 `docker stats` 查看实际占用。

## 更新服务

等当前审查和 Issue 任务完成后，在原部署目录执行以下命令，保留相同的 Compose 项目名和数据路径：

```sh
git pull --ff-only
docker compose run --rm --build preflight && \
  docker compose up -d --no-deps --no-build --force-recreate --remove-orphans --wait menderbug
```

只修改配置、更新 Codex 登录文件或轮换令牌时，直接执行后两行预检与重建命令即可。它会先构建镜像并在一次性 `preflight` 容器中运行 `--check`；若构建或预检失败，命令会直接退出，不会替换正在运行的 `menderbug` 容器。预检通过后，`--force-recreate` 会重新绑定更新后的单文件挂载（如替换后的 `.env`）并等待健康检查通过。使用 Webhook 时，在 `.env` 中保留 `COMPOSE_FILE=compose.yaml:compose.webhook.yaml`。

**轮换过期密钥（`--replace`）**　更换到期的仓库令牌、Webhook 密钥或飞书密钥时，无需手动编辑 `.env`，加 `--replace` 从标准输入原子更新对应键后再执行上面的预检与重建命令：

```sh
docker compose run --rm -T secret token --replace github 67890 < /private/path/new-github-token
docker compose run --rm -T secret token --replace gitlab 12345 < /private/path/new-gitlab-token
docker compose run --rm -T secret token --replace gitlab-service 24680 < /private/path/new-service-token
docker compose run --rm -T secret webhook --replace github 67890 < /private/path/new-webhook-secret
docker compose run --rm -T secret feishu --replace app-secret github 67890 < /private/path/new-feishu-secret
```

## 运行状态与故障排查

```sh
docker compose ps menderbug
docker compose run --rm --build preflight
docker compose logs --tail=50 menderbug
```

- 按[验收步骤](../INSTALL.md#验收)确认 `menderbug` 容器处于 `healthy` 状态并逐个核对仓库。排错时只提取相关状态和错误类型，避免把完整日志或凭证送入聊天。
- `preflight`（`--check`）检查配置文件权限、仓库身份和请求读取。开启 `"review"` 或 `"issues"` 时还会校验内置技能与本地 Codex 登录状态；开启 `"issues"` 或 `review_mode = "agent"` 时会额外拉起一次性断网自检容器核验 Codex 运行时（`codex`、`codex-code-mode-host`、`rg`）与目录权限；配置了 `use_uv_lock = true` 的仓库若默认分支 `uv.lock` 缺少对应依赖镜像会输出提示命令。预检不会启动常驻监听、调用模型、执行目标仓库测试或发布评论。
- 如果构建技能失败，检查 Docker 构建环境能否访问 `raw.githubusercontent.com`，不要跳过摘要校验。若登录文件缺失或不可读，确认 `CODEX_AUTH_FILE` 指向有效的登录文件（默认 `~/.codex/auth.json`）。模型代理通过 `CODEX_HTTPS_PROXY` 配置。
- 共享服务账号的令牌按用户 ID 轮换一次，所有引用该账号的项目会一起切换。遇到 `gitlab_service_account_mismatch` 时，核对 GitLab GraphQL 的 `currentUser.type`、账号状态和 `gitlab_service_account_id`。遇到 `gitlab_service_account_access` 时，检查该账号在报错项目中的角色。
- 若仓库检查失败，核对项目路径、数字编号、`github_bot_login`、`GITLAB_HOST`、令牌变量后缀和账号权限。确认 `.env`、`projects.toml` 与 `checks.toml` 归当前用户独占且无符号链接或硬链接，必要时执行 `chmod 600 .env projects.toml checks.toml`。
- 指派后若未开始工作，确认已将该开放、非草稿请求指派（Assign）给预检输出显示的机器人账号，并检查 `logs/events.log` 中是否有 `DRAFT_SKIPPED`、`UNASSIGNED_SKIPPED` 或 `SOURCE_SKIPPED`。
- `publication_busy` 表示等待同一请求的发布锁超过 180 秒。异常退出可能留下 `.publishing`。停止服务，确认无发布任务后，仅用 `rmdir` 移除该请求目录下的空锁目录，再重启并核对评论。
- 常驻容器上限为 1 CPU、4 GiB 内存（含按需使用的 3 GiB 临时目录，供 Agent 输入和打包使用），每个临时测试或 Issue 容器上限为 3 CPU、4 GiB 内存。建议在 Mac mini 上开启 Docker 运行环境的登录自启，服务按 `unless-stopped` 策略恢复。手动停掉（`docker compose stop menderbug`）后需重新执行 `up` 启动。


## 会话恢复与清理

- 监听器在已有私有状态卷的 `sessions/` 下按平台、项目 ID、任务类型和编号保存会话。GitHub 使用 `github-<项目 ID>`，GitLab 使用数字 ID。开发跟随 Issue，审查跟随 PR/MR。Fork 始终执行临时静态审查。启用前的任务只能用平台记录重建，无法找回此前未保存的原会话。
- 文件含必要的 Codex 会话元数据。开发历史保留任务输入和最终回答，可能含私有代码与讨论。审查历史仅保留提交版本、结论及问题数量和状态，每轮重新获取可见讨论，避免回放已撤销的内容。请按源码的权限保护状态卷。命令记录、工具输出、私有推理、登录文件和整个 Codex 主目录不进入检查点。每份记录最多 8 MiB。恢复只导入当前任务的记录，每次执行前及提交检查点前重新核对平台状态。
- 等待回复或验收时不保留工作区。取消指派或转为草稿会暂停。发生超时、中断或重启时，`SESSION_UNSAVED` 表示工作区未保存，下次从上一个有效检查点和最新源码恢复。首次执行中断尚无检查点时需从平台证据重新开始。只有已单独保存的补丁或已推送提交可恢复代码改动。
- `session_*_manual_rebuild_required` 表示记录缺失、格式损坏、版本不兼容、敏感内容或恢复身份不符。先暂停任务，确认平台上的最新提交和讨论，停止服务，再由维护者移走该任务同名的 `.json` 与 `.started` 文件并妥善保管。重启后按原指派和暂停恢复规则重新触发，服务将建立新会话。不要导入其他任务的文件。
- 每次扫描至多核对一份超过 30 天未使用或未核对的记录。仍开放或暂停的任务继续保留。确认 Issue 关闭、PR/MR 关闭或合并后分别清理。提前重新打开时可续接保留的会话，清理后再次触发会建立新会话。平台不可用或项目移出配置时无法自动确认终态。
