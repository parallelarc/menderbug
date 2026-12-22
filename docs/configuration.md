# 配置指南

Menderbug 使用根目录下的 `projects.toml` 定义监听仓库，使用权限为 `0600` 的 `.env` 保存访问令牌。

## `projects.toml` 字段说明

```toml
[[projects]]
provider = "github"               # "github" | "gitlab"
path = "parallelarc/menderbug"    # 规范仓库路径
project_id = 1497432565           # 平台数字项目 ID
bot_login = "parallelarc"         # 指派触发的目标用户名（兼容 github_bot_login）
trusted_users = ["parallelarc"]   # 允许进入主控串与唤醒 Agent 的白名单人类用户名
features = ["review", "issues"]   # 开启能力组合："review"、"issues"
auto_assign = true                # 自动将机器人创建的 PR/MR 指派给 bot_login
max_rounds = 3                    # 自动 Dev <-> Review 交手轮次硬上限（超限自动挂起等人类）
poll_seconds = 20                 # 出站轮询间隔（秒，GitHub 自动使用 ETag 304 缓存）
test_command = "./tests/run"      # 在 mb.py context 中展示给 Agent 的推荐测试命令
network_access = false            # 默认关闭 Codex 工作区沙箱直连外网；平台交互统一走 mb.py
webhook = false                   # GitHub 可选本地签名 Webhook（监听 127.0.0.1:8765/github）
```

### GitLab 专有字段

- `gitlab_host`：GitLab 主机名（如 `"gitlab.example.com"`；也可在 `.env` 中全局配置 `GITLAB_HOST`）。
- `gitlab_service_account_id`：多个 GitLab 仓库共用同一个服务账号时，填写该账号的数字用户 ID，并在 `.env` 中导入一次 `GITLAB_SERVICE_TOKEN_<user_id>` 即可。

## `.env` 凭证键名

始终通过标准输入导入密钥，不在 Shell 中加载 `.env`：

```sh
PYTHONPATH=src python3 -m menderbug secret init
PYTHONPATH=src python3 -m menderbug secret token github 67890 < /private/path/token
PYTHONPATH=src python3 -m menderbug secret token gitlab 12345 < /private/path/token
PYTHONPATH=src python3 -m menderbug secret token gitlab-service 24680 < /private/path/token
PYTHONPATH=src python3 -m menderbug secret token github-webhook 67890 < /private/path/secret
```

## 主控串与人工协作约定

- **唯一主控串**：Issue 尚未创建 PR/MR 时在 Issue 评论区讨论；创建 PR/MR 后集中在 **PR/MR 顶层普通评论区**。只有 `trusted_users` 白名单账号和两个 Agent 的发言会被提取。
- **人类发言路由**：白名单成员在主控串发新评论会自动重置轮次计数（`0/max_rounds`），默认唤醒 `Dev Agent`（若仅是“谢谢 / LGTM”等无需操作的确认语，`Dev` 读完上下文后静默结束，不会刷屏）；若希望直接唤醒 `Review Agent` 复审，可在评论开头写 `@review`。
