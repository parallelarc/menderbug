# 运维与可观测性指南

## 启动与预检

- **只读预检**（检查 Git、本机 `codex app-server` 连通性、`.env` 权限与平台仓库凭证）：
  ```sh
  PYTHONPATH=src python3 -m menderbug --check
  ```
- **启动常驻服务**：
  ```sh
  PYTHONPATH=src python3 -m menderbug
  ```
  服务在 `state/listener.lock` 上持有排他文件锁，防止同一状态目录重复启动两个守护进程。

预检和常驻服务使用同一套连接逻辑。存在 `~/.codex/app-server-control/app-server-control.sock` 并且当前 Python 环境提供 `websockets.sync.client.unix_connect` 时，Menderbug 先在 Unix 套接字上完成 WebSocket 握手，再按帧收发 JSON-RPC。直接把换行分隔的 JSON 交给 `codex app-server proxy` 会导致服务端拒绝 WebSocket 握手。

如果缺少套接字或可选包、WebSocket 建连失败，或 Codex 初始化失败（超时 15 秒），Menderbug 会启动独立的 `codex app-server --stdio`。独立连接也失败时启动报错退出。只在建连时切换，不重放已发出的任务。

常驻服务日志中的 `Codex transport=unix-websocket` 表示已接入共享服务，`Codex transport=stdio` 表示使用独立进程。看到 `CODEX_CONNECTED` 和各仓库的 `READY` 后即可确认监听已启动。独立进程的会话可能无法在桌面端实时显示。

## 在桌面端 `Codex.app` 中实时监听

Menderbug 通过本机 `codex app-server` 创建持久化的原生 Codex 线程，并自动设置直观标题：
- 开发会话：`[Dev] owner/repo #28`
- 审查会话：`[Review] owner/repo PR #30`

打开桌面端 `Codex.app`（或运行 `codex agents` / `codex resume`），即可在侧边栏实时查看每个 Agent 的流式推理、调用的本机 Skills、运行的测试命令以及代码差异。当关联的 PR/MR 合并或关闭后，Menderbug 会自动调用 `thread/archive` 将对应会话归档并清理临时工作区目录。

## Issue 远端分支清理

请将 `menderbug/issue-<数字编号>` 留给机器人使用。即使仓库未开启合并后自动删分支，守护进程也会在关联 PR/MR 合并或关闭时尝试删除对应分支。若 Issue 关闭时尚未关联 PR/MR，也会执行同样的清理。新建 GitLab MR 时，守护进程还会设置 `remove_source_branch: true`。默认分支受保护，独立指派的 PR/MR 只归档会话并清理本地工作区。

GitLab MR 处于 `locked` 状态时，守护进程会跳过本轮处理，保留会话、工作区和远端分支，等待下次轮询确认状态。

守护进程先归档会话、清理工作区并保存终态，再尝试删除远端分支。分支已不存在时静默结束。若网络故障、权限不足或分支保护导致删除失败，日志会记录脱敏的 `WARNING`。同一终态不会重复尝试，维护者可根据日志中的项目和分支名检查残留分支。

## 会话等待写锁

如果你在 `Codex.app` 中继续对话，桌面端可能持有该会话的写锁。结束桌面端对该会话的使用并释放写锁后，守护进程会在下一次轮询时自动恢复原会话。轮询间隔由 `poll_seconds` 控制，默认 20 秒，无需重新指派或发评论。

可在 `state/tasks/<provider>-<id>.json` 的 `issues["<Issue 编号>"]` 或 `reviews["<独立 PR/MR 编号>"]` 中查看等待情况。

| 字段 | 含义 |
| :--- | :--- |
| `busy_thread_id` | 当前被占用的开发或审查会话 ID |
| `busy_since` | 首次检测到该会话被占用的时间（UTC，ISO 8601），连续等待期间保持不变 |
| `busy_count` | 连续检测到同一会话被占用的轮询次数，从 1 开始 |
| `busy_notified` | 本次连续等待已成功发送飞书提醒时为 `true` |

等待期间，写锁冲突不会增加 `errors`、更新 `failed_signature` 或触发异常挂起评论。守护进程在进入下一回合前或任务归档清理时删除这些字段。换到其他会话时重新计时。

## 飞书提醒与排查

启用[飞书应用通知](configuration.md#飞书应用通知)后，宿主机以语义色交互卡片（`interactive`）发送提醒；发往群聊时自动 `@` 对应 PR/MR 作者或 Issue 提交人，且同一任务的后续提醒会自动挂在首次创建的原话题下回复（`reply_in_thread`，原话题若被删除则自动回退新建话题卡片）。只有以下需要人工介入的事件会提醒：

- `ask-human`：在消息链接指向的 Issue 或 PR/MR 主控串回复裁决意见。
- `review --approve`：核对短 SHA 和结论后手动合并。
- 独立 PR/MR `review --request-changes`：人类原生 PR/MR 指派给机器人审查并给出修改意见后，直接通知并 `@` 作者处理（Issue 托管 PR 在未达 `max_rounds` 前由 `Dev Agent` 自动返工，保持静默）。
- 写锁占用：轮询发现等待达到 `busy_notify_seconds` 时提醒一次。释放对应会话即可自动恢复。发送失败会在仍被占用的后续轮询重试。
- 任务挂起：达到 `max_rounds` 或 Issue 连续 3 次执行失败后，在主控串回复。独立 PR/MR 对同一提交与最新白名单评论组合失败 3 次后仅提醒一次，新提交或新白名单评论可重新触发审查。

接手、Issue 托管 PR 未达上限的自动返工与短暂重试均不通知。发送失败仅在 `logs/menderbug.log` 留下 `Feishu notification failed` 警告，不增加任务错误数或撤回已发布的评论。运行 `--check` 排查应用凭证；若鉴权通过但收不到消息，再核对目标 ID、类型、机器人权限和应用可见范围。

## 本地数据目录结构

默认位于项目根目录下的 `state/` 与 `logs/`（可通过 `.env` 中的 `MENDERBUG_DATA` 与 `MENDERBUG_LOGS` 调整）：
- `state/tasks/<provider>-<id>.json`：各 Issue 与独立 PR/MR 的会话 `thread_id`、已读评论游标、轮次计数与当前接力状态（`active` / `hold` / `approved`）；
- `state/repos/<provider>-<id>.git`：无磁盘令牌的本地裸仓库缓存；
- `state/worktrees/`：按角色物理隔离的本地工作区（`<key>-issue-<iid>-dev` 与 `<key>-pr-<num>-review`）；
- `logs/menderbug.log`：滚动运行日志。

## 紧急中止与恢复

- **立即中止正在运行的任务**：在 GitHub / GitLab 页面上取消该 Issue 或 PR/MR 的机器人指派（Unassign）。Menderbug 会在约 2 秒内向 `codex app-server` 发送 `turn/interrupt` 中断当前轮次，且拒绝任何后续写入。
- **从 `Hold`（等待人工裁决）恢复**：当 `Dev Agent` 行使拒修挂起权或触发 `max_rounds` 轮次上限暂停时，只需由 `trusted_users` 白名单成员在主控串直接发评论写明裁决意见（例如“第 2 条不用改，准备合并”或“按审查第 1 条修改”），服务会自动重置轮次并继续。
