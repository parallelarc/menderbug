# 在临时容器中运行测试

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [配置测试](#配置测试) · [准备可信依赖](#准备可信依赖)

下文的命令均在仓库根目录执行。不需要执行目标仓库测试时可以保留空的 `checks.toml` 并跳过本页。

仅在信任目标仓库及参与者时为仓库配置测试命令。监听进程不能访问 Docker 引擎，独立调度进程持有引擎权限，只接受预先配置的测试命令与提交包（以及受控的 Issue 一次性容器任务）。**挂载引擎套接字会增加宿主机风险**，只读挂载也不能限制 Docker API 操作。测试容器禁用网络，使用非特权用户和只读根文件系统，不挂载宿主机目录或凭证，结束后自动回收。

## 配置测试

```sh
docker compose run --rm secret init
docker build --target base -t local/menderbug-test-base:1 docker
```

参照[示例](../examples/checks.toml)，在本机 `checks.toml` 顶部设置 `enabled = true`（如需停用全部测试可改为 `enabled = false`），并配置项目键、命令和依赖策略。GitLab 使用 `[12345]`，GitHub 使用 `[github-67890]`。每条命令在新容器内执行。未在 `checks.toml` 配置测试的仓库审查时不执行目标代码。令 `use_uv_lock = false` 使用基础镜像；需要锁定依赖时设为 `true`，并按下一节准备。

```sh
docker compose run --rm --build preflight && \
  docker compose up -d --no-deps --no-build --force-recreate --remove-orphans --wait menderbug
```

预检输出中的 `checks=True` 表示已为该仓库加载测试配置，不代表依赖镜像已齐全或测试已通过。取消某个仓库的测试只需从 `checks.toml` 移除其项目表再重新执行上面的预检与重建命令，已有测试镜像和依赖会保留。

当前提交验证通过时，审查摘要会从 pytest 或 unittest 的结果中提取测试数量。例如，unittest 输出 `Ran 5 tests in 0.012s`、空行和 `OK` 时，摘要显示「Docker 测试通过 · 5 项通过」。若最后一行为 `OK (skipped=2)`，则显示「Docker 测试通过 · 3 项通过 · 2 项跳过」。全部跳过时通过数为 0。

`Ran setup hook` 等普通日志不影响计数。当前提交的验证段落中出现多组 unittest 结果、输出不完整或跳过数超过总数时，摘要仍显示「Docker 检查通过」。比较基线的结果不计入摘要。

升级后重试发布时，只有旧版待发评论与本地报告重建的旧预览逐字节一致，系统才会将「Docker 检查通过」更新为带 unittest 计数的摘要。

## 准备可信依赖

以下流程适用于 Linux ARM64 和 CPython 3.12。先构建一次离线工具镜像，下载在一次性容器中完成，构建时核对 wheel 摘要：

```sh
tools="$(mktemp -d)"
docker run --rm --user "$(id -u):$(id -g)" -v "$tools:/tools" local/menderbug-test-base:1 \
  python -m pip download --no-cache-dir --only-binary :all: --no-deps \
  --dest /tools setuptools==80.9.0 wheel==0.45.1
docker build --network none -f docker/BuildTools.Dockerfile -t local/menderbug-test-build:1 "$tools"
rm -rf "$tools"
```

选择监听器已缓存的可信提交，先核对它的 `uv.lock`。把 `PROJECT_ID` 设为检查配置的项目键，把 `COMMIT_SHA` 设为完整的 40 位提交哈希。一次性 `prepare` 容器只读挂载 Git 缓存并写入 `trusted-deps/`，不挂载引擎套接字、仓库令牌或 Codex 登录文件。

请用同一普通用户管理 `projects.toml`、Git 缓存和 `trusted-deps/`。准备进程启动后先切换到缓存所有者身份，再读取仓库及依赖。常驻容器以只读方式挂载可信依赖，目录保持 `0700`，文件保持 `0600`。

```sh
docker compose run --rm prepare "$PROJECT_ID" "$COMMIT_SHA"
# 含私有或 Git 纯 Python 依赖时，将可信已安装 site-packages 目录只读挂载到 /private：
docker compose run --rm -v "/abs/path/to/site-packages:/private:ro" prepare "$PROJECT_ID" "$COMMIT_SHA"
```

含私有或 Git 依赖时，挂载到 `/private` 的目录需包含匹配版本的纯 Python 包和安装元数据，Git 依赖还需对应修订记录。工具按锁摘要校验公共 wheel，并将私有包文件复制到预备目录。不要分享这些缓存和镜像。

依赖材料保存在 `trusted-deps/<项目键>/<完整锁摘要>/`，常驻服务只读访问。测试和 Issue 容器优先使用已有镜像 `local/menderbug-test-<项目键>:<锁摘要前16位>`；镜像缺失时会检查预备目录中的锁摘要和 `manifest.json`，使用 [Deps.Dockerfile](../docker/Deps.Dockerfile) 在 `--network=none` 下离线构建并校验标签。

PR/MR 审查期间若缺少依赖或构建失败会记录告警并跳过测试继续审查；Issue 自动处理若配置了测试但缺少依赖镜像，则会停下并在 Issue 提示先准备依赖。
