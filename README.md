<p align="center">
  <img src="docs/assets/menderbug-banner.gif" width="680" alt="Menderbug">
</p>

<h1 align="center">Menderbug</h1>

<p align="center">
  <a href="https://github.com/parallelarc/menderbug/actions/workflows/tests.yml"><img src="https://github.com/parallelarc/menderbug/actions/workflows/tests.yml/badge.svg?branch=main" alt="Tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-586575" alt="MIT License"></a>
</p>

<p align="center">
  <strong>Thin-harness, host-native dual-Codex PR reviewer and Issue solver</strong><br>
  Drives persistent <code>codex app-server</code> threads visible live in <code>Codex.app</code> across GitHub and GitLab.
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
  &nbsp; | &nbsp;
  <a href="#design">Design</a> · <a href="#workflow--anti-nitpick-guardrails">Workflow</a> · <a href="#quick-start">Quick Start</a> · <a href="docs/configuration.md">Configuration</a>
</p>

> *"Fixing signs, mending posts... Let them break, I say! The more I mend, the finer my craft. Sometimes I wonder if there's a happier bug in all Hallownest?"*
> — [Menderbug's Diary](https://hollowknight.wiki/w/Menderbug), *Hollow Knight*

---

## Design

Menderbug replaces brittle container-in-container JSON harnesses with a **thin deterministic coordinator + full native Codex threads** (no required third-party Python packages):

1. **Live `Codex.app` Visibility**: Every `Dev Agent` and `Review Agent` is a persistent native thread on your local `codex app-server`—preserving all your local Skills, `AGENTS.md` conventions, and subagent capabilities. Watch searches, tests, and diffs in `Codex.app`. Menderbug releases the writer lock after each turn so you can continue in the desktop app. While the app holds the lock, Menderbug retries the same thread on each poll and preserves its history. Threads auto-archive on merge or closure.
2. **Whitelisted Control Thread (Physical Prompt-Injection Defense)**: Stranger comments never enter model context. Agents run in `workspace-write` sandboxes without platform tokens in `.git/config` or env, reading purified context from `trusted_users` and submitting actions exclusively through the zero-install stdlib script `mb.py`.
3. **Isolated Workspaces & Single-Flight Coalescing**: `Dev` and `Review` operate in separate local Git clones backed by a token-free bare cache, serialized per task via `Single-Flight + Dirty` event coalescing.

## Workflow & Anti-Nitpick Guardrails

Work triggers only when an open Issue or non-draft same-repo PR/MR is **Assigned** to the configured bot account (`👀` on pickup, `🚀` on delivery; unassigning interrupts immediately):

- **Zero-Install `mb.py` Interface**:
  - `python3 .../mb.py context` — fetch whitelisted Issue spec and control-thread messages;
  - `python3 .../mb.py deliver` *(Dev only)* — push committed feature branch, create/update PR or MR, and hand off to `Review`;
  - `python3 .../mb.py review --approve | --request-changes` *(Review only)* — publish verification results from an isolated detached checkout;
  - `python3 .../mb.py ask-human [--push]` — ask clarifying questions or exercise Dev veto/hold.
- **Built-in Convergence**:
  1. **Developer Veto / Hold Right**: `Dev` can refuse speculative nitpicks or out-of-scope requests (optionally pushing real bugfixes first with `--push`) and pause via `ask-human` for human judgment instead of piling on brittle patches;
  2. **Hard Round Circuit Breaker**: Automatic `Dev <-> Review` ping-pong stops after `max_rounds` (default `3`) and waits for the maintainer. Merging is always performed by a human.

Menderbug reserves `menderbug/issue-<number>` for Issue work. It tries to delete that remote branch when the linked PR/MR merges or closes, or when the Issue closes before a PR/MR exists. New GitLab MRs also request source branch removal on merge. Cleanup skips the default branch and leaves standalone review branches alone.

## Quick Start

Requires **Python 3.11+**, **Git**, and an authenticated local **Codex CLI**. Hand [INSTALL.md](INSTALL.md) to your local coding agent, or run directly:

```sh
umask 077
PYTHONPATH=src python3 -m menderbug secret init
# Configure [[projects]] in projects.toml (see examples/github.toml or examples/projects.toml)
PYTHONPATH=src python3 -m menderbug secret token github 67890 < /private/path/github-token
PYTHONPATH=src python3 -m menderbug --check
PYTHONPATH=src python3 -m menderbug
```

With the optional `websockets` package, Menderbug connects to the shared Codex daemon over a Unix WebSocket. If the package or daemon is unavailable, Menderbug starts `codex app-server --stdio`. See [operations](docs/operations.md#启动与预检).

Run offline regression tests anytime with `./tests/run`.

## Optional Feishu / Lark alerts

Use a self-built app with permission to message the intended recipient. Import its settings once for all repositories:

```sh
PYTHONPATH=src python3 -m menderbug secret feishu app-id < /private/path/app-id
PYTHONPATH=src python3 -m menderbug secret feishu app-secret < /private/path/app-secret
PYTHONPATH=src python3 -m menderbug secret feishu receive-id < /private/path/receive-id
PYTHONPATH=src python3 -m menderbug --check
```

`--check` verifies app authentication without sending a message. The host only notifies you when an agent asks for a decision, a review awaits manual merge, a standalone human PR/MR review requests changes, a Codex.app write lock persists for `busy_notify_seconds` (default `120`), or the round limit or three consecutive failures pause a task (automatically `@`-mentioning the PR/Issue author in group chats). Routine bot-to-bot handoffs and retries stay silent. Set `feishu_notify = false` to opt a repository out, or set `feishu_receive_ids = [...]` per repository (or comma-separated IDs/Feishu links in `FEISHU_RECEIVE_ID`) to notify multiple chats and contacts. See [configuration](docs/configuration.md#飞书应用通知) for recipient types, `@`-mention overrides, Lark hosts and per-project overrides.
