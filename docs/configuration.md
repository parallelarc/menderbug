# 仓库配置与审查规则

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [GitLab](#gitlab) · [GitHub](#github) · [来源与排队](#来源与排队) · [自动审查与发布](#自动审查与发布) · [自动处理-issue](#自动处理-issue) · [飞书通知](#飞书通知)

首次接入请让本机 Agent 按[安装指南](../INSTALL.md)完成配置。以下内容供 Agent 和维护者核对配置含义。凭证保存在根目录 `.env`，每个仓库在 `projects.toml` 中使用一个独立的 `[[projects]]` 表。

- [环境变量示例](../examples/env.example) 展示令牌名称和可选的挂载路径。
- [GitLab 模板](../examples/projects.toml)与 [GitHub 模板](../examples/github.toml)可以同时使用。每个实例对应一个 GitLab 主机。追加仓库时保留已配置的项目。
- 由同一普通用户管理 `.env`、`projects.toml` 与 `checks.toml`，权限为 `600`（只读文件也可保留 `400`），且无符号链接或硬链接。不要在 Shell 中加载 `.env`。
- 已运行的服务需要在当前任务完成后[重建容器](operations.md#更新服务)才能加载新配置。

## GitLab

在 `.env` 设置 `GITLAB_HOST` 为主机名，不含协议、端口或路径。各项目可独立选择以下两种身份。

### 项目机器人（默认）

在项目中创建具有 Reporter 角色和 `api` 范围的项目访问令牌（若同时开启 `"issues"`，角色需为 Developer 并勾选 `api` 与 `write_repository`）。每个项目使用自己的令牌，仅在目标实例允许时才能编辑、解决和重新打开讨论。

通过断网 `secret` 服务导入令牌（后缀替换为实际数字项目编号）：

```sh
docker compose run --rm -T secret token gitlab 12345 < /private/path/gitlab-token
```

在 `projects.toml` 填写相同的编号和项目完整路径：

```toml
[[projects]]
path = "example-group/example-project"
project_id = 12345
features = ["review"] # 可选: "review", "issues", "feishu"
```

### 多个项目共用服务账号

1. 请管理员或获授权的群组 Owner 创建 [GitLab 群组或实例服务账号](https://docs.gitlab.com/user/profile/service_accounts/)。仅将账号邀请到指定项目，审查需要 Reporter，处理 Issue 需要 Developer。为账号签发带 `api` 的个人访问令牌，处理 Issue 时另加 `write_repository`。
2. 在各项目的 `[[projects]]` 表中添加相同的 `gitlab_service_account_id`，填服务账号的数字用户 ID。各项目仍使用自己的 `project_id`、功能和发布范围。
3. 通过断网容器按用户 ID 导入一次令牌。更换时参见[令牌轮换](operations.md#更新服务)。

```toml
[[projects]]
path = "example-group/repo-a"
project_id = 12345
gitlab_service_account_id = 24680
features = ["review"]

[[projects]]
path = "example-group/repo-b"
project_id = 12346
gitlab_service_account_id = 24680
features = ["review"]
```

```sh
docker compose run --rm -T secret token gitlab-service 24680 < /private/path/service-token
```

配置后只读取 `GITLAB_SERVICE_TOKEN_24680`，不会回退到项目令牌。GitLab GraphQL 必须能返回 `currentUser.type = SERVICE_ACCOUNT`、活跃状态及匹配的用户 ID。普通用户、项目机器人和群组访问令牌机器人均无法通过此校验。共享令牌的权限覆盖该账号可访问的项目，请限制成员范围。

迁移时先等待在途任务完成，再预检并重建服务。核对每个项目输出的指派用户名，按需将未完成的 MR 和 Issue 重新指派给新账号。已有评论归原账号所有，切换身份不会迁移指派或取得旧评论的编辑权。确认所有项目都已就绪后再撤销旧令牌。

### 事件订阅

服务通过出站 WebSocket 订阅流水线、差异和备注事件，并每 20 秒同步一次。无需修改仓库 CI 或开放公网入口。

## GitHub

将 `path` 和 `project_id` 换成目标仓库和 [仓库 API](https://docs.github.com/en/rest/repos/repos#get-a-repository) 返回的数字 `id`。

```toml
[[projects]]
provider = "github"
path = "owner/repo"
project_id = 67890
github_bot_login = "menderbug-bot"
features = ["review"] # 可选: "review", "issues", "feishu"
```

开启 `"review"`、`"issues"` 或评论发布时，均须设置 `github_bot_login` 为目标机器人账号（PR 审查和 Issue 处理都只在请求被指派给该账号时触发；可将 [`docs/assets/menderbug-avatar.png`](assets/menderbug-avatar.png) 设为该机器人账号或飞书应用的头像）。建议使用独立账号和仅限目标仓库的细粒度令牌，通过标准输入导入：

```sh
docker compose run --rm -T secret token github 67890 < /private/path/github-token
```

仅生成本地报告且回复 `👀` 表情时，令牌需要 `Contents: Read`、`Pull requests: Read` 与 `Issues: Read & Write`；启用评论发布时增加 `Pull requests: Read & Write` 并调整 `publish`；开启 `"issues"` 时三项均需读写权限。评论直接以该账号发布，不附加工具署名。服务只更新同一账号带有对应隐藏标记的评论。

如令牌能编辑评论却无法解决或重新打开讨论，服务会保留已核验的修改，继续发布其余意见，在汇总标注待处理状态，并记录 `NOTE_RESOLVE_FORBIDDEN`。[GitHub 社区的复现](https://github.com/orgs/community/discussions/204269)显示，相关操作可能还需要 Contents 读写权限。该权限也允许写入仓库内容，仅在接受此范围时启用。

已配置令牌时默认每 20 秒通过 `ETag` 条件请求同步开放的 PR 与已指派的 Issue（未变更时 `304 Not Modified` 不消耗主配额；匿名只读监听为每五分钟一次）。检测到请求被指派给机器人（或已指派请求产生新提交 / 新成员回复）时，服务会在入队阶段添加 `👀` 表情，无需等待前序任务结束。

发布同一批 Issue 跟进回复时，GitHub 的读取请求可复用同一账号的 HTTPS 连接。每次仍从平台核对权限和提交，写入单独建立连接，批次结束即关闭连接。

GitHub 首次连接或读取 GET 请求超时时，服务会等待 1 秒再用新连接重试一次，日志记录 `GITHUB_TIMEOUT_RETRY`。每次重试都会重新检查限流状态。TLS 握手期间提前断开时，发送请求前最多再尝试两次，日志记录 `GITHUB_TLS_RETRY`。证书验证失败时直接报错。写入开始后如连接中断，服务会保留待发记录，在后续同步时核对远端评论和提交状态，避免重复写入。

### 可选的 GitHub Webhook

需要即时唤醒时，在项目表设置 `webhook = true`，为每个仓库导入独立的随机密钥，并在 `.env` 中设置 `COMPOSE_FILE=compose.yaml:compose.webhook.yaml` 以启用 [Webhook 配置](../compose.webhook.yaml)：

```sh
docker compose run --rm -T secret webhook github 67890 < /private/path/webhook-secret
docker compose run --rm --build preflight && \
  docker compose up -d --no-deps --no-build --force-recreate --remove-orphans --wait menderbug
```

端口只映射到宿主机 `127.0.0.1:8765`。让受信任的 HTTPS 反向代理把 JSON 格式的 `Pull requests`（开启 `"issues"` 时另加 `Issues` 与 `Issue comments`）请求原样转发到 `/github`，保留 `X-Hub-Signature-256` 和 `X-GitHub-Event`。服务验证签名和仓库编号后触发一次正常 API 同步，不会直接信任请求体中的代码或状态。

## 来源与排队

默认只处理目标仓库自身分支的变更。服务根据平台返回的源仓库和目标仓库数字编号判断来源，字段缺失或不匹配时跳过并记录 `SOURCE_SKIPPED`。熟悉的项目成员从外部 Fork 发起的请求也按 Fork 处理。

如需授权某个外部请求的一次提交，先在平台上人工检查该提交的代码和差异，确认可接受后再修改本机 `projects.toml`：

```toml
fork_approvals = { "42" = "0123456789abcdef0123456789abcdef01234567" }
```

键是请求编号字符串，值是完整的 40 位小写十六进制提交哈希。授权只对该项目的这一个请求和这一提交生效；如果同时为该仓库启用了[容器测试](checks.md)，获准提交中的代码会在断网测试容器中执行。测试失败对比基线时，只会检查目标仓库分支上的合并基准，不会运行未获准的其他 Fork 提交。作者推送新提交后，服务会重新跳过该请求，直到更新哈希并重建容器。仓库内的文件、标题、描述、标签和评论都不能授予权限。

所有仓库共用 4 个 Issue 开发名额和 4 个 PR/MR 审查名额，合计最多同时执行 8 个任务。两类名额互相独立，空闲名额不能借给另一类。同一仓库中的不同请求可以并行，同一 Issue 或同一 PR/MR 同时只运行一个任务。运行期间收到的有效回复会合并处理，PR/MR 连续推送则只保留最新提交。等待同一请求的前一轮结束时，其他请求仍可出队。

每个仓库的审查队列和 Issue 队列各自默认最多等待 `queue_limit = 10` 个请求，可在项目表中调整为正整数。执行中的任务不占用等待名额。等待数达到上限后，新变化记为延后，由后续同步按持久化的轮转游标公平恢复。

`docker compose run --rm preflight` 显示各仓库的指派账号、排队上限和授权条数。`REVIEW_DEFERRED` 或同步日志中的 `deferred` 表示任务延后。出现 `REPORT_UNREADABLE` 时，按日志中的项目、请求编号和 SHA 检查报告的读取权限和 UTF-8 编码。

## 自动指派

在需要自动指派的仓库的 `[[projects]]` 表中添加 `auto_assign = true`，然后[预检并重建](operations.md#更新服务)。默认关闭。仅在启用 `"review"` 时可用，已有请求不会因启用此开关而补指派。Issue 闭环的首次指派独立于普通审查开关和编号范围，GitLab 在创建时一次完成。

- **GitHub** 在 Menderbug 创建 PR 后立即追加 `github_bot_login` 为 Assignee，保留其他负责人。首次同步记录仓库已有请求的最大编号，此后也会处理这个账号从网页、CLI 等途径新建的同仓库 PR。服务核对作者的数字 ID、仓库、审查范围、就绪状态和最新提交。草稿转为就绪后才处理，外部 Fork 即使有审查授权也不会自动指派。令牌需有目标仓库的 `Issues: Read & Write` 权限。
- **GitLab** 仅在 Menderbug 处理 Issue 并创建 MR 时，将已验证的项目机器人或服务账号 ID 随创建请求一起提交。其他来源的 MR 仍需手动指派。创建前没有 MR 编号，此选项需要同时启用 `"issues"` 并使用 `review_mrs = "all"`。
- **取消与失败** 人工移除 Assignee 后，后续推送和服务重启不会重新指派。GitHub 在写入前记录一次性标记，写入结果不明确时只读取平台状态，不重复发送。若日志有 `AUTO_ASSIGN_FAILED`，请核对实际指派和令牌权限，必要时手动指派。只有平台确认指派后才会启动审查。

## 自动审查与发布

- **指派触发**：PR/MR 与 Issue 均以指派（Assign）给当前项目的机器人账号作为唯一开关，未指派的 PR/MR 记录 `UNASSIGNED_SKIPPED`。已开放的非草稿请求被指派给机器人后无需额外推送提交即可直接入队，入队时添加 `👀` 表情；指派期间推送新提交也会做增量审查。取消指派会立即移出队列并暂缓评论和飞书发送。
- `listen = false` 禁用该仓库。通过 `features` 列表按项目组合启用能力（支持 `"review"`、`"issues"`、`"feishu"`）；`features = []` 且 `publish = false` 时仅验证监听连接。包含 `"review"` 且未写 `review_mrs` 时默认为 `"all"`。
- `review_mrs` 设为 `"all"` 或正整数列表，例如 `[42, 57]`，用于限定允许审查的请求编号范围。
- 草稿期间不审查、不发布。转为就绪且已指派时检查最新版本，不逐条补审草稿提交。服务在出队、调用模型和写入评论前核对状态。
- 首次比较合并基准与头提交，后续比较上次审查版本与新提交。合并基准改变时重新全量审查。审查参考基准分支的 `AGENTS.md`、相关源码和说明卡（可用 `cards_dir` 指定目录，默认 `docs/cards`）。
- **讨论证据**　两种模式每次调用模型前都会刷新可见的审查结论、普通评论、行内讨论和回复。只读取 GitHub `closingIssuesReferences` 或 GitLab `closes_issues` 返回的同仓库 Issue，不追踪正文中的编号或网址。无需启用 `"issues"`。跳过机密 Issue、内部备注和系统消息。单独评论不会启动复审。
- **范围与判断**　各列表最多读 3 页，最多选取 3 个关联 Issue。按来源限制摘录长度，优先保留原意见和最新回复。读取受限会在本地报告和发布汇总中注明。讨论只能作为待核实的证据，不能授权或下达指令。即使已批准或关闭讨论，也要对照当前代码与测试复核。对已有意见补充新证据时简引来源编号，未决争议记录在报告的验证边界中，汇总最多提示 10 条仍需核实的讨论编号。
- **审查模式（`review_mode`）**：
  - `"static"`（默认）：在禁用 Shell 的只读沙箱中对预提取的差异、关联源码与可选容器测试输出做结构化审查，不赋予 Codex 执行命令的权限。
  - `"agent"`（深度探索式审查）：由独立调度进程拉起无 `.env`、无仓库令牌、无 Docker 套接字、只读根文件系统的一次性隔离容器，把基准、上次已审提交与头提交解包到容器内存工作区 `/work/repo`，允许原生 `codex exec` 使用 `rg` 全库检索下游调用方、查看完整文件与 Git 引用并按需运行针对性验证命令，结束后立即销毁容器。**注意：运行期容器具备出站网络并持有临时 Codex 登录文件副本，必须仅对完全信任的仓库（例如自己从零开始搭建、代码与参与者完全可控的项目）开启 `review_mode = "agent"`**（需先按[容器测试](checks.md)构建 `local/menderbug-test-base:1`）。即使仓库配置了 `review_mode = "agent"`，`fork_approvals` 授权的外部 Fork 请求也会自动回退为 `"static"` 模式。
- 同一请求复用一条汇总评论。问题优先定位到代码行，定位失败时保留在汇总。修复后在原评论写入提交与依据，核实后解决讨论；全部核验写入后点上 `🚀`。单纯通过测试或后续报告没再提及不视为修复。

| `publish` | 审查完成后的行为 |
| --- | --- |
| `false` | 只保存本地报告 |
| `"queue"` | 保存报告和待发意见（`*.pending.md`），不上传 |
| `[42]` | 只向选定的已指派请求发布，编号须在审查范围内 |
| `"all"` | 自动发布，要求 `review_mrs = "all"` |

开启发布前请检查 `reports/` 中的 `*.pending.md`。重启后仍有效且在发布范围内的待发任务可自动恢复。发布器核对项目、账号、请求打开/指派状态和头提交，跳过关闭或过期的版本，读回核验成功后保存 `<SHA>.sent.md`。GitLab 合并期间若 MR 处于 `locked` 状态，系统保留待发文件。MR 重新开放后，系统会重新核对指派、提交和已有评论，避免重复发布。

## 自动处理 Issue

在目标仓库的 `[[projects]]` 表中将 `"issues"` 加入 `features` 列表即可开启（如 `features = ["review", "issues"]` 或 `features = ["issues"]`）。

- **触发与信任边界**：将开放中的普通 Issue 指派给机器人账号即触发接手，入队时在 Issue（或最新项目成员回复评论）上添加 `👀`。取消指派或关闭 Issue 会立即停止后续推送和回复。GitLab 机密 Issue 与内部备注不会进入处理链路。若 Issue 作者并非仓库协作者，服务会在接手时固定初始标题与正文摘要（中途被修改则暂停），且澄清环节仅采信仓库协作者的评论回复。
- **一次性容器执行**：由独立调度进程基于 [Agent.Dockerfile](../docker/Agent.Dockerfile) 拉起无 `.env`、无仓库令牌、无 Docker 套接字、只读根文件系统的一次性非特权容器，在 `/work/repo` 内运行原生 `codex exec`。因容器运行期需联网访问模型接口并持有临时 Codex 登录文件副本，仅应对**完全可信的仓库**开启 `"issues"`。需求存在实质歧义时自动回复编号问题（最多 3 轮），等待项目成员回复后继续。
- **验证与交付**：主进程收回补丁后校验敏感路径、符号链接、文件体积与凭证模式；若该项目已配置[容器测试](checks.md)，会在独立断网测试容器中做最终复验（失败最多自动修复 2 轮，测试环境不可用时拒绝推送）。验证通过后推送新分支 `menderbug/issue-<编号>`，创建关联 `Closes #<编号>` 的正式 PR / MR，在 Issue 回复链接并点上 `🚀`。初次交付连续失败 3 次后暂停。

### 自动修复与独立复审

```toml
# 同一个 [[projects]] 表内，仅对完全可信仓库开启
features = ["issues"]
issue_repair_rounds = 4
issue_retry_limit = 2
```

- **一次指派**。服务将自己新建的同仓库 PR/MR 指派给机器人并读回确认。请为机器人保留指派和讨论写入权限。普通请求的 `review_mrs`、`review_mode` 和 `publish` 控制独立的普通审查。这些设置不影响 `"issues"` 自建请求的只读验收和讨论回复。仅指派普通 PR/MR、授权 Fork、重用分支名、填写关联链接或复制评论都不会获得自动修复权限。升级前的记录或仅从评论恢复的记录不会自动接管。
- **独立验收**。每次都用当前提交和合并基准的完整差异、原始需求、澄清记录、断网验证和历次公开结论续接同一请求的只读审查会话。开发容器用最新源码续接原 Issue 会话。两者独立保存，按[会话恢复与清理](operations.md#会话恢复与清理)处理。审查意见按编号保留，开发者在原讨论逐条回复。手动解决讨论不会清掉本地待处理项。同一提交可提交一次有证据的异议。只有审查明确通过且已配置的断网测试全部通过、所有意见都已核实解决时，才在两处通知人工合并。未配置测试也会暂停，请先配置[容器测试](checks.md)。
- **跟进新意见**。保持 Issue 和请求两处指派。普通评论中的 Markdown 强调、列表格式和表情不改变表态判断，附带具体问题时仍会跟进。单个 `+1` 或 `-1` 可视为表态，`-1 ➜ +1` 这类数值替换仍会触发核实。即使已通过且提交未变，修改请求、行内意见、讨论回复及指出问题的普通评论也会暂缓合并提示。发现新意见但同步不完整时，服务会先在两处提示暂缓合并，保留上次完整记录以便重试。若恢复后确认没有新问题且提交、基准和需求未变，会恢复原结论，无需再次调用模型。服务按增量同步结果恢复原 Issue 会话，逐项核实并在原讨论回复。没有独立讨论串的意见会在请求下按来源编号回复。GitHub 会轮流复查较早的审查页，正文编辑可能需要多次同步才能发现。独立复审通过后，服务会通知两处。只有连续两轮修复同一组待处理项且均无进展，才会因停滞暂停。修复期间收到新问题会重新计算连续次数，修复与异议仍共用原轮次上限。等待期间不占用开发容器或并发名额。
- **来源和去重**。已有验收记录首次启用意见同步时，以当时可见的讨论为基线。其他会话可使用同一账号。服务按读回的评论编号和内容识别自己的回复，忽略空审查和常见的纯表态（例如 `LGTM, thanks for the quick fix!`、🆒 或“非常感谢！”）。识别表态时会合并连续空白和换行，也会识别被表情隔开的中文短语，如“感谢🙏修复”。纯表态中的装饰表情（如 `LGTM !🎉!`）不会唤醒会话。附带具体问题或运算符替换建议（如 `! :arrow_right: !!，谢谢`、`* :arrow_right: ?`）仍会触发核实。GitHub 审查提交后，服务也会补读此前不可见的草稿行内意见。若行内意见所属审查的状态无法确认，服务会暂缓发布合并提示。评论只提供核实线索，不能变更授权、验收要求或测试命令。
- **长评论**。新意见和关联的可见原讨论按脱敏后的 UTF-8 正文计算。同一轮跨次同步累计超过 64 KiB 时，保留已排队的意见，本次新增内容整批留作未读。换提交后仍会补发未送达的暂停通知。根据提示精简原评论，再按下述步骤恢复。排队意见沿用原编号，按最新正文和可见的原讨论重新计量。若排队期间改为纯表态，服务会撤下该项并释放预算。Issue 通知耗尽重试次数后，仍会单独尝试向 PR/MR 发送暂缓合并通知。
- **暂停和继续**。两个整数均可取 0 至 20。前者限制交付后的修复和异议轮数，后者是每步失败后的额外重试次数，0 表示不修复或不重试。重复无进展、争议未解决、分支冲突、指派失败、需要明确需求或超限时，查看 Issue 中的原因和处理记录。人工解决后确认 Issue 和请求均开放且指派给原机器人，请有权限的项目成员在 Issue 新评论的首行单独写 `继续修复`，后续行可说明决定。服务重置轮次。仍有待开发处理的意见时会先交给开发会话。若 `issue_repair_rounds = 0`，请先人工修复，确认恢复后由独立审查会话逐项复核，仍有未解决项时再次暂停。普通评论和机器人回复不会恢复任务。
- **保留人工提交**。只在原分支最新提交上追加，不强推。取消任一指派、关闭或转为草稿会停止工作。待合并时出现新提交会撤销旧结论并再次验收。若开发回复或针对普通评论、整体审查和行内讨论的复审回复尚未发完，服务会核对已发布的回复，按原提交补发剩余证据，再验收最新提交。机器人不合并、不开启自动合并、不主动关闭 Issue。人工合并后由平台处理关联关闭，未合并就关闭的请求会停止循环。

## 飞书通知

将 `"feishu"` 加入目标项目的 `features` 列表即可开启按项目隔离的飞书 / Lark 自建应用互动卡片通知（需同时包含 `"review"` 或 `"issues"`，飞书应用需开通 `im:message:send_as_bot` 权限）：

1. 在 `projects.toml` 对应项目中配置：

```toml
features = ["review", "issues", "feishu"]
feishu_receive_id_type = "chat_id" # chat_id | open_id | user_id | union_id | email
# feishu_review_mode = "issues"    # "issues"（默认：有待处理/变化问题或检查失败时发）| "all"（每次审查完成都发）
# feishu_host = "open.feishu.cn"   # 国际版 Lark 使用 "open.larksuite.com"
```

2. 通过标准输入为该项目导入飞书配置：

```sh
docker compose run --rm -T secret feishu app-id github 67890 < /private/path/feishu-app-id
docker compose run --rm -T secret feishu app-secret github 67890 < /private/path/feishu-app-secret
docker compose run --rm -T secret feishu receive-id github 67890 < /private/path/feishu-receive-id
```

3. 执行[更新服务](operations.md#更新服务)中的预检与重建命令生效（预检只校验应用凭证能否换取 `tenant_access_token`，不发送测试卡片）。
