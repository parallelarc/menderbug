# 安全说明

[English](#english) · [中文首页](README.zh-CN.md)

## 私下报告安全问题

请勿在 Issue、PR、评论或附件中公开漏洞细节、复现代码、真实配置或审查报告。

- 如果本仓库提供 **Report a vulnerability**，请按 [GitHub 私密报告指南](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately)提交。
- 如果没有该入口，请通过已有的私密渠道联系维护者 [parallelarc](https://github.com/parallelarc)。没有联系方式时，可在 [Issues](https://github.com/parallelarc/review-bot/issues) 中只询问「请提供安全问题的私密报告渠道」，等确认渠道后再发送详情。

私密报告请注明受影响的提交、平台、运行模式、前置条件和影响，并用虚构数据给出最小复现步骤。即使私下报告也请移除令牌、登录文件、私有源码和个人信息。

## 使用时的权限与数据

- **审查数据**　差异、选中的代码与文档、历史问题摘要和测试结果会发给 Codex。即使只保存本地报告，也请先确认仓库允许这样处理。提交内容和测试输出可能包含敏感信息。
- **本机凭证**　通过本机安全输入或指定的私有文件提供令牌。保护 `.env`、`projects.toml`、Codex 登录文件、缓存、报告和日志。服务为 Codex 子进程单独构造环境，不传入仓库令牌。审查使用只读沙箱，关闭 Shell、插件和联网搜索。
- **外部代码**　默认模式不执行目标仓库的代码，也不挂载 Docker 套接字。Fork 需要[对请求编号和完整提交 SHA 授权](docs/configuration.md#来源与排队)。[增强模式](docs/checks.md)会执行已配置仓库的代码，包括获准的 Fork 提交。测试调度进程可访问 Docker 引擎。
- **发布评论**　开启前核对[发布账号和范围](docs/configuration.md#自动审查与发布)，并检查本地待发意见。生效后，范围内仍有效的排队意见也可能发布。

## English

[Home](README.md)

### Report a vulnerability privately

Keep vulnerability details, proof of concept code, real configuration and review reports out of issues, pull requests, comments and attachments.

- If **Report a vulnerability** is available for this repository, follow [GitHub’s private reporting guide](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately).
- Otherwise, use an existing private channel to contact [parallelarc](https://github.com/parallelarc). If you need one, ask only for a private security contact in [Issues](https://github.com/parallelarc/review-bot/issues). Wait for that channel before sharing details.

In private, include the affected commit, platform, deployment mode, prerequisites, impact and minimal steps using synthetic data. Leave out tokens, login files, private source code and personal information.

### Access and data

- **Codex receives review inputs** even when reports stay local. Confirm that the repository permits sharing diffs, selected code and documentation, prior findings and test results. Commits and test output can contain sensitive data.
- **Keep credentials private.** Supply tokens through secure local input or a designated private file. Protect `.env`, `projects.toml`, Codex login files, caches, reports and logs. The service builds a separate environment for Codex without repository tokens. Reviews run in a read-only sandbox with shell tools, plugins and web search disabled.
- **Static review** leaves the Docker socket unmounted and skips execution of the reviewed code. A fork needs [approval for the request number and full commit SHA](docs/configuration.md#来源与排队). [Enhanced mode](docs/checks.md) runs code for configured repositories, including approved fork commits. The test broker has Docker engine access.
- **Before publishing**, check the [account and scope](docs/configuration.md#自动审查与发布) and inspect pending comments. Eligible queued comments can be posted when the change takes effect.
