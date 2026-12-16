# Review Bot

为 Mac mini 设计的自托管代码审查助手。一个 Docker 容器持续监听 GitHub PR 和 GitLab MR，在请求就绪或推送新提交时调用 Codex。默认只保存本地报告。

[快速开始](#快速开始) · [仓库配置](docs/configuration.md) · [可选测试](docs/checks.md) · [升级与排查](docs/operations.md) · [源码导览](docs/architecture.md)

## 审查流程

- **发现变更**　跳过草稿。默认只审查同仓库分支，外部 Fork 需要[按提交授权](docs/configuration.md#来源与排队)。
- **自动审查**　首次全量审查，后续结合历史意见审查增量。排队时只保留同一请求的最新提交。
- **跟踪问题**　启用[自动发布](docs/configuration.md#自动审查与发布)后，更新同一条汇总评论，在代码行讨论具体问题。确认修复后将提交与依据写回原评论，自动解决讨论。

| 运行模式 | 默认静态审查 | 增强模式 |
| --- | --- | --- |
| 部署 | [compose.yaml](compose.yaml) | 再叠加 [compose.checks.yaml](compose.checks.yaml) |
| 审查、历史、行内评论 | 支持 | 支持 |
| 执行仓库代码 | 不执行 | 仅针对已配置的仓库启动临时测试容器 |
| Docker CLI、引擎套接字 | 无 | 有，仅测试调度进程需要引擎权限 |
| 入站端口 | 默认无 | 默认无 |

**数据边界**　凭证、仓库快照、报告和日志保存在本机。审查时，差异、选中的源码和文档、历史问题摘要及测试结果会发送到模型服务。请确认仓库允许这种处理方式。审查器使用只读沙箱，关闭 Shell、插件和联网搜索，不把仓库令牌传给 Codex 子进程。避免把秘密写入源码和测试输出。启用自动发布后，选定的意见还会发到对应平台。

## 快速开始

准备好能运行 Linux 容器的 Docker 和支持 `--wait` 的 Compose V2 或更高版本，以及已登录的 Codex 文件 `~/.codex/auth.json`。支持 ARM64 和 AMD64，宿主机无需安装 Python。以下命令在仓库根目录执行。

### 1. 选择平台

```sh
./bot init github
```

接入 GitLab 时改用 `./bot init gitlab`。`init` 只创建缺少的文件，权限为 `600`。重复执行会保留现有内容。接入多个平台时，在同一份配置中[追加仓库](docs/configuration.md)。

### 2. 填写仓库信息

- 在 `projects.toml` 替换仓库路径和数字 `project_id`。首次使用保留 `publish = false`，只生成本地报告。
- 在 `.env` 按需填写[GitHub 令牌](docs/configuration.md#github)或 [GitLab 主机和项目令牌](docs/configuration.md#gitlab)，令牌变量名末尾的编号须与仓库一致。公开 GitHub 仓库可匿名读取。登录文件在其他位置时设置 `CODEX_AUTH_FILE` 为绝对路径。

### 3. 启动

```sh
./bot up
```

首次构建会下载并校验固定版本的 [OpenAI review-agent 官方技能](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md)。容器只读挂载登录文件，审查使用 `high` 推理档位。启动前自动检查配置、登录和各仓库连接，随后等待容器健康。只做检查可用 `./bot check`。

用 `./bot status` 查看健康状态。运行 `docker compose logs -f --tail 50 review-bot`，每个仓库应出现一条 `READY`。首次连接默认把已有请求作为基线。此后创建非草稿请求、将草稿转为就绪或推送新提交，查看 `REVIEW_START`、`REVIEW_DONE` 和 `reports/` 下的报告。

退出日志查看不会停止服务。停止服务使用 `docker compose down`。

## 仓库导航

| 目录 | 内容 |
| --- | --- |
| [examples/](examples/) | 环境变量、项目和测试配置模板 |
| [docs/](docs/) | 配置、部署、维护与源码导览 |
| [src/review_bot/](src/review_bot/) | 容器入口、平台接入、自动审查与评论发布 |
| [docker/](docker/) | 常驻镜像、临时测试镜像与依赖准备工具 |

已有安装保留原来的配置和数据目录，升级步骤见[运维指南](docs/operations.md#更新服务)。
