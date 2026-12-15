# GitLab Review Bot

在 macOS 上监听 GitLab 合并请求，用本机 Codex CLI 执行审查。首次比较合并基准和当前提交，后续比较上一次审查的版本和新版本。合并基准改变时重新做全量审查。

## 工作方式

- [listener.py](listener.py) 用每个项目独立的 WebSocket 订阅流水线、差异和评论。开启全部 MR 审查后，还会定期通过 API 补查版本。已有 MR 在首次连接时建立基线。新评论不会触发重复审查。
- [review.py](review.py) 从 Git 对象读取差异、适用的 AGENTS.md、相关源码和历史报告。[context.py](context.py) 也会查找 docs/cards/ 中关联的 Markdown 文档。审查使用 high 推理档位。
- [checks.py](checks.py) 按本地配置在隔离的 Docker 容器内执行检查。没有指定检查时，报告标记为未配置测试。
- [notes.py](notes.py) 和 [publish.py](publish.py) 维护一条 Bot 汇总和每个问题的行内讨论。发现明确修复证据时，原地编辑原评论，写入确认修复的提交、位置和依据，读回核对后解决讨论。复发或风险加重时更新同一评论，不追加回复。无法可靠定位时在汇总里说明。

## 先验证监听

需要 Python 3.12、Git、uv、已登录的 glab 和可访问目标项目的 SSH 配置。使用可信的 GitLab 主机。一个工作目录只用于一个 GitLab 实例，避免不同主机复用项目编号、报告或凭证。

```sh
umask 077
uv venv --python 3.12
uv pip install -r requirements.txt
cp -n projects.example.toml projects.toml
export GITLAB_HOST=gitlab.example.com
```

将 GITLAB_HOST 换成自己的 GitLab 域名，不含协议、端口和路径。在本地 projects.toml 中，将 [示例项目](projects.example.toml) 替换为自己的仓库路径。每个项目使用一个独立的 [[projects]] 表。首次运行保留只监听设置。

```sh
glab auth login --hostname "$GITLAB_HOST"
.venv/bin/python listener.py --check
.venv/bin/python listener.py
```

检查 ~/Library/Logs/gitlab-review-bot/events.log 是否出现每个项目的 READY 记录。运行状态和裸仓库在 ~/Library/Application Support/gitlab-review-bot/，报告在 reports/。如已自行安装名为 local.gitlab-review-bot 的 LaunchAgent，可使用 --reload 重载。需要在 LaunchAgent 中单独配置 PATH 和 GITLAB_HOST。

## 开启审查

需安装并登录 Codex CLI。将 [OpenAI review-agent 示例技能](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md) 放在 ~/.codex/skills/.system/review-agent/SKILL.md。服务按 review.py 中的 SHA-256 校验该文件。此仓库不分发技能内容。

启用前确认允许把目标仓库的差异、选中的源码与文档、历史问题摘要和检查结果发送给模型服务。审查进程禁止调用 shell，发布凭证由单独的发布器读取。不要在代码、配置样例、测试输出中放入密钥。

在本地 projects.toml 对应的项目表内使用以下设置，替换示例项目路径。希望限定范围时，可将 review_mrs 改为 MR 编号数组，例如 [42]。

```toml
[[projects]]
path = "example-group/example-project"
listen = true
auto_review = true
review_mrs = "all"
publish = false
```

重启监听器使配置生效。也可手动预览某个 MR 的审查结果。

```sh
.venv/bin/python review_mr.py example-group/example-project 42 --preview-note
```

手动预览会在本地生成或复用报告，不向 GitLab 写评论。加上 --replay 可在独立目录重放最近两版。只有显式使用 --publish 并提供核对过的完整头提交 SHA 才执行手动发布。

## 可选的 Bot 发布

1. 在目标项目创建独立的项目 Bot 令牌，使用 Reporter 角色及 api 范围。确认项目允许此角色发布、编辑和解决自己的讨论。api 授权包括该角色可用的其他读写操作。
2. 将 [.env.example](.env.example) 复制为 .env，变量名后缀使用实际 GitLab 项目 ID，每个项目填入各自的令牌。文件格式为裸 KEY=value。执行 chmod 600 .env，并将工作目录限制为仅自己可访问。不要用 shell 加载此文件。
3. 将 publish 设为 "queue" 仅保存待发意见，设为 [42] 只向指定 MR 发布，设为 "all" 跟随全项目审查范围，包括草稿。重启前先检查待发意见，开启发布会处理仍有效的待发任务。

发布前重新校验项目、Bot 身份、MR 状态和头提交。已关闭或过期的版本不发送。GitLab 不保证多次 API 写入和新推送之间的原子性。发布器按问题编号和 Bot 身份识别已有讨论。测试通过、文件移动或审查遗漏旧问题均不能单独证明修复。

## 可选的 Docker 检查

复制 [checks.example.toml](checks.example.toml) 到 checks.toml，使用项目 ID 作为表名。命令只能由本机操作者配置。测试会执行来自 MR 的代码。容器禁用网络，使用非特权用户、只读根文件系统和临时工作区，不挂载宿主仓库或令牌。只从 docker/ 子目录构建基础镜像。

```sh
docker build --target base -t local/mr-test-base:1 docker
```

use_uv_lock 为 false 时仅使用基础镜像。为 true 时需要按目标提交的 uv.lock 手动准备依赖镜像。随附的准备脚本面向 Linux ARM64 和 CPython 3.12。仅用已审核的依赖锁、可信的本地虚拟环境和监听器已取得的提交。脚本会将本地安装的部分依赖复制进镜像，不要分享这些镜像或缓存。

```sh
tools="$(mktemp -d)"
uvx --from pip pip download --only-binary :all: --no-deps --dest "$tools" setuptools==80.9.0 wheel==0.45.1
docker build --network none -f docker/BuildTools.Dockerfile -t local/mr-test-build:1 "$tools"
python3.12 docker/prepare.py "$PROJECT_ID" "$COMMIT_SHA"
```

最后一条命令需在安装了 packaging 和对应私有依赖的可信环境中运行，PROJECT_ID 和 COMMIT_SHA 分别由操作者指定为项目编号和完整提交哈希。镜像缺失或锁摘要不匹配会终止该次检查。

## 分享前检查

只分享源码、示例配置和说明。实际 projects.toml、checks.toml、.env、日志、报告、缓存和本机服务配置均不应入库。分享前用 git status 和 git diff --cached 检查最终变更。
