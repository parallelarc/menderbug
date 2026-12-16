# 仓库配置与审查规则

[返回首页](../README.md) · [GitLab](#gitlab) · [GitHub](#github) · [来源与排队](#来源与排队) · [自动审查与发布](#自动审查与发布)

在仓库根目录编辑 `.env` 和 `projects.toml`。凭证写入 `.env`，每个仓库在 `projects.toml` 中使用一个独立的 `[[projects]]` 表。只保留需要的项目。下文的命令均在仓库根目录执行。

- [环境变量示例](../examples/env.example) 展示令牌名称和可选的挂载路径。
- 运行 `./bot init gitlab` 或 `./bot init github` 生成初始配置。追加项目时，将[GitLab 模板](../examples/projects.toml)或 [GitHub 模板](../examples/github.toml)中的项目表复制到已有的 `projects.toml` 末尾，修改路径与编号。两者可同时使用。
- 使用普通用户管理配置，执行 `chmod 600 .env projects.toml` 限制读取权限。不要在 Shell 中加载 `.env`。
- 已运行的服务需要在当前任务完成后[重建容器](operations.md#更新服务)才能加载新配置。

## GitLab

在项目中创建具有 Reporter 角色和 `api` 范围的项目访问令牌。该范围允许角色权限内的读写，不限于评论。每个项目使用自己的 Bot 令牌，仅在目标实例允许时才能编辑、解决和重新打开讨论。

在 `.env` 设置 `GITLAB_HOST` 为主机名，不含协议、端口或路径。将令牌填入 `GITLAB_BOT_TOKEN_12345`，把后缀替换为实际数字项目编号，值不加引号。在 `projects.toml` 填写相同的编号和项目完整路径。

```toml
[[projects]]
path = "example-group/example-project"
project_id = 12345
auto_review = true
review_mrs = "all"
publish = false
```

服务通过出站 WebSocket 订阅流水线、差异和评论事件，并定期同步。全项目审查还会补查扫描间已关闭或合并的请求，只审查其最新提交并保留本地报告。无需修改仓库 CI 或开放公网入口。

## GitHub

将 `path` 和 `project_id` 换成目标仓库和 [仓库 API](https://docs.github.com/en/rest/repos/repos#get-a-repository) 返回的数字 `id`。

```toml
[[projects]]
provider = "github"
path = "owner/repo"
project_id = 67890
auto_review = true
review_mrs = "all"
publish = false
```

公开仓库可以匿名读取，受共享 IP 限额影响。私有仓库在 `.env` 中配置 `GITHUB_TOKEN_67890`。建议使用独立账号和仅限目标仓库的细粒度令牌。读取需要 Contents 和 Pull requests 读权限。启用发布时，增加 Pull requests 写权限，设置 `github_bot_login` 为令牌所属账号，再调整 `publish`。评论直接以该账号发布，不附加工具署名。服务只更新同一账号带有对应隐藏标记的评论。

如令牌能编辑评论却无法解决或重新打开讨论，服务会保留已核验的修改，继续发布其余意见，在汇总标注待处理状态，并记录 `NOTE_RESOLVE_FORBIDDEN`。[GitHub 社区的复现](https://github.com/orgs/community/discussions/204269)显示，相关操作可能还需要 Contents 读写权限。该权限也允许写入仓库内容，仅在接受此范围时启用。

默认每五分钟通过条件请求同步开放的 PR。密集推送可能只审查最后一次，两轮扫描之间创建并关闭的 PR 可能不会被发现。已发现并等待审查的 PR 如果关闭或合并，服务会重新核对来源和最新提交，仍符合条件时只保留本地报告。历史版本以本机实际记录为准。

GitHub 在 TLS 握手期间提前断开时，服务会在发送 HTTP 请求前最多再尝试两次，日志记录 `GITHUB_TLS_RETRY`。证书验证失败时直接报错。写入开始后如连接中断，待发任务会在后续同步时重新核对远端评论和提交状态。

### 可选的 GitHub Webhook

需要即时触发时，在项目表设置 `webhook = true`，在 `.env` 设置 `GITHUB_WEBHOOK_SECRET_67890`，每个仓库使用不同的随机密钥。在 macOS 的 `.env` 中设置 `COMPOSE_FILE=compose.yaml:compose.webhook.yaml` 以启用 [Webhook 配置](../compose.webhook.yaml)。已开启增强模式时，在现有值末尾追加 `:compose.webhook.yaml`。

```sh
./bot up
```

端口只映射到宿主机 `127.0.0.1:8765`。让受信任的 HTTPS 反向代理把请求转发到 `/github`，保留原始请求体和签名。Webhook 使用 JSON、相同密钥和 Pull requests 事件。服务[验证签名](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)和仓库身份后唤醒 API 同步。可选的 Pull request reviews、Pull request review comments、Issue comments 只记录相关事件元数据。

## 来源与排队

GitLab 和 GitHub 默认只审查同仓库分支。服务用平台返回的来源和目标仓库数字编号判断。来源缺失或无法核实时，跳过审查和发布，记录 `SOURCE_SKIPPED`。作者、标签、评论和仓库中的文件都不能授权。

需要审查 Fork 时，先在平台核对变更和最新提交。在本机 `projects.toml` 对应的 `[[projects]]` 中加入授权，替换示例中的请求编号和完整小写 SHA。每个编号只对应一个提交。

```toml
fork_approvals = { "42" = "0123456789abcdef0123456789abcdef01234567" }
```

等当前任务结束后执行 `./bot up`。已开放且符合审查范围的请求会在同步时被检查，无需再次推送。追加提交后须重新核准新 SHA。删除授权并重建容器即可撤回。草稿规则、测试和发布设置同样适用。开启[增强模式](checks.md)的项目**可能执行获准提交的代码**。Fork 测试失败时使用目标分支的合并基准做对照，避免运行其他 Fork 提交。

每个仓库默认最多有 10 个请求等待审查。可在对应的项目表中将 `queue_limit` 设为正整数。全服务同时只执行一个任务，执行中的任务不占等待名额。服务不限制每天的审查次数。

同一请求只保留最新的待审提交。队满时，服务会在后续同步中继续处理仍符合条件的请求，通常每五分钟同步一次。多个请求同时等待时，已开始处理的请求移到轮转末尾，新请求排在已有请求之后。同步进度和轮转顺序保存在 `BOT_DATA`，重启后接续。

`./bot check` 显示各仓库的排队上限和授权条数。`REVIEW_DEFERRED` 或同步日志中的 `deferred` 表示任务延后。

待审请求离开开放列表时，服务每轮最多核对 `queue_limit` 个此类请求。`RECHECK_DEFERRED` 表示本次未核实某个请求，后续同步会接续核对。平台返回 404、请求转为草稿或来源不再受信任时，移除对应的待审记录。

出现 `REPORT_UNREADABLE` 时，按日志中的项目、请求编号和 SHA 检查报告的读取权限和 UTF-8 编码。服务保留原文件和待发记录，继续处理其他请求。恢复文件后等待下一轮同步。

## 自动审查与发布

- `listen = false` 禁用该仓库。若只收集事件，将 `auto_review` 和 `publish` 都设为 `false`。
- `review_mrs` 设为 `"all"` 或正整数列表，例如 `[42, 57]`。它限定自动审查范围，单独修改此项不会触发审查，也不能放行 Fork。
- 草稿期间不审查、不发布。转为就绪时检查最新版本，不逐条补审草稿提交。服务在出队、调用模型和写入评论前核对状态。转回草稿前已启动的检查或模型调用可能在本地完成。
- 首次比较合并基准与头提交，后续比较上次审查版本与新提交。基准改变时重新全量核对。审查参考仓库的 `AGENTS.md`、相关源码和说明卡。可用 `cards_dir` 指定说明卡目录，默认 `docs/cards`。
- 同一请求复用一条汇总评论。问题优先定位到代码行，定位失败时保留在汇总。修复后在原评论写入提交与依据，核实后解决讨论。复发时更新并重新打开。单纯通过测试或后续报告没再提及不视为修复。

| `publish` | 审查完成后的行为 |
| --- | --- |
| `false` | 只保存报告 |
| `"queue"` | 保存报告和待发意见，不上传 |
| `[42]` | 只向选定的请求发布，编号须在审查范围内 |
| `"all"` | 自动发布，要求 `review_mrs = "all"` |

开启发布前请检查 `reports/` 中的 `*.pending.md`。重启后仍有效且在发布范围内的待发任务可自动恢复。发布器核对项目、账号、请求状态和头提交，跳过关闭或过期的版本。读回核验成功后保存 `<SHA>.sent.md`。网络写入与 Git 推送无法保证原子性。
