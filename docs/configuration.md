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
poll_seconds = 20                 # 出站轮询间隔（秒），每轮也会重试被占用的会话
feishu_notify = true              # 飞书凭证齐全时默认开启，设为 false 可单独关闭
feishu_receive_ids = [            # 可选：为该仓库单独配置 1~N 个飞书接收目标（群/个人 ID、邮箱或带 openChatId/openId 的飞书链接）
  "oc_example_group",
  "ou_example_user",
]
feishu_mentions = { "parallelarc" = "ou_example_user" } # 可选：Git 用户名 -> 飞书 open_id/链接/群内姓名（GitLab 同名自动 @）
busy_notify_seconds = 120         # 写锁连续占用提醒阈值，整数 >= 0；0 表示首次检测即提醒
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

## 飞书应用通知

使用自建应用的机器人能力，确保接收人或群聊在应用可发消息的范围内。把每项值分别存入私有单行文件，通过标准输入导入（拒绝交互式输入，覆盖已有值时加 `--replace`）：

```sh
PYTHONPATH=src python3 -m menderbug secret feishu app-id < /private/path/app-id
PYTHONPATH=src python3 -m menderbug secret feishu app-secret < /private/path/app-secret
PYTHONPATH=src python3 -m menderbug secret feishu receive-id < /private/path/receive-id
# 可选：指定接收人类型或切换至 Lark 等主机
PYTHONPATH=src python3 -m menderbug secret feishu receive-id-type < /private/path/receive-id-type
PYTHONPATH=src python3 -m menderbug secret feishu host < /private/path/host
```

- `.env` 中 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 与接收目标（`.env` 的 `FEISHU_RECEIVE_ID` 或仓库级 `feishu_receive_ids`）均未配置时不通知，缺少部分字段则报错。完整配置默认对所有仓库生效，无需修改 `features`；兼容其中的 `"feishu"`，显式 `feishu_notify = false` 或 `feishu_receive_ids = []` 优先。
- **单仓库多目标**：可在 `projects.toml` 对应 `[[projects]]` 下配置 `feishu_receive_ids = [...]`（覆盖 `.env` 中的 `FEISHU_RECEIVE_ID`），或在 `.env` 中用英文逗号分隔多个目标（如 `FEISHU_RECEIVE_ID=oc_a,ou_b`）。每次通知会逐一向所有目标发送，单个群/联系人失败仅记日志，不影响其余可达目标。
- **支持飞书链接与自动类型识别**：每个目标可直接填写 `oc_...`（群）、`ou_...`（用户）、`on_...`、邮箱、`user_id`，或直接粘贴包含 `openChatId=` / `openId=` / `unionId=` / `userId=` / `email=` 参数的飞书/Lark 链接（如 `https://applink.feishu.cn/client/chat/open?openChatId=oc_xxx`），也支持显式前缀如 `user_id:staff_001`。未设置 `FEISHU_RECEIVE_ID_TYPE` 时依次按链接参数、显式前缀、`ou_`/`oc_`/`on_`、`@` 邮箱、`user_id` 推断。
- **群聊自动 `@` 责任人**：发往群聊（`chat_id`）时，宿主机自动定位独立 PR/MR 作者（或 Issue 提交人）：优先读取可选表 `feishu_mentions = { "git_login" = "ou_xxx 或飞书姓名" }`，未配置时通过 `im/v1/chats/{chat_id}/members` 缓存群成员列表并按姓名（如 GitLab `author.name`）精确唯一匹配生成 `<at user_id="ou_...">`；重名或未入群时优雅降级为纯文本 `@姓名 (login)`，且对摘要内容做防 `<at>` 注入转义。
- `FEISHU_HOST` 默认 `open.feishu.cn`，Lark 使用 `open.larksuite.com`。自定义值只填受信任的主机名，不带协议、端口或路径。宿主机通过 HTTPS 直连，并把主机加入 `NO_PROXY`。
- 以上五个键均可在私有 `.env` 中加 `_<project_id>` 后缀，逐项覆盖全局值。例如 `FEISHU_RECEIVE_ID_67890=oc_a,ou_b` 只改变项目 `67890` 的接收目标。接收人会看到仓库路径、任务链接和脱敏后的摘要，请注意群聊可见范围。

导入后运行 `PYTHONPATH=src python3 -m menderbug --check` 并重启服务。预检只换取 `tenant_access_token`，不会发测试消息，也不能确认接收人权限。

## 主控串与人工协作约定

- **唯一主控串**：Issue 尚未创建 PR/MR 时在 Issue 评论区讨论；创建 PR/MR 后集中在 **PR/MR 顶层普通评论区**。只有 `trusted_users` 白名单账号和两个 Agent 的发言会被提取。
- **人类发言路由**：白名单成员在主控串发新评论会自动重置轮次计数（`0/max_rounds`），默认唤醒 `Dev Agent`（若仅是“谢谢 / LGTM”等无需操作的确认语，`Dev` 读完上下文后静默结束，不会刷屏）；若希望直接唤醒 `Review Agent` 复审，可在评论开头写 `@review`。
