# Review Bot

**中文** · [English](README.en.md)　|　[审查示例](docs/review-example.md) · [安装指南](INSTALL.md) · [安全说明](SECURITY.md)

Review Bot 是为 Mac mini 设计的个人自托管代码审查助手。把仓库链接交给你的编程 Agent，它负责安装和验收。之后，一个 Docker 容器就能持续监听多个 GitHub.com 和 GitLab 仓库，在 PR 或 MR 就绪、追加提交时调用 Codex 审查。

**默认只保存本地报告**，不执行目标仓库的代码，也不发布评论。你可以保留原来的 CI，无需开放入站端口。

## 让你的 Agent 安装

把下面这段话发给能操作这台 Mac 的 Agent，附上要监听的仓库链接。服务仅通过 Docker Compose 部署，需要可用的 Codex 登录。公开的 GitHub 仓库可匿名读取，私有 GitHub 仓库和 GitLab 项目需要[配置访问令牌](docs/configuration.md)。

```text
请在这台 Mac 上安装 https://github.com/parallelarc/review-bot
按仓库根目录的 INSTALL.md 完成配置、启动和验收。
只接入我提供的仓库，缺少链接时问我。已有配置和数据请保留。
新仓库跳过草稿，只做静态审查，报告保存在本地，不发布评论。
需要登录或授权时提醒我，不要在聊天中索要密钥。
完成后告诉我哪些仓库已就绪，以及到哪里查看报告。
```

**数据会发往哪里？** 监听器、Git 缓存和报告保存在你的 Mac 上。审查时，Codex 会收到差异、选中的代码和文档、历史问题摘要，以及已配置的测试结果。请只接入允许这样处理的仓库。

安装完成后可以关闭 Agent。让 Mac 保持唤醒、联网并运行 Docker。首次同步会把已有请求记为基线。接入后，在同仓库分支上新建一个非草稿请求，或给已有的非草稿请求推送新提交。审查完成后，到安装目录的 `reports/` 下查看中文 Markdown 报告。

## 审查流程

| 发生了什么 | Review Bot 如何处理 |
| --- | --- |
| 新建 PR 或 MR | 默认只审查同仓库分支。草稿转为就绪后审查最新版本。Fork 需要[按提交授权](docs/configuration.md#来源与排队)。 |
| 首次审查 | 从合并基准开始，结合仓库的 `AGENTS.md`、相关代码和说明卡审查完整差异。 |
| 追加提交 | 对照上次审查的提交和历史问题，只审查增量。合并基准改变时重新全量审查。排队时只保留最新提交。 |
| 确认修复 | 启用评论后，在原行内评论中写入修复提交和依据，权限允许时自动解决讨论。 |

GitLab 使用出站 WebSocket 订阅和定期同步。GitHub 默认每五分钟同步一次，也可配置 [Webhook](docs/configuration.md#可选的-github-webhook)。审查使用 [OpenAI Codex 的 review-agent 技能](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md)和 `high` 推理档位。

## 审查意见长什么样

下面是虚构的行内评论节选。启用[自动发布](docs/configuration.md#自动审查与发布)后，每个请求保留一条汇总评论，能定位到差异行的问题会单独开讨论。

> **[P2] 空列表会触发除零错误**
>
> 传入空列表时，分母为零，调用方拿不到约定的 `None`。
>
> **建议**　在计算平均值前先处理空列表。

[查看首次报告、汇总评论和修复后的原讨论](docs/review-example.md)

## 后续维护

可以直接告诉 Agent「再接入这个仓库，保留其他设置」或「等当前审查完成，更新到主分支并验证所有仓库」。自动发布和执行测试可以分别开启。开启评论时，请指定仓库和发布账号。

- [仓库与权限](docs/configuration.md) · [升级与排查](docs/operations.md)
- [可选的容器测试](docs/checks.md)会执行目标代码，测试调度进程需要 Docker 引擎权限。仅对可信仓库启用。

## 参与开发

[贡献指南](CONTRIBUTING.md) · [源码导览](docs/architecture.md) · [配置示例](examples/) · [回归测试](docs/architecture.md#项目回归测试) · [报告安全问题](SECURITY.md)

Review Bot 采用 [MIT 许可证](LICENSE)。
