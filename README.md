<p align="center">
  <img src="docs/assets/menderbug-banner.gif" width="680" alt="Menderbug">
</p>

<h1 align="center">Menderbug</h1>

<p align="center">
  <a href="https://github.com/parallelarc/menderbug/actions/workflows/tests.yml"><img src="https://github.com/parallelarc/menderbug/actions/workflows/tests.yml/badge.svg?branch=main" alt="Tests on main"></a>
  <a href="INSTALL.md"><img src="https://img.shields.io/badge/Compose-1769aa?logo=docker&amp;logoColor=white" alt="Docker Compose"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-586575" alt="MIT License"></a>
</p>

<p align="center">
  <strong>Review pull requests and fix issues with Codex</strong><br>
  Watch multiple GitHub and GitLab repositories from one Docker container on a Mac mini, without changing CI.
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
  &nbsp; | &nbsp;
  <a href="#reviewing-prs-and-mrs">PR review</a> · <a href="#fixing-issues">Issue fixes</a> · <a href="#quick-start">Quick start</a> · <a href="docs/configuration.md">Configuration</a>
</p>

> *“Fixing signs, mending posts, let them break, I say! I'm a better mender for all that repairing. I sometimes doubt there's a single bug in Hallownest happier than me.”*
> — [Menderbug's Diary](https://hollowknight.wiki/w/Menderbug), *Hollow Knight*

No CI changes required. Menderbug only runs when an open PR/MR or Issue is explicitly assigned to its bot account—reacting with `👀` when queued and `🚀` once comments are posted or a fix PR is opened. Unassigning cancels queued work immediately.

Enable [`auto_assign = true`](docs/configuration.md#自动指派) per repository to have Menderbug assign its own PRs and MRs to the configured account. On GitHub, this also covers new same-repository PRs opened by that account through the web or CLI. Removing the assignment stops automatic pickup for that request.

## Reviewing PRs and MRs

<img align="right" src="docs/assets/states/04-review.gif" width="88" alt="">

The first review checks the full diff from the merge base, and follow-up pushes check incremental changes. In this [example PR](docs/review-example.md), Codex verifies the fix after a new commit:

> **P2 · Division by zero** · [`stats.py:3`](docs/review-example.md#首次提交)
>
> `average([])` raises `ZeroDivisionError` instead of returning `None`.
>
> ```diff
> +    if not values:
> +        return None
>      return sum(values) / len(values)
> ```
>
> **Fixed in [`33333333`](docs/review-example.md#修复提交)** · The new check returns `None` before division.

Each review refreshes reviewer feedback, developer replies and discussions from explicitly linked issues in the same repository. Codex checks these claims against the current code and tests, cites discussions that affect its findings and avoids repeating existing feedback. Comments alone do not trigger a review.

Reviews run in a shell-disabled read-only sandbox (`review_mode = "static"`) and write a **local Markdown report** by default. For **fully trusted repositories (such as projects you built from scratch)**, you can optionally set [`review_mode = "agent"`](docs/configuration.md#自动审查与发布) so Codex explores callers, history, and targeted tests inside a disposable container without repository tokens (note that temporary Codex API credentials and outbound network access are present during the run). With [publishing enabled](docs/configuration.md#自动审查与发布), Menderbug maintains one summary per PR or MR, records verified fixes in the original inline threads, and resolves discussions when permitted.

When the current revision passes [container tests](docs/checks.md) and the report contains a single complete unittest result, the review summary shows how many tests passed and how many were skipped, if any.

<br clear="right">

## Fixing Issues

<img align="right" src="docs/assets/states/05-mending.gif" width="88" alt="">

Across all repositories, Menderbug can develop up to four Issues and review up to four PRs or MRs at the same time. The two limits are independent. Each Issue has its own Codex session, container and branch. Updates to the same Issue or PR/MR wait for the current attempt to finish.

When an open Issue is assigned to the bot, Menderbug first posts numbered clarifying questions if the requirements are ambiguous (up to 3 rounds, accepting replies from repository collaborators only; issues opened by non-collaborators have their initial text pinned on pickup).

Once clear, a separate broker spawns a disposable read-only container with no `.env` or repository tokens to run `codex exec`. Repositories with [container tests](docs/checks.md) configured must pass verification in a network-disabled test container (up to 2 repair retries) before Menderbug pushes `menderbug/issue-<N>` and opens a PR or MR linked with `Closes #<N>`. Because the coding container needs outbound network access to reach the model API, enable [issue handling](docs/configuration.md#自动处理-issue) only for fully trusted repositories.

Issue development and PR/MR review resume separate Codex sessions across restarts. Each turn uses a fresh workspace. Waiting releases the worker and disposable container. See [session retention and recovery](docs/operations.md#会话恢复与清理).

Keep the Issue assigned. Menderbug assigns its new same-repository PR/MR to the bot and runs an independent read-only review against the original requirements, full diff and isolated tests. The developer replies in the original discussions and pushes fixes to the same branch. New commits and substantive review feedback put the merge notice on hold. If a sync fails after detecting a new concern, Menderbug withdraws the previous pass and retries from the last complete scan. If only acknowledgements remain and the revision is unchanged, it restores the previous decision without calling either model. Even on an unchanged commit, a change request, inline comment, thread reply or reported problem can wake the original Issue session. A short acknowledgement or emoji leaves the session idle, even in a Markdown list. A reported problem in the same comment still wakes the developer. Inline suggestions such as `>` → `>=` and `-1 ➜ +1` trigger follow-up. GitHub sync checks inline comments when a review is submitted, even if its draft was private. It also checks one older page of reviews per scan for edits. The developer receives each new comment and its visible parent in full after redaction. The 64 KiB budget includes feedback queued across scans for the same developer turn. An overflow pauses work and leaves the new batch unread. On resume, Menderbug recalculates the size of queued comments and their visible parent discussions, keeping the original finding IDs. Editing a queued concern into a simple acknowledgement withdraws it from the queue. If the branch advances, pending replies to comments, reviews and threads retain their original commit. The independent reviewer checks the outcome before both the Issue and PR/MR receive a new merge notice. Only an explicit pass with successful configured tests and no outstanding findings leads to **ready for human merge**. Menderbug never merges. If tests are missing or the loop stalls, it asks for help on the Issue. After addressing the blocker, a project member can start a new Issue comment with `继续修复` on its own line to resume. The defaults allow four repair rounds and two retries per failed step. With zero repair rounds, resuming after a manual fix sends open findings directly to independent review.

<br clear="right">

On GitHub, a first connection or GET timeout triggers a retry after one second. If a write may have reached GitHub, Menderbug checks the remote state before resending.

Each repository combines capabilities per entry in `projects.toml` (add `"feishu"` for per-project [Feishu / Lark cards](docs/configuration.md#飞书通知)):

```toml
[[projects]]
provider = "github"
path = "owner/repo"
project_id = 67890
github_bot_login = "menderbug-bot"
features = ["review"] # Add "issues", "feishu" as needed
```

## Quick start

Your Mac needs **Docker Compose** and a **Codex login**. Send your coding agent this prompt and your repo URLs.

```text
Install Menderbug on this Mac.
https://github.com/parallelarc/menderbug

Follow INSTALL.md. Only add repos I list.
Keep existing data and settings.
For new repos, enable features = ["review"],
skip drafts and do not configure test commands.
Save reports locally without posting comments.
Never ask for secrets in chat.
Verify each repo and show the bot account and report paths.
```

**What leaves your Mac?** Codex receives the diff, selected code and docs, a summary of past findings, selected discussion excerpts and any configured test results. Only connect repositories that allow this. [Data and permissions](SECURITY.md#english)

**Where’s my first report?** The first sync records a baseline. Assign an open non-draft PR or MR from the same repository to the bot account (you can use [`docs/assets/menderbug-avatar.png`](docs/assets/menderbug-avatar.png) as your bot or Feishu app avatar): Menderbug reacts with `👀` when queued, then writes the report under `reports/` in the install directory. Reports, comments and the [installation guide](INSTALL.md) are currently in Chinese.

## Common questions

<details>
<summary><strong>What triggers Menderbug?</strong></summary>

<img align="right" src="docs/assets/states/09-fleeing.gif" width="72" alt="">

- Both PR/MR reviews and Issue jobs run only when assigned to the bot account. Menderbug reacts with `👀` on queue entry and `🚀` once comments are published or a fix PR/MR is opened. Unassigning or converting back to draft cancels queued work and defers pending notes.
- For **GitHub.com**, authenticated repositories poll every 20 seconds using conditional `ETag` requests (300 seconds for anonymous reads), or wake immediately via an optional [webhook](docs/configuration.md#可选的-github-webhook).
- For **GitLab**, the service subscribes to events over an outbound WebSocket and syncs every 20 seconds. Pending review comments wait while GitLab locks an MR for merging.
- Same-repository branches are eligible by default. Forks need [approval for the exact commit](docs/configuration.md#来源与排队).

<br clear="right">

</details>

<details>
<summary><strong>How does Codex review a new push?</strong></summary>

The first review covers the full diff from the merge base. Later reviews cover changes since the last reviewed commit. A new merge base triggers a full review. Only the latest pending commit stays in the queue for each request.

Codex uses the [OpenAI review-agent skill](https://github.com/openai/codex/blob/6b5312b8cd19a173a6f71934ff5086ce015c3f94/codex-rs/skills/src/assets/samples/review-agent/SKILL.md) with `high` reasoning effort. It considers `AGENTS.md`, related source files, project documentation and a summary of past findings. A passing test alone does not confirm a fix. When publishing is enabled, the comment records the fixing commit and explains why the change works.

</details>

<details>
<summary><strong>Do I need a token to get started?</strong></summary>

Public GitHub repositories allow anonymous reads for local reports. Private GitHub repositories, reactions, comment publishing, issue handling and GitLab projects require [access tokens](docs/configuration.md).

GitLab repositories can share a [service account](docs/configuration.md#gitlab) by setting the same `gitlab_service_account_id` in each project. Import its token once. Each repository keeps its own assignment, review and publishing rules. Omit the setting to keep using a project bot.

</details>

<details>
<summary><strong>Can I run tests without posting comments?</strong></summary>

Yes. [Container tests](docs/checks.md) (configured per repository in `checks.toml`) and comment publishing are independent options. Repositories without an entry in `checks.toml` skip executing code during review. Tests run code from the target repository in network-disabled disposable containers managed by a separate broker process. Enable tests and `"issues"` only for trusted repositories.

</details>

<details>
<summary><strong>How do I add repos, rotate tokens or update?</strong></summary>

<img align="right" src="docs/assets/states/08-resting.gif" width="72" alt="">

Once installed, the container runs on its own without your coding agent. Keep the Mac awake, online and running Docker. The default setup opens no inbound ports, and Git caches and reports stay on your Mac.

Manage the service from the install directory with `docker compose` (for example `docker compose ps` or `docker compose logs -f menderbug`), or give your local agent a new repository URL to update the configuration.

[Configuration examples](examples/) · [Updates and troubleshooting](docs/operations.md)

<br clear="right">

</details>

<p align="center">
  <img src="docs/assets/divider.svg" width="400" alt="">
</p>

<p align="center">
  <a href="CONTRIBUTING.md#english">Contributing</a> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/architecture.md#项目回归测试">Regression tests</a> · <a href="SECURITY.md#english">Report a vulnerability</a> · <a href="LICENSE">MIT License</a>
</p>
