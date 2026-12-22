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

## 在桌面端 `Codex.app` 中实时监听

Menderbug 通过本机 `codex app-server` 创建持久化的原生 Codex 线程，并自动设置直观标题：
- 开发会话：`[Dev] owner/repo #28`
- 审查会话：`[Review] owner/repo PR #30`

打开桌面端 `Codex.app`（或运行 `codex agents` / `codex resume`），即可在侧边栏实时查看每个 Agent 的流式推理、调用的本机 Skills、运行的测试命令以及代码差异。当关联的 PR/MR 合并或关闭后，Menderbug 会自动调用 `thread/archive` 将对应会话归档并清理临时工作区目录。

## 本地数据目录结构

默认位于项目根目录下的 `state/` 与 `logs/`（可通过 `.env` 中的 `MENDERBUG_DATA` 与 `MENDERBUG_LOGS` 调整）：
- `state/tasks/<provider>-<id>.json`：各 Issue 与独立 PR/MR 的会话 `thread_id`、已读评论游标、轮次计数与当前接力状态（`active` / `hold` / `approved`）；
- `state/repos/<provider>-<id>.git`：无磁盘令牌的本地裸仓库缓存；
- `state/worktrees/`：按角色物理隔离的本地工作区（`<key>-issue-<iid>-dev` 与 `<key>-pr-<num>-review`）；
- `logs/menderbug.log`：滚动运行日志。

## 紧急中止与恢复

- **立即中止正在运行的任务**：在 GitHub / GitLab 页面上取消该 Issue 或 PR/MR 的机器人指派（Unassign）。Menderbug 会在约 2 秒内向 `codex app-server` 发送 `turn/interrupt` 中断当前轮次，且拒绝任何后续写入。
- **从 `Hold`（等待人工裁决）恢复**：当 `Dev Agent` 行使拒修挂起权或触发 `max_rounds` 轮次上限暂停时，只需由 `trusted_users` 白名单成员在主控串直接发评论写明裁决意见（例如“第 2 条不用改，准备合并”或“按审查第 1 条修改”），服务会自动重置轮次并继续。
