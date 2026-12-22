<p align="center">
  <img src="docs/assets/menderbug-banner.gif" width="680" alt="Menderbug">
</p>

<h1 align="center">Menderbug</h1>

<p align="center">
  <a href="https://github.com/parallelarc/menderbug/actions/workflows/tests.yml"><img src="https://github.com/parallelarc/menderbug/actions/workflows/tests.yml/badge.svg?branch=main" alt="主分支测试"></a>
  <a href="INSTALL.md"><img src="https://img.shields.io/badge/Compose-1769aa?logo=docker&amp;logoColor=white" alt="Docker Compose"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-586575" alt="MIT 许可证"></a>
</p>

<p align="center">
  <strong>让 Codex 自动审查 PR 并处理 Issue</strong><br>
  在 Mac mini 上用一个 Docker 容器监听多个 GitHub 和 GitLab 仓库，无需修改 CI。
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
  &nbsp; | &nbsp;
  <a href="#审查-pr-与-mr">审查 PR</a> · <a href="#处理-issue">处理 Issue</a> · <a href="#快速开始">快速开始</a> · <a href="docs/configuration.md">配置指南</a>
</p>

> *“修修标志牌，补补灯柱，要我说让它们坏吧！修得越多，我的手艺就越精湛。我有时候真怀疑，整个圣巢还有哪只虫子能比我更快乐。”*
> —— 《空洞骑士》[维修虫的日记](https://hkss.huijiwiki.com/wiki/%E7%BB%B4%E4%BF%AE%E8%99%AB)（[Hollow Knight Wiki](https://hollowknight.wiki/w/Menderbug)）

无需接入仓库 CI。只有将开放中的 PR / MR 或 Issue 指派（Assign）给机器人账号时，Menderbug 才会在入队时点上 `👀` 开始工作，发完评论或提完 PR 后点上 `🚀`；取消指派立即停止排队与发布。

按仓库启用 [`auto_assign = true`](docs/configuration.md#自动指派) 后，Menderbug 会在创建 PR/MR 时指派给自己的账号。GitHub 上，该账号通过网页或命令行提交的同仓库新 PR 也会自动指派。人工取消后不会重新指派。

## 审查 PR 与 MR

<img align="right" src="docs/assets/states/04-review.gif" width="88" alt="">

首次审查从合并基准检查完整差异，后续推送只对比上次已审提交。在这个[示例 PR](docs/review-example.md) 中，作者推送新提交后，Codex 对照原问题验证了修复：

> **P2 · 空列表会触发除零错误** · [`stats.py:3`](docs/review-example.md#首次提交)
>
> `average([])` 应当返回 `None`，实际却抛出 `ZeroDivisionError`。
>
> ```diff
> +    if not values:
> +        return None
>      return sum(values) / len(values)
> ```
>
> **已修复 · [`33333333`](docs/review-example.md#修复提交)**　遇到空列表时，函数会在执行除法前返回 `None`。

每次审查都会重新读取审查意见、开发者回复和同仓库明确关联的 Issue 讨论。Codex 对照当前代码和测试核实各方说法，引用影响结论的讨论，避免重复已有意见。单独发表评论不会触发审查。

审查默认（`review_mode = "static"`）在禁用 Shell 的只读沙箱中运行，只生成**本地 Markdown 报告**；对于**完全信任的仓库（如自己从零开始搭建的项目）**，也可开启 [`review_mode = "agent"`](docs/configuration.md#自动审查与发布)，在无仓库令牌的一次性隔离容器内允许 Codex 自由检索全库调用方与验证边界。开启[自动发布](docs/configuration.md#自动审查与发布)后，每个请求保留一条汇总评论，具体问题标在对应代码行；核实修复后在原讨论补充提交与依据，权限允许时自动解决讨论。

当前提交通过[容器测试](docs/checks.md)且报告中只有一组完整的 unittest 结果时，审查摘要会显示通过数，有跳过项时单独显示跳过数。

<br clear="right">

## 处理 Issue

<img align="right" src="docs/assets/states/05-mending.gif" width="88" alt="">

所有仓库合计最多同时开发 4 个 Issue、审查 4 个 PR/MR，开发与审查各有独立名额。同一仓库的不同请求也可并行。每个 Issue 都有独立的 Codex 会话、容器和开发分支。同一 Issue 的新回复或同一 PR/MR 的新提交会等当前任务结束后再处理。

将开放的普通 Issue 指派给机器人后，若需求存在歧义，会先在评论区列出编号问题等待确认（最多 3 轮，仅采信仓库协作者的回复；非协作者提的 Issue 会在接手时固定正文快照）。

需求明确后，独立调度进程拉起无 `.env`、无仓库令牌、只读根文件系统的一次性容器运行 `codex exec` 修改代码。配了[容器测试](docs/checks.md)的仓库须先在断网测试容器中通过验证（失败最多自动修两轮），随后推送 `menderbug/issue-<编号>` 分支并创建关联 `Closes #<编号>` 的 PR 或 MR。因运行期一次性容器需联网调用模型接口，请仅对完全可信的仓库开启[自动处理 Issue](docs/configuration.md#自动处理-issue)。

开发和审查分别续接各自的 Codex 会话，服务重启后也能恢复。每轮使用新的工作区，等待时释放执行名额和一次性容器。参见[会话恢复与清理](docs/operations.md#会话恢复与清理)。

保持 Issue 指派即可。机器人会将新建的同仓库 PR/MR 指派给自己，由独立只读会话对照原始需求、完整差异和断网测试复审。开发会话在原讨论逐条回复并向原分支追加修复。新提交或待核实的审查意见会使旧结论失效。发现新问题后若同步中断，服务会先提示暂缓合并，再从上次完整记录重试。恢复后若只有表态且提交和基准未变，则沿用原结论，无需再次调用模型。即使提交未变，修改请求、行内意见、讨论回复和指出问题的普通评论也能唤醒原 Issue 会话。常见表态、表情和 Markdown 列表中的单纯感谢不会唤醒会话。回复中如有具体问题，仍会触发跟进。运算符或数值替换建议（如 `>` → `>=`、`-1 ➜ +1`）也会触发核实。GitHub 审查提交后，服务会补读行内意见，即使此前看不到草稿。每次同步还会复查一页历史审查，检查正文是否有修改。新意见和可见的原讨论经脱敏后完整交给开发会话。同一轮待处理意见跨次同步累计超过 64 KiB 时，服务会暂停并请求精简。恢复时，已排队的意见沿用原编号，按最新正文和可见的原讨论重新计算大小，并与超限批次一起处理。排队期间改为纯表态的意见会从队列中撤下。分支更新后，待发的开发回复和复审确认仍标明原提交，包括没有独立讨论串的普通评论和整体审查。独立会话复核后，服务会在 Issue 和 PR/MR 两处同步结论。只有已配置的测试通过、没有待处理项且独立审查明确通过，才会通知**待人工合并**。机器人不会合并。默认最多修复 4 轮，每个失败步骤最多重试 2 次。测试缺失或修复停滞时会在 Issue 请求帮助。处理后，项目成员可在新评论首行单独写 `继续修复` 恢复。修复轮次设为 0 时，人工修复并确认恢复后，独立审查会话会直接复核未解决的意见。

<br clear="right">

GitHub 首次连接或读取 GET 请求超时时，服务会等待 1 秒再重试一次。写入可能已经送达时，服务会先核对远端状态再决定是否补发。

每个仓库在 `projects.toml` 中独立组合能力（加入 `"feishu"` 可按项目推送[飞书 / Lark 卡片](docs/configuration.md#飞书通知)）：

```toml
[[projects]]
provider = "github"
path = "owner/repo"
project_id = 67890
github_bot_login = "menderbug-bot"
features = ["review"] # 按需加入 "issues", "feishu"
```

## 快速开始

准备好 **Docker Compose** 并登录 **Codex**，把下面这段话和仓库链接发给本机的编程 Agent。

```text
请在这台 Mac 上安装 Menderbug。
https://github.com/parallelarc/menderbug

按 INSTALL.md 操作。只接入我给的仓库。
保留已有配置和数据。
新仓库默认开启 features = ["review"]，跳过草稿，暂不配置测试命令。
报告保存在本地，不发布评论。
不要在聊天中索要密钥。
逐个验证仓库，告诉我指派哪个账号触发以及报告保存在哪里。
```

**哪些数据会发给 Codex？** 代码差异、相关源码和文档、历史问题摘要、讨论摘录和已配置的测试结果。请只接入允许这样处理的仓库。[数据与权限](SECURITY.md#使用时的权限与数据)

**在哪里看第一份报告？** 首次同步会把已有请求记为基线。接入后，把同仓库分支上的非草稿 PR 或 MR 指派给机器人账号（可将 [`docs/assets/menderbug-avatar.png`](docs/assets/menderbug-avatar.png) 设为该机器人或飞书应用头像）：Menderbug 入队时点上 `👀`，完成后到安装目录的 `reports/` 下查看报告。报告、评论和[安装指南](INSTALL.md)目前使用中文。

## 常见问题

<details>
<summary><strong>哪些变更会触发工作？</strong></summary>

<img align="right" src="docs/assets/states/09-fleeing.gif" width="72" alt="">

- PR/MR 审查与 Issue 处理均只在指派给机器人账号时运行。入队时回复 `👀`，发布评论或创建修复 PR/MR 后回复 `🚀`；中途取消指派或转为草稿会立即移出队列并暂缓待发内容。
- **GitHub.com** 配置令牌后默认每 20 秒通过 `ETag` 条件请求同步一次（`304` 不消耗主配额），也可以启用本地 [Webhook](docs/configuration.md#可选的-github-webhook)。
- **GitLab** 通过出站 WebSocket 订阅事件，并每 20 秒补查一次。合并期间 MR 被锁定时，系统保留待发审查意见并暂停发布。
- 默认只处理同仓库分支，Fork 需要[按提交授权](docs/configuration.md#来源与排队)。

<br clear="right">

</details>

<details>
<summary><strong>追加提交后，Codex 会重新审查哪些代码？</strong></summary>

首次审查从合并基准开始，检查完整差异。后续与上次审查的提交比较，只检查增量。合并基准改变时，重新全量审查。同一个请求只保留最新的待审提交。

Codex 使用 [review-agent 技能](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md)和 `high` 推理档位，参考 `AGENTS.md`、相关源码、项目文档和历史问题摘要。仅凭测试通过，不会判定旧问题已修复。开启发布后，评论会附上修复提交和具体依据。

</details>

<details>
<summary><strong>一定要先配令牌吗？</strong></summary>

GitHub 公开仓库支持匿名读取（仅保存本地报告）。GitHub 私有仓库、表情反馈、评论发布、Issue 处理和 GitLab 项目都需要[访问令牌](docs/configuration.md)。

多个 GitLab 项目可以在各自的配置中填写相同的 `gitlab_service_account_id`，共用一个[服务账号](docs/configuration.md#gitlab)。令牌只需导入一次，各项目独立判断指派、审查和发布范围。省略该项时继续使用项目机器人。

</details>

<details>
<summary><strong>只跑测试、不发评论可以吗？</strong></summary>

可以。[容器测试](docs/checks.md)（在 `checks.toml` 中按仓库配置）和评论发布互不绑定。未在 `checks.toml` 配置测试的仓库审查时不执行目标代码。测试由独立调度进程拉起断网的一次性容器运行被审仓库代码，请仅对可信仓库启用测试和 `"issues"`。

</details>

<details>
<summary><strong>后续怎么加仓库、换密或升级？</strong></summary>

<img align="right" src="docs/assets/states/08-resting.gif" width="72" alt="">

安装完成后，常驻容器独立运行，可以关掉编程 Agent。保持 Mac 联网、不休眠且运行 Docker 即可，默认配置不开放入站端口，Git 缓存和报告都留在本机。

日常在部署目录直接使用 `docker compose` 管理（如 `docker compose ps`、`docker compose logs -f menderbug`），也可把新仓库链接交给本机 Agent 更新配置。

[配置示例](examples/) · [升级与排查](docs/operations.md)

<br clear="right">

</details>

<p align="center">
  <img src="docs/assets/divider.svg" width="400" alt="">
</p>

<p align="center">
  <a href="CONTRIBUTING.md">参与开发</a> · <a href="docs/architecture.md">源码导览</a> · <a href="docs/architecture.md#项目回归测试">回归测试</a> · <a href="SECURITY.md">安全说明</a> · <a href="LICENSE">MIT 许可证</a>
</p>
