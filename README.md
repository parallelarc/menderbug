# Review Bot

**English** · [简体中文](README.zh-CN.md)　|　[Example review](docs/review-example.md) · [Installation guide](INSTALL.md) · [Security](SECURITY.md#english)

Review Bot is a personal, self-hosted code reviewer designed for a Mac mini. Give your coding agent a list of repository URLs. It sets up and verifies a single Docker container that watches GitHub.com and GitLab repositories. When a pull request or merge request is ready or a new commit arrives, Review Bot asks Codex to review the changes.

**By default, reviews go to local reports only.** You can leave each repository’s CI unchanged. The default setup opens no inbound ports, runs no code from the repositories you watch and posts no comments.

## Ask your agent to install it

Send this prompt and your repository URLs to a coding agent that can work on your Mac. You’ll need Docker Compose and a working Codex login. Public GitHub repositories allow anonymous reads. Private GitHub repositories and GitLab projects need [access tokens](docs/configuration.md).

```text
Install https://github.com/parallelarc/review-bot on this Mac.
Follow INSTALL.md in the repository root to configure, start and verify the service.
Add only the repositories I provide. Ask for URLs if missing.
Preserve existing settings and data. For new repositories, skip drafts,
use static review and save reports locally without posting comments.
Tell me when I need to sign in or approve access. Never ask for secrets in chat.
When done, tell me which repositories are ready and where to find the reports.
```

**Where does my code go?** The listener, Git cache and reports live on your Mac. Each review sends Codex the diff, selected source files and documentation, a summary of prior findings and any configured test results. Only connect repositories whose policies allow this.

You can close the agent after setup. Keep the Mac awake, online and running Docker. The first sync records existing requests as a baseline. Open a non-draft request from a branch in the same repository or push a change to an eligible request. Once the review finishes, look under `reports/` in the installation directory for the Markdown report.

**Reports and comments are currently in Chinese.** The installation and operations guides are also in Chinese. Your agent can follow them and explain the results in your language.

## How reviews work

| Event | What Review Bot does |
| --- | --- |
| A PR or MR opens | Reviews same-repository branches by default. Drafts wait until ready. Forks need [approval for the exact commit](docs/configuration.md#来源与排队). |
| First review | Reviews the full diff from the merge base alongside `AGENTS.md`, related source files and relevant project documentation. |
| Another push | Reviews changes since the last reviewed commit, using previous findings for context. A new merge base triggers a full review. Only the latest pending commit stays in the queue. |
| A fix is verified | With publishing enabled, edits the original inline comment with the fixing commit and evidence, then resolves the thread when permissions allow. |

GitLab uses outbound WebSocket subscriptions and periodic reconciliation. GitHub syncs every five minutes by default, with an optional [webhook](docs/configuration.md#可选的-github-webhook). Reviews use the [OpenAI Codex review-agent skill](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md) with `high` reasoning effort.

## What a review looks like

With [publishing enabled](docs/configuration.md#自动审查与发布), Review Bot updates one summary per request and opens inline discussions for findings it can locate in the diff. This fictional excerpt is translated into English.

> **[P2] An empty list causes division by zero**
>
> For an empty list, the denominator is zero. The caller never receives the promised `None`.
>
> **Suggestion**　Handle the empty list before calculating the average.

[See the local report, summary and original discussion after a fix](docs/review-example.md)

## Maintaining your installation

Ask your agent to “add this repository and keep my other settings” or “wait for the current review to finish, update to the latest commit on `main` and verify all repositories.” Publishing and test execution are independent options. To enable comments, specify the repository and the account to post from.

- [Repositories and permissions](docs/configuration.md) · [Updates and troubleshooting](docs/operations.md)
- [Optional container tests](docs/checks.md) execute code from the reviewed repository. The test broker needs Docker engine access. Use this mode only for trusted repositories.

## Contributing

[Contribution guide](CONTRIBUTING.md#english) · [Architecture](docs/architecture.md) · [Configuration examples](examples/) · [Regression tests](docs/architecture.md#项目回归测试) · [Report a vulnerability](SECURITY.md#english)

Review Bot is available under the [MIT License](LICENSE).
