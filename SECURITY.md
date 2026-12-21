# 安全说明

[English](#english) · [中文首页](README.zh-CN.md)

## 私下报告安全问题

请勿在 Issue、PR、评论或附件中公开漏洞细节、复现代码、真实配置或审查报告。

- 如果本仓库提供 **Report a vulnerability**，请按 [GitHub 私密报告指南](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately)提交。
- 如果没有该入口，请通过已有的私密渠道联系维护者 [parallelarc](https://github.com/parallelarc)。没有联系方式时，可在 [Issues](https://github.com/parallelarc/menderbug/issues) 中只询问「请提供安全问题的私密报告渠道」，等确认渠道后再发送详情。

私密报告请注明受影响的提交、平台、运行模式、前置条件和影响，并用虚构数据给出最小复现步骤。即使私下报告也请移除令牌、登录文件、私有源码和个人信息。

## 使用时的权限与数据

- **共享 GitLab 身份**　共享令牌泄露会影响该账号可访问的所有项目。仅邀请服务账号加入需要的项目，按项目授予最低角色。服务会核对本机配置中的账号 ID 和平台返回的账号类型、状态及项目权限。独立权限边界应使用不同的账号和令牌。
- **审查数据与外部通知**　差异、选中的代码与文档、历史问题摘要、审查讨论与同仓库关联 Issue 摘录和测试结果会发给 Codex。讨论会过滤已知凭证格式，仍可能包含敏感信息。开启 `"feishu"` 能力的仓库还会将审查结论、问题标题与文件行号位置、Issue 澄清/交付/受阻摘要及仓库链接发往该仓库配置的飞书或 Lark 开放平台（`open.feishu.cn` 或 `open.larksuite.com`）。即使只保存本地报告，也请先确认仓库允许这样处理。提交内容和测试输出可能包含敏感信息。
- **本机凭证**　通过断网 `secret` 服务的标准输入提供令牌。保护 `.env`（含仓库令牌、Webhook 密钥及按项目隔离的 `FEISHU_*` 应用凭证）、`projects.toml`、`checks.toml`、Codex 登录文件、缓存、报告和日志。服务为 Codex 子进程单独构造环境，不传入仓库令牌或飞书密钥。审查使用只读沙箱，关闭 Shell、插件和联网搜索。
- **外部代码与隔离执行**　容器内监听进程与独立调度进程权限分离：只有调度进程持有 Docker 引擎套接字权限，监听进程无法访问 Docker 引擎。审查默认（`review_mode = "static"`）在关闭 Shell 的只读沙箱中运行，不执行目标仓库代码；配置[容器测试](docs/checks.md)的仓库会在断网、非特权、只读根文件系统的临时容器中执行测试（包括获准的 Fork 提交）。Fork 需要[对请求编号和完整提交 SHA 授权](docs/configuration.md#来源与排队)。开启 `"issues"` 能力或 `review_mode = "agent"`（深度探索式审查）的仓库会由调度进程拉起一次性、无 `.env`、无仓库令牌、无 Docker 套接字、只读根文件系统的隔离容器运行原生 `codex exec`，任务结束后立即销毁；但因容器内 Codex 需要访问模型接口，运行期间容器内包含临时 Codex 登录文件副本并开放出站网络（等价于在隔离容器内开放权限让 Codex 对仓库代码自由执行命令与探索）。**挂载引擎套接字本身具有宿主机风险**，请**仅对完全信任的仓库（例如开发者自己从零开始搭建、代码与协作者完全可控的项目）**开启容器测试、`review_mode = "agent"` 与 `"issues"`；获准的外部 Fork 请求即使在配置了 `review_mode = "agent"` 的仓库中也会自动回退为 `"static"` 只读沙箱。
- **发布评论**　开启前核对[发布账号和范围](docs/configuration.md#自动审查与发布)，并检查本地待发意见。生效后，范围内仍有效的排队意见也可能发布。

## English

[Home](README.md)

### Report a vulnerability privately

Keep vulnerability details, proof of concept code, real configuration and review reports out of issues, pull requests, comments and attachments.

- If **Report a vulnerability** is available for this repository, follow [GitHub’s private reporting guide](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately).
- Otherwise, use an existing private channel to contact [parallelarc](https://github.com/parallelarc). If you need one, ask only for a private security contact in [Issues](https://github.com/parallelarc/menderbug/issues). Wait for that channel before sharing details.

In private, include the affected commit, platform, deployment mode, prerequisites, impact and minimal steps using synthetic data. Leave out tokens, login files, private source code and personal information.

### Access and data

- **Limit shared GitLab access.** A leaked service account token can affect every project the account can access. Invite it only to the intended projects with the minimum role needed in each. Use separate accounts and tokens where projects require independent access controls.
- **Codex and configured notification endpoints receive review data.** Codex receives review and issue inputs even when reports stay local. Repositories with `"feishu"` enabled also send review verdicts, finding titles and file/line locations, issue clarification/delivery/block summaries, and repository links to the configured Feishu or Lark endpoint (`open.feishu.cn` or `open.larksuite.com`). Confirm that the repository permits sharing diffs, selected code and documentation, prior findings, review threads, linked issue excerpts and test results. Discussion excerpts can contain sensitive information even after known credential patterns are removed. Commits and test output can contain sensitive data.
- **Keep credentials private.** Import tokens from standard input via the network-disabled `secret` service. Protect `.env` (including repository tokens, webhook secrets, and per-project `FEISHU_*` app credentials), `projects.toml`, `checks.toml`, Codex login files, caches, reports and logs. The service builds a separate environment for Codex without repository or Feishu credentials. Reviews run in a read-only sandbox with shell tools, plugins and web search disabled.
- **External code and isolated execution**　The listener and broker run with separate privilege groups: only the broker has Docker socket group access, while the listener cannot access the Docker engine. Default reviews (`review_mode = "static"`) run in a shell-disabled read-only sandbox and skip executing repository code unless [container tests](docs/checks.md) are configured in `checks.toml`, which run inside network-disabled, unprivileged, read-only disposable containers (including approved fork commits). A fork needs [approval for the request number and full commit SHA](docs/configuration.md#来源与排队). Repositories with `"issues"` or `review_mode = "agent"` (agentic codebase-exploration review) enabled run native `codex exec` inside a disposable, read-only container with no `.env`, repository tokens, or Docker socket mounted; note that because Codex executes commands inside that container with outbound API access, the disposable container holds a temporary copy of the Codex login (`auth.json`) for the duration of the run before being destroyed. **Mounting the Docker socket carries host-level risk**; enable container tests, `review_mode = "agent"`, and `"issues"` **only for fully trusted repositories (such as projects you built from scratch where all code and contributors are completely trusted)**. Approved external fork requests automatically fall back to `"static"` mode even when `review_mode = "agent"` is configured.
- **Before publishing**, check the [account and scope](docs/configuration.md#自动审查与发布) and inspect pending comments. Eligible queued comments can be posted when the change takes effect.
