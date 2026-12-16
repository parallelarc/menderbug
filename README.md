# Review Bot

为 Mac mini 设计的个人代码审查助手。用一个 Docker 容器持续关注 GitLab MR 和 GitHub.com PR。首次全量审查，追加提交时对照历史意见做增量审查。平时只运行监听服务，出现审查任务时才调用 Codex CLI。

[快速开始](#快速开始) · [GitLab](#gitlab) · [GitHub](#github) · [来源与限额](#来源与限额) · [自动审查与发布](#自动审查与发布) · [可选测试](#可选测试) · [升级与排查](#升级与排查)

| 运行模式 | 默认静态审查 | 增强模式 |
| --- | --- | --- |
| 部署 | [compose.yaml](compose.yaml) | 再叠加 [compose.checks.yaml](compose.checks.yaml) |
| 审查、历史、行内评论 | 支持 | 支持 |
| 执行仓库代码 | 不执行 | 仅针对已配置的仓库启动临时测试容器 |
| Docker CLI、引擎套接字 | 无 | 有，仅测试调度进程需要引擎权限 |
| 入站端口 | 默认无 | 默认无 |

**数据边界**　凭证、仓库快照、报告和日志保存在本机。审查时，差异、选中的源码和文档、历史问题摘要及测试结果会发送到模型服务。请确认仓库允许这种处理方式。审查器使用只读沙箱，关闭 Shell、插件和联网搜索，不把仓库令牌传给 Codex 子进程。避免把秘密写入源码和测试输出。启用自动发布后，选定的意见还会发到对应平台。

## 快速开始

使用 Docker Engine 和 Compose V2 或更高版本，运行 Linux 容器。运行镜像支持 ARM64 和 AMD64。只需要 Docker 和配置文件，宿主机无需 Python 环境。建议在仅当前用户可访问的工作目录中操作。

1. 准备已登录的 Codex 账号文件 `~/.codex/auth.json` 和 [OpenAI review-agent 官方示例技能](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md)。将该版本的原始文件保存到 `~/.codex/skills/.system/review-agent/SKILL.md`。两者由 Compose 只读挂载。也可以在 `.env` 中用 `CODEX_AUTH_FILE`、`REVIEW_SKILL_FILE` 指定绝对路径。启用审查时会校验技能摘要和登录状态，推理档位为 `high`。
2. 在仓库根目录创建本机配置。编辑已有安装时请保留原文件。

```sh
umask 077
cp -n .env.example .env
cp -n projects.example.toml projects.toml
chmod 600 .env projects.toml
```

3. 按 [GitLab](#gitlab) 或 [GitHub](#github) 的说明填写凭证、仓库路径和数字编号。[示例配置](projects.example.toml) 会自动审查，默认只写本地报告。每个仓库使用独立的 `[[projects]]` 表。只用 GitHub 时删除示例中的 GitLab 项目。不要将 `.env` 当作 Shell 脚本加载。
4. 启动服务。首次启动会构建镜像。可以先执行 `docker compose run --rm review-bot --check`，它检查配置、身份和连接，不审查或发布。

```sh
docker compose up -d --wait
docker compose ps
docker compose logs -f --tail 50 review-bot
```

每个仓库应出现一条 `READY`。首次连接默认将已开放的请求作为基线。此后在同一仓库创建非草稿请求、转为就绪或推送新提交，查看 `REVIEW_START`、`REVIEW_DONE` 和 `reports/` 下的结果。外部贡献见[来源与限额](#来源与限额)。退出日志查看不会停止服务。停止服务使用 `docker compose down`。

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

需要即时触发时，在项目表设置 `webhook = true`，在 `.env` 设置 `GITHUB_WEBHOOK_SECRET_67890`，每个仓库使用不同的随机密钥。叠加 [compose.webhook.yaml](compose.webhook.yaml) 并重建容器。

```sh
docker compose -f compose.yaml -f compose.webhook.yaml up -d --force-recreate --wait
```

端口只映射到宿主机 `127.0.0.1:8765`。让受信任的 HTTPS 反向代理把请求转发到 `/github`，保留原始请求体和签名。Webhook 使用 JSON、相同密钥和 Pull requests 事件。服务[验证签名](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)和仓库身份后唤醒 API 同步。可选的 Pull request reviews、Pull request review comments、Issue comments 只记录相关事件元数据。

## 来源与限额

GitLab 和 GitHub 默认只审查同仓库分支。服务用平台返回的来源和目标仓库数字编号判断。来源缺失或无法核实时，跳过审查和发布，记录 `SOURCE_SKIPPED`。作者、标签、评论和仓库中的文件都不能授权。

需要审查 Fork 时，先在平台核对变更和最新提交。在本机 `projects.toml` 对应的 `[[projects]]` 中加入授权，替换示例中的请求编号和完整小写 SHA。每个编号只对应一个提交。

```toml
fork_approvals = { "42" = "0123456789abcdef0123456789abcdef01234567" }
```

等当前任务结束后执行 `docker compose up -d --force-recreate --wait`。已开放且符合审查范围的请求会在同步时被检查，无需再次推送。追加提交后须重新核准新 SHA。删除授权并重建容器即可撤回。草稿规则、测试和发布设置同样适用。**开启增强模式的项目可能执行获准提交的代码**。Fork 测试失败时使用目标分支的合并基准做对照，避免运行其他 Fork 提交。

每个仓库独立使用以下默认值。需要调整时在同一张项目表里填入正整数。

| 设置 | 默认值 | 行为 |
| --- | --- | --- |
| `daily_limit` | 30 | 准备好审查材料后、开始测试或静态审查前计一次。已开始的尝试即使失败也计入，重试重新计数。复用报告和补发意见不计入。 |
| `queue_limit` | 10 | 最多等待的请求数。全服务同时只执行一个任务，执行中的任务不占等待名额。 |

同一请求只保留最新的待审提交。队满或当天额度用尽时，服务在后续同步中自动重试仍符合条件的请求，通常每五分钟一次。不同请求轮流获得审查机会。同步记录、每日计数和上次使用额度的请求编号保存在 `BOT_DATA`，重启后接续。每日计数从升级后开始，按容器时区的自然日重置。默认 UTC，可在 `.env` 中设置 `BOT_TZ=Asia/Shanghai`。

`docker compose run --rm review-bot --check` 显示各仓库的当日用量、排队上限和授权条数。`REVIEW_DEFERRED` 或同步日志中的 `deferred` 表示任务延后。若出现 `usage_unavailable`，检查数据目录的权限及 `*-usage.json` 的日期和内容。计数不可用时暂停该仓库的新审查。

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

## 可选测试

仅在信任目标仓库及参与者时开启。增强模式会执行请求中的代码。监听器不能直接访问 Docker 引擎，独立调度进程持有引擎权限，只接受预先配置的测试命令和提交包。**挂载引擎套接字会增加宿主机风险**，只读挂载也不能限制 Docker API 操作。测试容器禁用网络，使用非特权用户和只读根文件系统，不挂载宿主机目录或凭证，结束后自动回收。

### 开启增强模式

```sh
umask 077
mkdir -p trusted-deps
cp -n checks.example.toml checks.toml
docker build --target base -t local/mr-test-base:1 docker
```

编辑 [checks.toml 示例](checks.example.toml) 中的项目键、命令和依赖策略。GitLab 使用 `[12345]`，GitHub 使用 `[github-67890]`。每条命令在新容器内执行。不配置测试的仓库继续静态审查。令 `use_uv_lock = false` 使用基础镜像。需要锁定依赖时设为 `true`，并按下一节准备。

```sh
docker compose -f compose.yaml -f compose.checks.yaml run --rm review-bot --check
docker compose -f compose.yaml -f compose.checks.yaml up -d --wait
```

输出中的 `checks=True` 表示已配置测试，不代表依赖已齐全或测试已通过。建议在 macOS 的 `.env` 中设置 `COMPOSE_FILE=compose.yaml:compose.checks.yaml`，以后直接使用 `docker compose`。同时启用 Webhook 时在其后追加 `:compose.webhook.yaml`。显式使用 `-f` 时必须列出所有所需文件。切回默认模式只需取消测试叠加文件再重建服务，已有测试镜像和依赖会保留。

### 准备可信依赖

以下流程适用于 Linux ARM64 和 CPython 3.12。先构建一次离线工具镜像，下载在一次性容器中完成，构建时核对 wheel 摘要。

```sh
tools="$(mktemp -d)"
docker run --rm --user "$(id -u):$(id -g)" -v "$tools:/tools" local/mr-test-base:1 \
  python -m pip download --no-cache-dir --only-binary :all: --no-deps \
  --dest /tools setuptools==80.9.0 wheel==0.45.1
docker build --network none -f docker/BuildTools.Dockerfile -t local/mr-test-build:1 "$tools"
```

选择监听器已缓存的可信提交，先核对它的 `uv.lock`。把 `PROJECT_ID` 设为检查配置的项目键，把 `COMMIT_SHA` 设为完整的 40 位提交哈希。一次性 `prepare` 容器只读挂载 Git 缓存并写入 `trusted-deps/`，不挂载引擎套接字、仓库令牌或 Codex 登录文件。

请用同一普通用户管理 `projects.toml`、Git 缓存和 `trusted-deps/`。准备进程启动后先切换到缓存所有者身份，再读取仓库及依赖。常驻容器以只读方式挂载可信依赖，目录可保持 `0700`，文件可保持 `0600`。

监听进程和调度进程使用不同的权限组。仓库令牌和 Codex 登录文件位于监听进程的私有目录，只有监听进程获得目录访问组。即使原生卷上两个进程需要相同的文件所有者 UID，调度进程也无法直接打开凭证文件。只有调度进程获得 Docker 套接字所属组。引擎权限本身仍具有前述风险。

```sh
docker compose -f compose.yaml -f compose.checks.yaml run --rm prepare "$PROJECT_ID" "$COMMIT_SHA"
```

含私有或 Git 依赖时，在 `prepare` 前加 `-v "$PRIVATE_SITE:/private:ro"`，将可信的已安装纯 Python 包目录挂载到 `/private`。目录需包含匹配版本的包和安装元数据，Git 依赖还需对应修订记录。工具按锁摘要校验公共 wheel，并将私有包文件复制到预备目录。不要分享这些缓存和镜像。

依赖材料保存在 `trusted-deps/<项目键>/<完整锁摘要>/`，常驻服务只读访问。测试时优先使用已有镜像。镜像缺失时会检查预备目录中的锁摘要和 `manifest.json`，使用服务自带的 [Deps.Dockerfile](docker/Deps.Dockerfile) 离线构建并校验标签。已有目录不会被覆盖。清单缺失或损坏时，等检查结束后把原目录移出挂载范围，再从可信提交重新准备。

缺少依赖或构建失败会告警并继续静态审查。实际测试失败时会尽可能对照比较基线。已生成的报告按提交缓存，补齐依赖后从后续新提交开始生效。

## 升级与排查

**从旧版本升级**　部署入口统一为 Docker Compose。升级前等当前任务完成，停掉旧实例，备份配置和数据。已有测试的安装必须显式启用 [增强模式](#开启增强模式)，仅保留 `checks.toml` 不会开启执行权限。每个项目都需要数字 `project_id`。保留原来的 `BOT_DATA` 和 `BOT_LOGS`，避免重新初始化。旧版已发布的 `.published.md` 继续用于历史对照。已有草稿和重放目录不会被清理，也不会作为新任务入口。

| 位置 | 用途 |
| --- | --- |
| `.env`、`projects.toml` | 本机凭证和项目设置，仅当前用户可读写 |
| `state/` | 扫描状态、每日用量、待审任务和 Git 裸仓库，可用 `BOT_DATA` 指定 |
| `reports/` | 按项目、请求和提交归档的审查报告、待发意见和发送凭证 |
| `logs/` | 轮转的事件日志和 `alerts.log`，可用 `BOT_LOGS` 指定 |
| `checks.toml`、`trusted-deps/` | 增强模式的本地测试策略和可信输入 |

- macOS 上默认数据目录可由 Compose 创建。Linux 上请先以配置文件所属的普通用户创建可写目录，确保容器用户能访问对应的挂载。不要让多个实例共用一套数据并同时发布。
- 更新代码后执行 `docker compose up -d --build --wait`。配置变更、切换模式或更新登录文件后执行 `docker compose up -d --force-recreate --wait`。使用增强模式或 Webhook 时保留相应叠加配置。
- 容器健康检查反映各仓库订阅和最近同步状态。模型可用性、测试结果和写入权限需看实际任务日志。模型代理使用 `CODEX_HTTPS_PROXY`。报告保留在本机，定期检查磁盘空间。
- `publication_busy` 表示等待同一请求的发布锁超过 180 秒。异常退出可能留下 `.publishing`。停止服务，确认无发布任务后，仅用 `rmdir` 移除该请求目录下的空锁，再重启并核对评论。
- 常驻容器上限为 1 CPU、1 GiB 内存。每个临时测试容器上限为 3 CPU、4 GiB 内存。Docker 运行时启动后，服务按 `unless-stopped` 策略恢复。单纯显示 `unhealthy` 不会自动重启。
