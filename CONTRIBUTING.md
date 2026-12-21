# 参与开发

[English](#english) · [中文首页](README.zh-CN.md) · [源码导览](docs/architecture.md)

Menderbug 面向在 Mac mini 上自托管的个人开发者。请让默认安装保持简单，使用一个常驻容器，按需开启发布、Issue 处理、容器测试和飞书通知。

## 反馈问题

普通问题请注明提交号、平台（GitHub 或 GitLab）、运行配置、最小复现步骤、预期和实际结果。用虚构项目与数据替换真实内容。涉及漏洞或敏感信息时，请走[私密报告流程](SECURITY.md)。

## 提交改动

1. 从最新的 `main` 新建分支，一次解决一个问题。目录和权限约定见 [AGENTS.md](AGENTS.md)。
2. 行为变更请补充相关的回归用例。使用临时目录和模拟的平台响应，避免读写现有服务的数据。用户可见的变化请同步更新[英文首页](README.md)、[中文首页](README.zh-CN.md)及相关指南或示例。
3. 确认代码来源可信后，在仓库根目录运行下方命令。在 PR 中说明变化、验证结果和未覆盖的情况。提交前检查差异，移除本机配置、密钥、报告、日志和私有依赖。

```sh
./tests/run
```

这与 [GitHub Actions](.github/workflows/tests.yml) 使用同一入口。只需要运行中的 Docker，首次构建会联网获取依赖。测试阶段在断网容器内运行，无需安装服务、登录 Codex 或提供仓库令牌。详见[项目回归测试](docs/architecture.md#项目回归测试)。

## English

[Home](README.md) · [Source guide](docs/architecture.md)

Menderbug is for people who run their own reviewer and issue worker on a Mac mini. Keep the default installation to one long-running container, with publishing, issue handling, test execution and Feishu notifications as opt-in features.

### Report a bug

Include the commit, platform (GitHub or GitLab), configuration, minimal steps, expected behavior and actual result. Use fictional repositories and data. Follow the [private reporting process](SECURITY.md#english) for vulnerabilities or sensitive information.

### Submit a change

1. Branch from the latest `main` and focus on one problem. See [AGENTS.md](AGENTS.md) for the project layout and permission boundaries.
2. Cover behavior changes with focused regression tests, temporary directories and simulated platform responses. Keep running installations and their data separate. Update the [English](README.md) and [Chinese](README.zh-CN.md) homepages and relevant guides or examples for user-facing changes.
3. Run the command below from the root of a trusted checkout. Describe the change, what you verified and any gaps in the PR. Check your diff for local configuration, credentials, reports, logs and private dependencies.

```sh
./tests/run
```

This is the same command [GitHub Actions](.github/workflows/tests.yml) runs. You only need a running Docker engine. The first build downloads dependencies. The [test suite](docs/architecture.md#项目回归测试) runs in a container with networking disabled and needs no live service, Codex login or repository credentials.
