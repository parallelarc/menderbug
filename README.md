# Review Bot

为 Mac mini 设计的自托管代码审查助手。一个 Docker 容器持续监听 GitHub PR 和 GitLab MR，在请求就绪或推送新提交时调用 Codex。默认只保存本地报告。

## 让你的 Agent 安装

把下面这段话发给能操作这台 Mac 的编程 Agent，附上要监听的 GitHub 或 GitLab 仓库链接。可以一次给多个链接。

```text
请在这台 Mac 上安装 Review Bot，项目地址是 https://github.com/parallelarc/review-bot
按仓库根目录的 INSTALL.md 完成配置、启动和验收。监听我提供的仓库，缺少链接时问我。
只保存本地报告，跳过草稿。需要登录或授权时提醒我，不要在聊天中索要密钥。
完成后告诉我哪些仓库已就绪、报告存在哪里。
```

Agent 会检查 Docker 和 Codex 登录、查询仓库编号，并验证每个仓库的监听状态。安装完成后，Agent 可以退出，Docker 容器会继续监听。首次接入时，已有请求用作基线。后续符合条件的 PR、MR 或追加提交会触发审查。

**数据与权限**　审查会把差异、选中的代码和文档、历史问题摘要及测试结果发送给 Codex。请只接入允许这样处理的仓库。令牌通过本机安全输入或指定的文件提供。默认不开入站端口、不执行目标仓库代码、不发布评论。

[Agent 安装指南](INSTALL.md) · [仓库配置](docs/configuration.md) · [可选测试](docs/checks.md) · [升级与排查](docs/operations.md) · [源码导览](docs/architecture.md)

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

服务在容器内使用 [OpenAI review-agent 官方技能](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md)和 `high` 推理档位。审查器使用只读沙箱，关闭 Shell、插件和联网搜索。仓库令牌不会传给 Codex 子进程。

## 后续维护

也可以让 Agent 维护服务。例如「再接入这个仓库，保留原来的设置」或「等当前审查结束，更新到主分支最新版本并验证所有仓库」。要开启自动评论，请说明目标仓库和发布账号。

## 仓库导航

| 目录 | 内容 |
| --- | --- |
| [examples/](examples/) | 环境变量、项目和测试配置模板 |
| [docs/](docs/) | 配置、部署、维护与源码导览 |
| [src/review_bot/](src/review_bot/) | 容器入口、平台接入、自动审查与评论发布 |
| [tests/](tests/) | Review Bot 自身的[回归测试](docs/architecture.md#项目回归测试) |
| [docker/](docker/) | 常驻镜像、临时测试镜像与依赖准备工具 |

已有安装保留原来的配置和数据目录，升级步骤见[运维指南](docs/operations.md#更新服务)。
