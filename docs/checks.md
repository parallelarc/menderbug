# 在临时容器中运行测试

[返回首页](../README.md) · [开启增强模式](#开启增强模式) · [准备可信依赖](#准备可信依赖)

下文的命令均在仓库根目录执行。默认静态审查可以跳过本页。

仅在信任目标仓库及参与者时开启。增强模式会执行请求中的代码。监听器不能直接访问 Docker 引擎，独立调度进程持有引擎权限，只接受预先配置的测试命令和提交包。**挂载引擎套接字会增加宿主机风险**，只读挂载也不能限制 Docker API 操作。测试容器禁用网络，使用非特权用户和只读根文件系统，不挂载宿主机目录或凭证，结束后自动回收。

## 开启增强模式

```sh
umask 077
mkdir -p trusted-deps
test -e checks.toml || cp -n examples/checks.toml checks.toml
chmod 600 checks.toml
docker build --target base -t local/mr-test-base:1 docker
```

参照[示例](../examples/checks.toml)，在本机 `checks.toml` 中配置项目键、命令和依赖策略。GitLab 使用 `[12345]`，GitHub 使用 `[github-67890]`。每条命令在新容器内执行。不配置测试的仓库继续静态审查。令 `use_uv_lock = false` 使用基础镜像。需要锁定依赖时设为 `true`，并按下一节准备。

```sh
docker compose -f compose.yaml -f compose.checks.yaml run --rm review-bot --check
docker compose -f compose.yaml -f compose.checks.yaml up -d --wait
```

输出中的 `checks=True` 表示已配置测试，不代表依赖已齐全或测试已通过。建议在 macOS 的 `.env` 中设置 `COMPOSE_FILE=compose.yaml:compose.checks.yaml`，以后直接使用 `docker compose`。同时启用 Webhook 时在其后追加 `:compose.webhook.yaml`。显式使用 `-f` 时必须列出所有所需文件。切回默认模式只需取消测试叠加文件再重建服务，已有测试镜像和依赖会保留。

## 准备可信依赖

以下流程适用于 Linux ARM64 和 CPython 3.12。先构建一次离线工具镜像，下载在一次性容器中完成，构建时核对 wheel 摘要。

```sh
tools="$(mktemp -d)"
docker run --rm --user "$(id -u):$(id -g)" -v "$tools:/tools" local/mr-test-base:1 \
  python -m pip download --no-cache-dir --only-binary :all: --no-deps \
  --dest /tools setuptools==80.9.0 wheel==0.45.1
docker build --network none -f docker/BuildTools.Dockerfile -t local/mr-test-build:1 "$tools"
```

选择监听器已缓存的可信提交，先核对它的 `uv.lock`。把 `PROJECT_ID` 设为检查配置的项目键，把 `COMMIT_SHA` 设为完整的 40 位提交哈希。一次性 `prepare` 容器只读挂载 Git 缓存并写入 `trusted-deps/`，不挂载引擎套接字、仓库令牌或 Codex 登录文件。

请用同一普通用户管理 `projects.toml`、Git 缓存和 `trusted-deps/`。准备进程启动后先切换到缓存所有者身份，再读取仓库及依赖。常驻容器以只读方式挂载可信依赖，目录可保持 `0700`，文件可保持 `0600`。

监听进程和调度进程使用不同的权限组。仓库令牌和 Codex 登录文件位于监听进程的私有目录，只有监听进程获得目录访问组。即使原生卷上两个进程需要相同的文件所有者 UID，调度进程也无法直接打开凭证文件。只有调度进程获得 Docker 套接字所属组。引擎权限本身仍具有前述风险。

```sh
docker compose -f compose.yaml -f compose.checks.yaml run --rm prepare "$PROJECT_ID" "$COMMIT_SHA"
```

含私有或 Git 依赖时，在 `prepare` 前加 `-v "$PRIVATE_SITE:/private:ro"`，将可信的已安装纯 Python 包目录挂载到 `/private`。目录需包含匹配版本的包和安装元数据，Git 依赖还需对应修订记录。工具按锁摘要校验公共 wheel，并将私有包文件复制到预备目录。不要分享这些缓存和镜像。

依赖材料保存在 `trusted-deps/<项目键>/<完整锁摘要>/`，常驻服务只读访问。测试时优先使用已有镜像。镜像缺失时会检查预备目录中的锁摘要和 `manifest.json`，使用服务自带的 [Deps.Dockerfile](../docker/Deps.Dockerfile) 离线构建并校验标签。已有目录不会被覆盖。清单缺失或损坏时，等检查结束后把原目录移出挂载范围，再从可信提交重新准备。

缺少依赖或构建失败会告警并继续静态审查。实际测试失败时会尽可能对照比较基线。已生成的报告按提交缓存，补齐依赖后从后续新提交开始生效。
