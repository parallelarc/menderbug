# GitLab Review Bot

在 macOS 上运行的 GitLab 合并请求（MR）审查机器人。用本机 Codex CLI 审查多个仓库，首次全量审查，后续只看新增差异。可以只保存本地报告，也可以让项目 Bot 在 GitLab 上维护一条汇总评论和对应的行内讨论。

[快速开始](#快速开始) · [预览审查](#预览审查) · [发布模式](#发布模式) · [Docker 检查](#docker-检查) · [运行与排查](#运行与排查)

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

## 快速开始

先用只监听模式验证连接。此时无需 Codex、Docker 或发布令牌。监听器通过出站 WebSocket 和 GitLab API 获取事件，无需给本机配置入站 Webhook。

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

> **数据边界**　Codex CLI 在本机运行，差异、选中的源码和文档、历史问题摘要及检查结果会发送到模型服务。请先确认仓库允许这样处理。审查进程禁用 shell，GitLab 发布令牌由独立的发布器读取。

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

该命令生成或复用本地报告，预览汇总和行内评论，不写入 GitLab。加上 `--replay` 可在独立目录重放最近两版。手动发布需要显式指定 `--publish` 和已核对的完整头提交 SHA，即使关闭自动发布也能单独执行。

## 发布模式

`review_mrs` 控制审查范围，`publish` 控制自动发布范围。将 `review_mrs` 改为 `"all"` 可覆盖该项目所有 MR，包括草稿。修改配置后需要重启监听器。

| `publish` | 自动审查完成后的行为 | 需要 Bot 令牌 |
| --- | --- | --- |
| `false` | 仅保存本地报告 | 否 |
| `"queue"` | 另存待发意见，暂不上传 | 否 |
| `[42]` | 仅向指定的 MR 发布，编号须在审查范围内 | 是 |
| `"all"` | 向全部 MR 发布，要求 `review_mrs = "all"` | 是 |

在每个目标项目创建独立的项目访问令牌，使用 Reporter 角色和 `api` 范围，确认该实例允许 Bot 发布、编辑和解决自己的讨论。`api` 还允许角色范围内的其他读写操作。

```sh
cp -n .env.example .env
chmod 600 .env
```

参考 [.env.example](.env.example)，为每个项目填写一行 `GITLAB_BOT_TOKEN_<项目 ID>=<令牌>`，使用实际的数字 ID，不加引号。工作目录应只允许当前用户访问。不要用 shell 加载这个文件。

开启发布前检查 `reports/` 中的 `*.pending.md`。全项目监听会重试仍有效的待发任务。发布器核对项目、Bot 身份、MR 状态和头提交，跳过已关闭或过期的版本。多次写入与 Git 推送之间无法保证原子性。

## Docker 检查

将 [checks.example.toml](checks.example.toml) 复制为 `checks.toml`，用项目 ID 作为表名。测试命令由本机操作者配置。未配置的项目会显示“未配置测试”。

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
python3.12 docker/prepare.py "$PROJECT_ID" "$COMMIT_SHA"
```

运行最后一条命令前，在安装了 `packaging` 和对应私有依赖的可信环境中，将 `PROJECT_ID` 设为项目编号，将 `COMMIT_SHA` 设为完整提交哈希。镜像缺失或锁摘要不匹配会终止该次检查。

</details>

## 运行与排查

| 环节 | 行为与排查入口 |
| --- | --- |
| [事件监听](listener.py) | 每个项目独立订阅流水线、差异和评论。全项目审查还会定期通过 API 补查版本。评论不会触发重复审查。 |
| [上下文收集](context.py) | 从 Git 对象读取适用的 `AGENTS.md`、相关源码和 `cards_dir` 中的关联文档。 |
| [版本比较](review.py) | 首次比较合并基准与头提交，后续与上次审查版本比较。合并基准变化时重新全量审查。 |
| [测试验证](checks.py) | 检查 Docker 镜像和锁摘要，再执行已配置的检查。完整报告保存在 `reports/`。 |
| [汇总](notes.py) 与 [发布](publish.py) | 按问题编号和 Bot 身份识别讨论。旧问题未被提及、文件移动或测试通过都不足以证明修复。 |

运行状态和裸仓库保存在 `~/Library/Application Support/gitlab-review-bot/`。同一 macOS 用户下的多个工作目录共享此路径，请避免混用不同 GitLab 实例。新终端需重新设置 `GITLAB_HOST`。

前台运行时可用 Ctrl+C 停止并重新启动。若自行安装了名为 `local.gitlab-review-bot` 的 LaunchAgent，需在其中设置 `PATH` 和 `GITLAB_HOST`，可用 `.venv/bin/python listener.py --reload` 重载。

需要通过代理访问模型服务时，在启动环境或 LaunchAgent 中设置 `CODEX_HTTPS_PROXY`。审查器会将该值作为 `HTTPS_PROXY` 传给 Codex CLI。留空时审查器不传入代理设置。

实际的 `projects.toml`、`checks.toml`、`.env`、日志、报告、缓存和本机服务配置均不应入库。分享前用 `git status` 和 `git diff --cached` 检查最终变更。
