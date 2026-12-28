# 源码导览与架构说明

Menderbug 采用 **「极薄协调外壳（Thin Harness）+ 宿主机原生持久 Codex 会话（Fat Agent）」** 架构，独立运行仅需 Python 标准库，复用共享服务时使用可选的 `websockets` 包。

```mermaid
flowchart LR
    GH["GitHub / GitLab API"] <-->|"白名单拉取 & 代发评论/Push"| Coord["ProjectCoordinator<br/>(单飞锁 + 3 轮硬熔断)"]
    Coord <-->|"JSON-RPC 2.0"| AppSrv["本机 codex app-server<br/>(Codex.app 实时同步)"]
    Coord -->|"可选：异步通知维护者"| Feishu["飞书 / Lark 自建应用"]
    AppSrv --> Dev["[Dev] 持久会话<br/>独立克隆工作区"]
    AppSrv --> Rev["[Review] 持久会话<br/>独立检出工作区"]
    Dev <-->|"mb.py (文件信箱)"| Coord
    Rev <-->|"mb.py (文件信箱)"| Coord
```

## 模块职责

| 文件 | 职责 |
| :--- | :--- |
| `src/menderbug/config.py` | 解析 `projects.toml` 与私有 `.env`（强制 `0600`），管理 `state/` 与 `logs/` 路径及密钥脱敏。 |
| `src/menderbug/feishu.py` | 宿主机飞书客户端：线程安全缓存并提前刷新租户令牌，令牌失效时重试一次。协调器为每个项目串行异步发送，Codex 子进程不继承 `FEISHU_*`。 |
| `src/menderbug/providers.py` | GitHub 与 GitLab 统一 REST 接口适配，支持 `ETag` `304` 缓存、分页及可选的 GitHub HMAC Webhook 即时唤醒。 |
| `src/menderbug/worktrees.py` | 维护无磁盘令牌的本地裸仓库缓存（`state/repos/`），为每个 `Dev` 与 `Review` 会话分配物理隔离的本地克隆工作区（`state/worktrees/`）。 |
| `src/menderbug/codex_rpc.py` | 连接本机 `codex app-server`（优先通过 Unix WebSocket 连接共享服务，自动回退 `--stdio`），管理持久线程的 `thread/start`、`thread/name/set`、`thread/resume`、`turn/start`、`turn/interrupt`、`thread/unsubscribe` 与 `thread/archive`。 |
| `src/menderbug/mb.py` | 免安装纯标准库脚本（兼容 Python 3.9+），供 Agent 在沙箱工作区内通过 `.git/menderbug-mailbox` 指向的专属 `state/mailboxes/` 原子文件信箱调用 `context`、`deliver`、`review` 和 `ask-human`。 |
| `src/menderbug/coordinator.py` | 核心单飞调度与状态机：按 `trusted_users` 提取唯一主控串、执行 `Single-Flight + Dirty` 事件合并、兑现 `Dev` 拒修挂起权（`ask-human`）以及 `max_rounds` 硬上限熔断。 |
| `src/menderbug/__main__.py` | 命令行入口：常驻服务、只读预检 `--check` 与标准输入导密 `secret`。 |

## 会话写锁与恢复

Issue 开发、关联 PR/MR 审查和独立审查共用同一套回合逻辑。协调器取得线程 ID 后，在进入回合前保存 ID 并清除等锁状态。回合完成、被打断或抛出异常时，`finally` 都会调用 `thread/unsubscribe` 释放写锁。退订时线程已卸载、已退订或连接中断，均保留原回合结果。归档仍由任务终态触发。

恢复已有会话时，`thread/resume` 的错误决定后续动作。

| 错误 | 处理 |
| :--- | :--- |
| `already has an active writer` | 客户端抛出携带原线程 ID 的 `CodexThreadBusyError`。协调器记录[等锁状态](operations.md#会话等待写锁)，保留待办任务，结束本次调度并等待下次轮询。 |
| 会话记录缺失（`no rollout found` 或 `not found`） | 调用 `thread/start` 创建替代会话并保存新 ID。 |
| 超时、断连等其他 RPC 错误 | 保留原 ID，交给已有的失败计数与重试逻辑。 |

## 项目回归测试

运行 `./tests/run` 执行 `tests/` 下的全部离线测试：
- `tests/test_config.py`：配置校验、`.env` 权限检查与凭证脱敏；
- `tests/test_feishu.py`：内存 HTTP 桩验证租户令牌缓存、失效重试、消息格式及错误脱敏；
- `tests/test_providers.py`：GitHub `ETag`/分页/Webhook 与 GitLab 保密过滤/系统备注过滤；
- `tests/test_codex_rpc.py`：`codex app-server` JSON-RPC 握手、交错通知、审批自动拒绝与中途打断；
- `tests/test_workflow.py`：基于真实本地 Git 仓库与 `mb.py` 子进程的端到端双 Agent 交付、路人提示词注入拦截、开发拒修挂起（`ask-human --push`）、致谢静默休眠、轮次熔断与并发单飞合并；
- `tests/test_cli.py`：密钥初始化/导入、`--check` 预检、未提交脏工作区拦截、`@review` 定向路由与独立 PR 审查。
