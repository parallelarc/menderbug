<p align="center">
  <img src="docs/assets/menderbug-banner.gif" width="680" alt="Menderbug">
</p>

<h1 align="center">Menderbug</h1>

<p align="center">
  <a href="https://github.com/parallelarc/menderbug/actions/workflows/tests.yml"><img src="https://github.com/parallelarc/menderbug/actions/workflows/tests.yml/badge.svg?branch=main" alt="主分支测试"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-586575" alt="MIT 许可证"></a>
</p>

<p align="center">
  <strong>极薄外壳、宿主机原生双 Codex 协同的 PR 审查与 Issue 开发机器人</strong><br>
  直连本机 <code>codex app-server</code>，在桌面端 <code>Codex.app</code> 实时直播工作全过程，支持 GitHub 与 GitLab。
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
  &nbsp; | &nbsp;
  <a href="#核心设计">核心设计</a> · <a href="#工作流与反扯皮机制">工作流</a> · <a href="#快速开始">快速开始</a> · <a href="docs/configuration.md">配置指南</a>
</p>

> *“修修标志牌，补补灯柱，要我说让它们坏吧！修得越多，我的手艺就越精湛。我有时候真怀疑，整个圣巢还有哪只虫子能比我更快乐。”*
> —— 《空洞骑士》[维修虫的日记](https://hollowknight.wiki/w/Menderbug)

---

## 核心设计

Menderbug 摒弃了笨重的容器嵌套与死板的大 JSON 输入输出脚手架，采用 **「极薄确定性护栏 + 原生持久 Codex 会话」** 架构（无必装的第三方 Python 依赖）：

1. **`Codex.app` 实时可见的持久会话**：每个任务的 `Dev Agent` 与 `Review Agent` 都是通过本机 `codex app-server` 创建的真实持久线程（完整保留你本机配置的 Skills、`AGENTS.md` 与并行子 Agent 能力），打开 `Codex.app` 即可实时观看推理、检索与测试过程。每回合结束后，守护进程会释放写锁，方便你在桌面端继续对话。桌面端占用写锁时，守护进程会在每次轮询时重试原会话，保留历史记录。任务合并或关闭后自动归档。
2. **唯一白名单主控串（物理防提示词注入）**：外部路人的评论永远无法进入模型上下文。所有需求与讨论由协调器按 `trusted_users` 白名单过滤提取，Agent 在无令牌工作区内统一通过免安装纯标准库脚本 `mb.py` 获取上下文并提交动作。
3. **独立工作区与单飞并发合并**：`Dev` 与 `Review` 各自拥有物理隔离的 Git 工作区；同一任务严格执行 `Single-Flight + Dirty` 信箱合并，绝不并发撞车、也不漏掉运行期间的新留言。

## 工作流与反扯皮机制

只有将开放的 Issue 或同仓库非草稿 PR/MR **指派（Assign）** 给机器人账号时才会触发工作（接手点 `👀`，提交动作点 `🚀`，取消指派立即中断）：

- **脚本化标准动作（零环境污染）**：Agent 在工作区内仅调用免安装脚本 `python3 .../mb.py`：
  - `mb.py context`：读取净化后的需求与白名单主控串讨论；
  - `mb.py deliver` *(仅 Dev)*：推送已提交的特性分支，创建/更新 PR 或 MR 并交棒给 `Review`；
  - `mb.py review --approve | --request-changes` *(仅 Review)*：在只读工作区核实代码与测试后发布审查结论；
  - `mb.py ask-human [--push]`：提问澄清，或行使拒修挂起权等待维护者拍板。
- **双保险终结 AI 左右互搏**：
  1. **开发对等否决/挂起权**：`Dev Agent` 遇到过度工程、偏离需求或吹毛求疵的边缘假想反例时，有权拒绝修改（或仅先 `--push` 认同的实质修复），直接调用 `mb.py ask-human` 停机交由维护者裁决；
  2. **轮次硬熔断**：自动交手达到 `max_rounds`（默认 3 轮）仍未收敛时，外层自动挂起等待人工拍板。最终合并始终由人类完成。

Menderbug 为 Issue 任务保留 `menderbug/issue-<编号>` 分支。关联 PR/MR 合并或关闭，或尚未创建 PR/MR 的 Issue 直接关闭时，守护进程会尝试删除对应的远端分支。新建 GitLab MR 时也会默认勾选合并后删除源分支。清理会跳过默认分支，独立审查不会删除源分支。

## 快速开始

需要本机已安装 **Python 3.11+**、**Git** 并已登录 **Codex CLI**。可以直接将本仓库的 [INSTALL.md](INSTALL.md) 交给本机编程 Agent 自动完成接入，或手动执行：

```sh
umask 077
PYTHONPATH=src python3 -m menderbug secret init
# 参考 examples/github.toml 或 examples/projects.toml 编辑 projects.toml
PYTHONPATH=src python3 -m menderbug secret token github 67890 < /private/path/github-token
PYTHONPATH=src python3 -m menderbug --check
PYTHONPATH=src python3 -m menderbug
```

安装可选的 `websockets` 包后，Menderbug 通过 Unix WebSocket 连接共享 Codex 服务。缺少该包或共享服务不可用时，自动启动本机 `codex app-server --stdio`，详见[启动与预检](docs/operations.md#启动与预检)。

## 可选：飞书 / Lark 应用通知

为自建应用开通向目标用户或群聊发消息的权限，再为所有仓库统一导入配置：

```sh
PYTHONPATH=src python3 -m menderbug secret feishu app-id < /private/path/app-id
PYTHONPATH=src python3 -m menderbug secret feishu app-secret < /private/path/app-secret
PYTHONPATH=src python3 -m menderbug secret feishu receive-id < /private/path/receive-id
PYTHONPATH=src python3 -m menderbug --check
```

`--check` 仅验证应用鉴权，不发测试消息。宿主机只在请求人工裁决、审查通过待合并、人类原生 PR/MR 审查需修改、会话写锁持续占用（默认 120 秒）、达到轮次上限或连续失败 3 次挂起时通知（发往群聊时自动 `@` 对应作者）。Issue 内部交接与重试保持静默。单仓库可设置 `feishu_notify = false` 关闭，或通过 `feishu_receive_ids = [...]`（及 `.env` 中逗号分隔的 ID / 飞书链接）同时通知多个群与联系人；接收人类型、`@` 映射覆盖、Lark 主机与项目级覆盖见[飞书应用通知](docs/configuration.md#飞书应用通知)。

更多细节请参阅 [安装指南](INSTALL.md)、[配置指南](docs/configuration.md)、[运维指南](docs/operations.md)、[架构导览](docs/architecture.md) 与 [安全说明](SECURITY.md)。
