# Review Bot

用 Codex CLI 自动审查 GitLab MR 和 GitHub.com PR。首次全量审查，后续结合已审查版本和历史问题分析新增差异。可以只保存本地报告，也可以让 Bot 维护一条汇总评论和对应的行内讨论。其他 Git 仓库可手动比较两个已提交版本。

[Docker Compose](#docker-compose) · [GitHub](#github) · [普通 Git 仓库](#普通-git-仓库) · [本机运行](#本机运行) · [预览审查](#预览审查) · [发布模式](#发布模式) · [Docker 检查](#docker-检查) · [运行与排查](#运行与排查)

## 审查效果

假设一次推送修复了重复写入问题，又漏掉了一个空输入分支。Bot 会更新原来的汇总评论，示例如下。

> **Codex 自动审查 · 仍有 1 项 P1，建议修复后再合并**
>
> 增量审查 · 3 个文件 · 新增 1 项，已修复 1 项
>
> | 优先级 | 问题与讨论 | 位置 | 状态 |
> | --- | --- | --- | --- |
> | P1 | 空输入导致批处理提前退出 | `batch.py:42` | 新增 |
> | P2 | ~~重试时重复写入同一条记录~~ | `store.py:18` | ✓ 已修复 |
>
> Docker 测试通过 · 38 项通过 · 1 项跳过

在实际 MR 中，问题标题链接到行内讨论，文件位置链接到对应版本的代码。确认修复后，Bot 在原评论中写明提交和修复依据，读回核对后解决讨论。问题复发时更新原评论并重新打开讨论。无法可靠定位代码行时，Bot 把说明留在汇总中。

## Docker Compose

一个常驻容器负责监听、审查和发布。每条配置的测试命令单独启动一个临时容器，结束后自动删除。使用 Docker Engine 或 macOS 上的 Linux 容器运行时和 Compose V2 或更高版本。镜像支持 Linux ARM64 和 AMD64，本文的离线测试依赖准备脚本面向 ARM64。

### 首次启动

在新机器上检出仓库后执行以下命令。请以普通用户运行，保持配置、数据和凭证文件归同一用户所有。

```sh
umask 077
mkdir -p reports state logs trusted-deps
cp -n .env.example .env
cp -n projects.example.toml projects.toml
touch checks.toml
chmod 600 .env projects.toml checks.toml
```

1. 在 `projects.toml` 为每个项目设置 `path` 和整数 `project_id`，两者必须对应。默认平台是 GitLab，在 `.env` 填写 GitLab 主机和每个项目的 Bot 令牌，权限要求见[发布模式](#发布模式)。如仅使用 [GitHub](#github)，移除示例里的 GitLab 项目，无需设置 `GITLAB_HOST`。首次建议关闭自动发布。
2. 准备 Codex 登录文件和[预览审查](#预览审查)中的官方技能。默认只读挂载 `~/.codex/auth.json` 和对应的 `SKILL.md`。可在 `.env` 用 `CODEX_AUTH_FILE`、`REVIEW_SKILL_FILE` 指向独立文件。登录失效时在宿主机重新登录并重建容器。若模型需要宿主机代理，在 `CODEX_HTTPS_PROXY` 中填写容器可访问的代理地址。启用测试前还要按[Docker 检查](#docker-检查)准备 `checks.toml` 和本机镜像。
3. 构建、检查连接并启动。预检不会提交评论。每个项目就绪时，日志中应有对应编号的 `READY`。

```sh
docker compose build
docker compose run --rm review-bot --check
docker compose up -d --no-build --wait
docker compose ps
docker compose logs -f --tail 50 review-bot
```

容器健康检查要求 GitLab 项目持续收到订阅消息或心跳，GitHub 项目最近一次扫描成功。测试环境、模型连通性和写入权限需单独验证。按 Ctrl+C 可退出日志查看。开启 Docker 运行时的登录自启后，未手动停止的服务随运行时恢复。主进程异常退出时按 `unless-stopped` 策略重启。仅显示 `unhealthy` 时先查日志。

### 更新与迁移

- 修改配置后执行 `docker compose up -d --force-recreate --wait`。更新代码使用 `git pull --ff-only` 和 `docker compose up -d --build --wait`。停止使用 `docker compose down`。
- 保留 `reports/`、`state/`、`logs/`、`.env`、`projects.toml` 和 `checks.toml`。状态和日志目录的实际路径由 `BOT_DATA` 和 `BOT_LOGS` 指定，默认分别为 `./state` 和 `./logs`。换机时先停旧服务再复制数据和切换发布，避免不同机器同时发布。迁移原生版本时可将 `BOT_DATA` 指向原有 `~/Library/Application Support/gitlab-review-bot` 的绝对路径，将 `BOT_LOGS` 指向原日志目录。
- 用 `docker compose run --rm review-bot review example-group/example-project 42 --preview-note` 手动预览。宿主测试镜像、构建缓存和历史快照会占用磁盘。用 `docker system df -v` 核对共享层。容器输出和事件日志均轮转，审查记录持久保留。
- 常驻容器限制为 1 CPU 和 1 GiB 内存。每个临时测试容器独立限制为 3 CPU 和 4 GiB 内存。常驻容器挂载 Docker 套接字，启动后仅独立的测试进程保留套接字所属组权限。监听进程使用私有通道传入提交包、项目编号、SHA 和锁摘要。测试进程只接受本地预设的镜像和命令，测试容器无宿主挂载和网络。测试进程拥有 Docker 引擎权限，只使用可信代码、配置和镜像，禁止将该套接字开放给无关用户。
- 代码更新前确认没有正在执行的审查。服务共享状态目录时会加排他锁，跨主机迁移仍需主动停止旧实例。

## GitHub

GitHub 评论以令牌所属账号发布。汇总直接显示审查结论，汇总和行内评论都不附加工具署名。隐藏标记用于定位和更新同一账号的审查评论，不影响该账号的普通留言。草稿转为就绪时，若当前提交已有未发布的正式报告，服务会复用报告并按发布设置处理。

如果 GitHub 允许写入评论，但拒绝令牌关闭或重新打开讨论，服务会保留已核验的行内修改，继续发布其余意见，在汇总标明“待关闭”或“待重新打开”，并记录 `NOTE_RESOLVE_FORBIDDEN`。此时需要在 GitHub 上手动调整对应讨论的状态。

在 `projects.toml` 增加下表，可与原 GitLab 项目共用一个常驻服务。将项目路径和编号换成实际值。编号为 [GitHub 仓库 API](https://docs.github.com/en/rest/repos/repos#get-a-repository) 返回的数字 `id`。当前支持 GitHub.com。

```toml
[[projects]]
provider = "github"
path = "owner/repo"
project_id = 67890
listen = true
auto_review = true
review_mrs = "all"
publish = false
```

- 公开仓库可以匿名只读运行，受共享 IP 的 API 限额影响。私有仓库或长期运行时，在权限为 600 的 `.env` 中为对应数字编号填写 `GITHUB_TOKEN_67890`。推荐使用限于指定仓库的独立机器账号和细粒度令牌。读取需要 Contents 和 Pull requests 读权限。发布需要 Pull requests 写权限和相应的讨论处理权限。
- 开启自动发布时同时指定 `github_bot_login = "example-review-bot"` 和 `publish = "all"`。服务会检查令牌所属账号，写入前重新核对 PR 是否开放和头提交是否一致。只会编辑该账号带本服务标记的[汇总评论](https://docs.github.com/en/rest/issues/comments)和[行内评论](https://docs.github.com/en/rest/pulls/comments)。通过 [GitHub GraphQL](https://docs.github.com/en/graphql/reference/pulls) 解决或重开讨论。手动发布同样需要配置账号名。此方式使用用户令牌，不支持自动签发 GitHub App 安装令牌。
- 首次扫描把已有开放 PR 作为基线。每五分钟用条件请求同步开放 PR，发现新的非草稿 PR、草稿转为就绪或非草稿追加提交时入队。密集推送可能合并为一次审查，扫描间已关闭的 PR 可能不会被发现。增量和重放基于本机实际记录的版本。要立即预览已有 PR，执行 `docker compose run --rm review-bot review github:owner/repo 42 --preview-note`。该 PR 必须在审查范围内。
- 报告保存在 `reports/github-67890/mr-42/`。测试配置使用 `[github-67890]`，准备依赖镜像时也使用 `github-67890`。同编号的 GitLab 项目仍使用数字编号。更新配置后执行 `docker compose run --rm review-bot --check` 和 `docker compose up -d --force-recreate --wait`。

如果令牌能编辑评论，但 GitHub 拒绝解决或重新打开讨论，请核对仓库范围和权限。[GitHub 社区的复现](https://github.com/orgs/community/discussions/204269)显示，细粒度令牌可能还需要 Contents 读写权限。该权限也允许写入仓库内容，仅在接受此范围时启用，并将令牌限定到目标仓库。

### 可选的 GitHub Webhook

需要即时触发时，在 GitHub 项目表设置 `webhook = true`，在 `.env` 中设置 `GITHUB_WEBHOOK_SECRET_67890`，可用 `openssl rand -hex 32` 生成。为每个仓库设置独立密钥。

```sh
docker compose -f compose.yaml -f compose.webhook.yaml up -d --force-recreate --wait
```

附加配置仅将接收端口映射到宿主机 `127.0.0.1:8765`。通过受信任的 HTTPS 反向代理把可从 GitHub 访问的地址转发至 `/github`，保留原始请求体和签名头。在仓库 Webhook 设置里选择 JSON、同一密钥以及 Pull requests 事件。可选订阅 Pull request reviews、Pull request review comments、Issue comments。服务[验证签名](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)和仓库身份后唤醒 API 同步。评论事件只写入元数据日志。五分钟同步继续运行。使用 Webhook 时更新容器也需带上两个 Compose 文件。

## 普通 Git 仓库

任意平台的仓库检出到本地后可用以下命令比较两个提交。目标路径应为受信任的 Git 仓库根目录。缺省头版本为 `HEAD`，比较范围为两个提交的直接差异，忽略未提交的改动。

```sh
.venv/bin/python review_git.py /path/to/repo HEAD~1 HEAD
```

已经配置好 Compose 时也可以只读挂载完整仓库进行审查。需要确保容器能访问对应的 Git 对象和引用。

```sh
docker compose run --rm -v "/path/to/repo:/input:ro" review-bot git /input HEAD~1 HEAD
```

该模式不需要远端 API，报告写入 `reports/git/`。不会启动仓库测试、监听后续提交或发布评论。选取的代码和上下文会交由 Codex 模型审查，使用前请确认仓库允许这样处理。

## 本机运行

以下以 GitLab 为例。先用只监听模式验证连接。此时无需 Codex、Docker 或发布令牌。GitLab 监听通过出站 WebSocket 和 API 获取事件，无需给本机配置入站 Webhook。

需要 macOS、Python 3.12、Git、uv 和 GitLab CLI（`glab`）。在项目根目录执行以下命令，将示例域名换成可信的 GitLab 主机名，不含协议、端口或路径。

```sh
umask 077
uv venv --python 3.12
uv pip install -r requirements.txt
cp -n projects.example.toml projects.toml
export GITLAB_HOST=gitlab.example.com
glab auth login --hostname "$GITLAB_HOST"
```

编辑 `projects.toml`，把 [示例配置](projects.example.toml) 中的 `path` 换成目标项目路径。每个仓库使用一个独立的 `[[projects]]` 表。可在表中用 `cards_dir = "docs/guides"` 指定项目说明卡目录，路径相对仓库根目录，默认为 `docs/cards`。保留 `auto_review = false` 和 `publish = false`，然后启动监听器。

```sh
.venv/bin/python listener.py --check
.venv/bin/python listener.py
```

在另一个终端查看日志。每个项目出现 `READY` 表示订阅已就绪。首次连接会把已有 MR 记为基线，不会立即补审全部存量 MR。

```sh
tail -f "$HOME/Library/Logs/gitlab-review-bot/events.log"
```

## 预览审查

1. 确认 Git 可通过 SSH 读取目标项目，安装并登录 Codex CLI。
2. 将 [OpenAI review-agent 示例技能](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md) 保存到 `~/.codex/skills/.system/review-agent/SKILL.md`。[review.py](review.py) 会校验文件的 SHA-256，并以 `high` 推理档位运行审查。
3. 在 `projects.toml` 中修改对应项目，先限定一个 MR。将下方示例中的路径和编号换成实际值。

> **数据边界**　Codex CLI 在本机运行，差异、选中的源码和文档、历史问题摘要及检查结果会发送到模型服务。请先确认仓库允许这样处理。审查进程禁用 shell，不会把项目令牌加入模型输入或 Codex 子进程环境。

```toml
[[projects]]
path = "example-group/example-project"
listen = true
auto_review = true
review_mrs = [42]
publish = false
```

```sh
.venv/bin/python review_mr.py example-group/example-project 42 --preview-note
```

该命令生成或复用本地报告，预览汇总和行内评论，不写入 GitLab。加上 `--replay` 可在独立目录重放最近两版。草稿可手动预览，报告单独保存在 `reports/drafts/`，不作为正式审查的基线。草稿禁止发布评论。非草稿手动发布需要显式指定 `--publish` 和已核对的完整头提交 SHA，即使关闭自动发布也能单独执行。

## 发布模式

`review_mrs` 控制审查范围，`publish` 控制自动发布范围。将 `review_mrs` 改为 `"all"` 可覆盖该项目全部非草稿 MR 或 PR。修改配置后需要重启监听器。

GitLab 和 GitHub 都继续跟踪草稿状态，但草稿期间不自动审查或发布，包括指定编号的项目。发现草稿转为正式时，即使没有新提交也会检查最新版本，不逐条补审已观察到的草稿提交。已有的正式报告按提交去重。仅状态变更可能等到下一轮同步才被发现。任务出队、调用 Codex 和发布前都会重新核对状态。转回草稿时保留已有报告和评论，已启动的检查或模型调用可能在本地完成。

| `publish` | 自动审查完成后的行为 | 需要 Bot 令牌 |
| --- | --- | --- |
| `false` | 仅保存本地报告 | 否 |
| `"queue"` | 另存待发意见，暂不上传 | 否 |
| `[42]` | 仅向指定的 MR 发布，编号须在审查范围内 | 是 |
| `"all"` | 向全部非草稿 MR 或 PR 发布，要求 `review_mrs = "all"` | 是 |

在每个目标项目创建独立的项目访问令牌，使用 Reporter 角色和 `api` 范围，确认该实例允许 Bot 发布、编辑和解决自己的讨论。`api` 还允许角色范围内的其他读写操作。

```sh
cp -n .env.example .env
chmod 600 .env
```

参考 [.env.example](.env.example)，为每个项目填写一行 `GITLAB_BOT_TOKEN_<项目 ID>=<令牌>`，使用实际的数字 ID，不加引号。工作目录应只允许当前用户访问。不要用 shell 加载这个文件。

GitLab 原生模式省略 `project_id` 时使用 `glab` 和 SSH 读取项目。填写该字段后与 Compose 一样使用对应的项目令牌。

开启发布前检查 `reports/` 中的 `*.pending.md`。全项目监听会重试仍有效的待发任务。发布器核对项目、Bot 身份、MR 状态和头提交，跳过已关闭或过期的版本。多次写入与 Git 推送之间无法保证原子性。

GitHub 扫描会保留未完成的任务，直到按配置生成正式报告、写入待发文件或确认发布结果。升级时，只有与旧版预览完全匹配的待发意见会自动转换格式。手动或自动发布成功并读回后，服务在正式报告目录写入 `<SHA>.sent.md`。同一提交再次转为就绪时，自动任务会跳过已发送的意见。

同一 MR 或 PR 的手动和自动发布共用正式报告目录中的 `.publishing` 空目录锁。宿主机与容器必须共享同一个 `reports/` 目录。等待 180 秒仍被占用会报 `publication_busy`，不会抢占正在进行的发布。异常退出可能留下锁。确认宿主机及容器均无该请求的发布任务后，用 `rmdir` 移除对应的空锁目录，再核对当前提交和待发意见并重试。

## Docker 检查

将 [checks.example.toml](checks.example.toml) 复制为 `checks.toml`，GitLab 使用数字项目 ID 作为表名，GitHub 使用带 `github-` 前缀的仓库 ID。测试命令由本机操作者配置。未配置的项目会显示“未配置测试”。

测试会执行 MR 中的代码。容器禁用网络，使用非特权用户、只读根文件系统和临时工作区，不挂载宿主仓库或令牌。只从 `docker/` 子目录构建基础镜像。

```sh
docker build --target base -t local/mr-test-base:1 docker
```

`use_uv_lock = false` 时仅使用基础镜像。设为 `true` 时需要根据目标提交的 `uv.lock` 准备依赖镜像。

<details>
<summary>为 Linux ARM64 和 CPython 3.12 构建依赖镜像</summary>

只使用已审核的依赖锁、可信的本地虚拟环境和监听器已取得的提交。准备脚本会将本地安装的部分依赖复制进镜像，不要分享这些镜像或缓存。

```sh
tools="$(mktemp -d)"
uvx --from pip pip download --only-binary :all: --no-deps --dest "$tools" setuptools==80.9.0 wheel==0.45.1
docker build --network none -f docker/BuildTools.Dockerfile -t local/mr-test-build:1 "$tools"
python3.12 docker/prepare.py "$PROJECT_ID" "$COMMIT_SHA" --data-dir ./state
```

运行最后一条命令前，在安装了 `packaging` 和对应私有依赖的可信环境中，将 `PROJECT_ID` 设为项目编号，将 `COMMIT_SHA` 设为完整提交哈希。准备工具的 `--data-dir` 指向 Git 和 wheel 缓存根目录。下面的预备命令也遵循相同规则。Compose 默认使用 `./state`，自定义了 `BOT_DATA` 时替换为实际宿主机路径。原生模式省略该选项。

</details>

### 按需离线构建

在上述可信环境中，可为已审核的锁文件预备依赖。以下命令只准备构建材料，不启动测试。每个新锁摘要需要单独准备一次。

```sh
umask 077
python3.12 docker/prepare.py "$PROJECT_ID" "$COMMIT_SHA" --data-dir ./state --stage
```

工具将锁文件、校验过的 wheel 和本机私有依赖保存到 `trusted-deps/<项目编号>/<完整锁摘要>/`，拒绝覆盖现有目录。该目录含私有代码，只允许可信操作者写入，禁止上传或从 MR 复制。迁移时可在新机器重新准备。Compose 将其只读挂载给常驻服务，临时测试容器没有该挂载。

升级时，若已有的预备目录缺少 `manifest.json` 或校验失败，请等当前检查结束，由可信操作者将该摘要目录移到挂载范围外的私有备份位置。核对提交和依赖后，从可信环境重新执行上面的 `--stage` 命令。不要直接给旧文件补写清单。已缓存且锁摘要匹配的测试镜像仍可使用。

启用 `use_uv_lock` 后，服务优先检查本地镜像。镜像缺失时，测试进程核对锁文件摘要，并按预备时生成的 `manifest.json` 逐一校验文件名和 SHA-256。核对通过后使用本地 `local/mr-test-build:1` 和服务自带的 [Deps.Dockerfile](docker/Deps.Dockerfile) 离线构建，再核对镜像标签中的完整摘要。服务不会根据 MR 下载依赖或运行 MR 提供的构建指令来制作镜像。

缺少有效锁文件、预备材料不足、镜像摘要不匹配或离线构建失败时，服务保留静态审查，在汇总中标记“未执行测试”，具体原因只写到本地报告和日志。已执行的测试失败仍会触发基线对照。报告按提交缓存，补齐环境不会自动覆盖旧报告。需要单独复查时，可用 `docker compose run --rm review-bot review example-group/example-project 42 --replay --preview-note` 在独立目录重放最近版本，不发布评论。

## 运行与排查

测试环境不可用、审查重试耗尽或评论发布异常时，监听器会同时写入事件日志和同目录的 `alerts.log`。Compose 默认保存在 `./logs/`，可用 `tail -F logs/alerts.log` 查看。设置 `BOT_LOGS` 后使用对应目录。告警只保存在本机。

| 环节 | 行为与排查入口 |
| --- | --- |
| [事件监听](listener.py) | GitLab 独立订阅流水线、差异和评论。GitHub 使用[仓库扫描](github_provider.py)和可选的[签名通知](github_hooks.py)。全项目审查还会定期通过 API 补查版本。评论不会触发重复审查。 |
| [上下文收集](context.py) | 从 Git 对象读取适用的 `AGENTS.md`、相关源码和 `cards_dir` 中的关联文档。 |
| [版本比较](review.py) | 首次比较合并基准与头提交，后续与上次审查版本比较。合并基准变化时重新全量审查。 |
| [测试验证](checks.py) | 检查 Docker 镜像和锁摘要，再执行已配置的检查。完整报告保存在 `reports/`。 |
| [汇总](notes.py) 与 [发布](publish.py) | 按问题编号和 Bot 身份识别讨论。旧问题未被提及、文件移动或测试通过都不足以证明修复。 |

运行状态和裸仓库保存在 `~/Library/Application Support/gitlab-review-bot/`。同一 macOS 用户下的多个工作目录共享此路径，请避免混用不同 GitLab 实例。新终端需重新设置 `GITLAB_HOST`。

前台运行时可用 Ctrl+C 停止并重新启动。若自行安装了名为 `local.gitlab-review-bot` 的 LaunchAgent，需在其中设置 `PATH` 和 `GITLAB_HOST`，可用 `.venv/bin/python listener.py --reload` 重载。

需要通过代理访问模型服务时，在启动环境或 LaunchAgent 中设置 `CODEX_HTTPS_PROXY`。审查器会将该值作为 `HTTPS_PROXY` 传给 Codex CLI。留空时审查器不传入代理设置。

实际的 `projects.toml`、`checks.toml`、`.env`、`trusted-deps/`、日志、报告、缓存和本机服务配置均不应入库。分享前用 `git status` 和 `git diff --cached` 检查最终变更。
