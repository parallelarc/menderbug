# 源码导览

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [仓库配置](configuration.md) · [容器测试](checks.md) · [升级与排查](operations.md)

## 一次指派如何完成审查或交付

```mermaid
flowchart TD
    GL[GitLab WebSocket 订阅与补查] --> Policy{已指派给机器人、非草稿且来源可信}
    GH[GitHub ETag 条件轮询或 Webhook 唤醒] --> Policy
    Policy -->|PR / MR 审查| AckPR[立即回复 eyes 表情并按仓库排队]
    Policy -->|Issue 处理| AckIss[立即回复 eyes 表情并校验协作者上下文]
    AckPR -->|未配置测试| Review[只读沙箱或可信仓库一次性容器 Codex 审查]
    AckPR -->|配置了测试| Checks[断网临时容器验证]
    Checks --> Review
    Review --> Report[保存本地报告，允许发布时更新汇总与行内讨论并回复 rocket]
    AckIss --> AgentBox[无凭证只读一次性容器运行 codex exec]
    AgentBox -->|需求待确认| Clarify[回复编号澄清问题，等待成员补充]
    AgentBox -->|产出补丁| Gate[路径与凭证扫描及可选断网容器复验]
    Gate --> OpenPR[推送 menderbug/issue-N 分支，创建 PR/MR 并回复 rocket]
    OpenPR --> Assigned[指派机器人并读回确认]
    Assigned --> Accept[断网验证及独立只读验收]
    Accept -->|有待处理项| Repair[开发容器逐项修复或提供反例]
    Repair -->|验证后追加提交或一次异议| Accept
    Accept -->|明确通过| Human[等待人工合并]
    Human -->|新提交| Accept
    Human -->|增量同步发现新意见| Repair
    Accept -->|冲突或无法收敛| Pause[请求人工介入]
    Pause -->|有权限的成员确认继续| Accept
```

## 从哪里开始读

本机 Agent 按[安装指南](../INSTALL.md)识别仓库、配置和验收服务。[Compose 文件](../compose.yaml) 定义常驻服务 `menderbug`、先行检查服务 `preflight` 以及 `tools` profile 下的断网导密服务 `secret` 和依赖准备服务 `prepare`。预检在一次性容器中运行 `python -m menderbug --check`，通过后才重建常驻容器。启动后任务在容器内自动运行，安装 Agent 可以退出。

构建阶段由 [Menderbug.Dockerfile](../docker/Menderbug.Dockerfile) 通过 [install_codex.py](../docker/install_codex.py) 与 [install_skill.py](../docker/install_skill.py) 校验固定版本摘要，下载官方 Codex 运行时和审查技能。镜像把 [src/menderbug/](../src/menderbug/) 复制到 `/app/menderbug/`，以 `python -m menderbug` 启动。容器内挂载路径独立于 Python 源码目录。

| 要了解的行为 | 源码入口 |
| --- | --- |
| 配置校验、权限切换、预检输出与容器调度进程 | [`__main__.py`](../src/menderbug/__main__.py) |
| 断网工作区初始化、标准输入导密与 `--replace` 换密 | [secrets.py](../src/menderbug/secrets.py) |
| 服务启动、监听重连、日志与健康检查 | [service.py](../src/menderbug/service.py) |
| 本机配置、凭证、审查范围和 Fork 授权 | [projects.py](../src/menderbug/projects.py) 与 [paths.py](../src/menderbug/paths.py) |
| GitHub 的 PR/Issue 同步、[自动指派](../src/menderbug/github/assignment.py)、Webhook 和评论 | [github/](../src/menderbug/github/) |
| GitLab 项目机器人和共享服务账号校验、MR/Issue 订阅、补查和讨论 | [gitlab/](../src/menderbug/gitlab/) |
| 排队、去重、轮转与重启恢复 | [admission.py](../src/menderbug/review/admission.py) 与 [worker.py](../src/menderbug/review/worker.py) |
| Git 快照、检查与只读模型执行器 | [context.py](../src/menderbug/review/context.py)、[checks.py](../src/menderbug/review/checks.py)、[codex.py](../src/menderbug/review/codex.py)、[runner.py](../src/menderbug/runner.py) |
| 讨论筛选与平台数据来源 | [discussions.py](../src/menderbug/review/discussions.py)、[GitHub](../src/menderbug/github/discussions.py)、[GitLab](../src/menderbug/gitlab/discussions.py) |
| 历史问题、行内定位与待发恢复 | [notes.py](../src/menderbug/publication/notes.py)、[threads.py](../src/menderbug/publication/threads.py)、[delivery.py](../src/menderbug/publication/delivery.py) |
| 飞书 / Lark 审查与 Issue 互动卡片通知 | [feishu.py](../src/menderbug/publication/feishu.py) |
| Issue 监听、一次性容器 Agent 与 PR/MR 交付 | [issues/](../src/menderbug/issues/) |

监听进程按已启用的功能分别启动 4 个 Issue 工作线程和 4 个 PR/MR 审查线程。两类队列分别按仓库和请求编号去重，跟踪运行中任务和后续更新。审查线程完成发布后才释放相应请求的执行权。调度进程通过最多 8 对独立的 Unix 套接字接收请求。每次调用独占一条通道直至收到响应，即使两个任务使用同一个提交，也能分别传递输入和结果文件。只有调度进程可以访问 Docker 引擎。

[Issue 后续处理](../src/menderbug/issues/cycle.py)沿用有界 Issue 队列、每个 Issue 的文件锁和原子 JSON 状态。创建前保存意图，创建后记录请求编号、身份、分支、提交及脱敏需求。每次推进一轮开发或[独立验收](../src/menderbug/review/acceptance.py)。推送前保存候选提交，发布前保存待发内容，重启时核对远端分支和机器人已有回复。普通审查队列跳过这些请求。

[意见同步](../src/menderbug/issues/feedback.py)复用 Issue 扫描轮转。GitHub 续读审查尾页，每轮另查一页历史审查以发现正文编辑。普通评论和行内评论的游标最远推进到本轮扫描开始时刻，下次读取时重叠一秒。GitLab 检查审查者状态，按更新时间倒序读到上次记录的位置，有新增或仍在排队的行内意见或回复时再定位讨论串。所有读取成功后，才将游标、评论编号和内容摘要与待核实项一起保存。

同一轮尚未交给开发会话的意见保留脱敏后的正文和可见的原讨论，跨次同步按 UTF-8 合计最多 64 KiB。超限时丢弃本次暂存结果，保留原游标，在 Issue 和请求上提示人工处理。原评论精简并确认恢复后，服务重新读取整批意见。对仍在开发队列里的同一来源，沿用原编号更新正文。GitHub 按编号补读本轮轮转未覆盖的排队审查。即使回复本身未更新，GitHub 也会按讨论根编号刷新原文，GitLab 则按讨论串核对。改成纯表态的意见会撤出开发队列，原编号不再复用。若此前已通过且只有这些意见触发了跟进，提交、基准和需求均未改变时可恢复原结论。扫描结束时再计入未编辑的排队项，避免读取顺序影响预算。已完成开发回复的意见再次编辑时会获得新编号。

GitHub 单独记录待提交的审查编号，草稿不阻碍行内评论游标前进。读完行内增量后，按编号核对草稿和未知审查的当前状态，无法确认时暂缓合并提示。首次发现已提交的审查时，按审查编号补读行内评论，以发现其他账号在游标时间之前写下、提交后才公开的意见。若 GitHub 补读与增量结果中同一评论的正文不一致，或 GitLab 的评论列表与讨论串正文不一致，保留旧游标供重试。两个平台都会逐条复查本轮增量中跨过的整页评论，核对编号、可见性和正文摘要，首条变化即停止本次读取。分页或正文变化时，从原游标重读一次。若发现新意见后同步失败，或重读后仍不一致，服务会保留旧游标，撤销旧通过结论，在两处提示暂缓合并。服务将这一步单独记为 `sync`，完整同步后再将意见交给开发会话。若只剩表态，且提交、基准和需求都未改变，则恢复原结论，无需调用模型。新提交或基准变化仍触发独立复审。

[表态识别](../src/menderbug/issues/acknowledgements.py)只在判断是否需要跟进时规范化 Markdown、表情和空白。兼容字符规范化时保留表情，在移除列表标记前识别箭头连接的运算符替换。表情不转换成数字。英文单词之间保留分隔，汉字之间的装饰和空白可省略。单个 `+1` 或 `-1` 可表示投票，多个数值按待核实的修改建议处理。正文和去重摘要仍对应平台原文。只有整条内容可解释为确认或表态时才忽略，修改请求始终进入处理流程。

发布前保存评论类型、回复目标和正文摘要。读回确认后，在同一次状态更新中保存回执、讨论根并移除待发项。分支更新或暂停时，尚未确认的逐项开发回复和有明确回复目标的复审意见保留原提交、轮次和发布标记。回复目标可以是讨论串，也可以是普通评论或整体审查的来源编号。恢复后先按当前提交核对权限和指派，补齐回复后再独立复审。若平台写入后响应丢失，即使提交变化，后续同步也能核对作者和发布记录，补记评论编号并恢复讨论串。同步和主动读回共用已确认的回执。发布合并提示时若最后一次同步找回此前的写入，服务会直接完成出队，不会重复发布。发布合并提示前再次同步，避免遗漏开发或复审期间的新意见。

两个平台各自处理身份、字段和远端写入。修改共用的审查或 Issue 规则时，同时检查两种平台的行为。修改发布逻辑时，使用模拟接口覆盖重复事件、写入中断、提交变化和讨论状态变化。

## 项目回归测试

在已启动 Docker 的机器上，从仓库根目录运行以下命令。无需安装服务、配置仓库或登录 Codex。

```sh
./tests/run
```

[测试入口](../tests/run)构建独立的 `tests` 镜像，首次构建需要联网获取基础镜像、Git 和 Python 依赖。随后在断网、只读的临时容器中运行 Python 标准库 `unittest`。用例使用临时文件、Git 快照和模拟的平台与模型响应，不挂载本机配置或 Docker 套接字。每次运行结束时只清理自己的容器和镜像标签，保留 Docker 构建缓存。

[GitHub Actions](../.github/workflows/tests.yml) 在 PR 和推送到 `main` 时运行同一命令，覆盖配置初始化与导密、事件与排队、增量审查、评论发布、Issue 自动处理与飞书通知逻辑。修改镜像配方或升级 Codex CLI 后，可在已登录 Codex 的本机运行 `./tests/smoke-agent` 对真实一次性隔离容器做端到端验证。真实平台权限、Codex 登录和 macOS 文件访问控制仍需按[安装指南](../INSTALL.md)验收。要在审查或 Issue 交付时执行目标仓库的测试，见[容器测试](checks.md)。

## 部署文件

- 根目录保留统一 [Compose 文件](../compose.yaml)和可选的 [Webhook](../compose.webhook.yaml) 叠加文件。示例统一放在 [examples/](../examples/)，机器人头像、GitHub Social Preview（[`social-preview.png`](assets/social-preview.png)）与像素动画资源存放在 [docs/assets/](assets/)。
- [docker/](../docker/) 存放镜像配方（包括 [Menderbug.Dockerfile](../docker/Menderbug.Dockerfile)、[Agent.Dockerfile](../docker/Agent.Dockerfile) 与 [Deps.Dockerfile](../docker/Deps.Dockerfile)）和构建脚本。[.dockerignore](../.dockerignore) 控制发送给构建器的文件。新增运行时资源时，核对生产镜像中的文件。
- 凭证、Git 缓存和[运行数据](operations.md#本地数据)只保存在本机。验证新版本时使用独立的目录和镜像标签，避免同时启动两个实例处理同一批请求。

### 原会话恢复

[监听器](../src/menderbug/sessions.py)持有任务文件锁，原子保存最近一次成功的检查点。工作区和授权每次重新建立。[会话读写模块](../src/menderbug/session_io.py)只保留当前任务恢复所需的记录，格式与镜像固定的 CLI 版本配套。升级 CLI 时同步核验格式并运行 `./tests/smoke-sessions`。此测试使用四个断外网的一次性容器和容器内模拟响应，验证开发、审查分别续接相同 ID，保留输出约束且上下文互不混用。首次构建镜像可能需要联网。
