"""Host-only Feishu app authentication, chat member @mention resolution, and interactive topic cards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from menderbug.config import ConfigError, FeishuTarget, ProjectConfig, redact_secrets

log = logging.getLogger(__name__)
_INVALID_TOKEN = {99991661, 99991663, 99991668}
_STALE_THREAD_ROOT_CODES = {230011, 230020, 230027, 232006, 99992354}
_MEMBER_CACHE_TTL = 900.0
_MEMBER_REFRESH_COOLDOWN = 60.0
_MAX_MEMBER_PAGES = 10
_SAFE_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SAFE_MSG_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{1,128}$")
_AT_TAG_RE = re.compile(r"(?i)<\s*(/?)\s*at\b")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$")


@dataclass(frozen=True)
class FeishuMention:
    login: str
    name: str = ""


class FeishuError(Exception):
    def __init__(self, code: int):
        self.code = code
        super().__init__(f"Feishu code {code}")


def _safe_reason(exc: Exception) -> str:
    if isinstance(exc, FeishuError):
        return str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    return type(exc).__name__


def _is_stale_thread_root(exc: Exception) -> bool:
    """Return True only when Feishu confirms the root message was recalled, deleted, or permanently gone."""
    if isinstance(exc, FeishuError):
        return exc.code in _STALE_THREAD_ROOT_CODES
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (404, 410)
    return False


def _neutralize_at_tags(text: str) -> str:
    """Prevent untrusted or agent-authored text from forging Feishu <at> / @all tags."""
    return _AT_TAG_RE.sub(r"＜\1at", text)


def _escape_plain_markdown(text: str) -> str:
    """Neutralize Markdown link/image syntax in plain-text metadata fields like titles."""
    return text.replace("[", "［").replace("]", "］")


def _format_markdown_summary(raw: str, limit: int = 500) -> str:
    """Preserve readable Markdown structure (lists, code, paragraphs) for Feishu cards."""
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    blank_streak = 0
    in_fence = False
    for raw_line in normalized.split("\n"):
        line = raw_line.rstrip()
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            blank_streak = 0
            lines.append(line)
            continue
        if not in_fence:
            if not line.strip():
                blank_streak += 1
                if blank_streak <= 1 and lines:
                    lines.append("")
                continue
            blank_streak = 0
            heading = _HEADING_RE.match(line)
            if heading:
                lines.append(f"**{heading.group(1)}**")
            else:
                lines.append(line)
        else:
            lines.append(line)

    while lines and not lines[-1]:
        lines.pop()
    text = "\n".join(lines).strip()
    if len(text) <= limit:
        return text

    cut = text[: limit - 1].rstrip()
    fence_count = cut.count("```")
    suffix = "…"
    if fence_count % 2 == 1:
        suffix = "\n```…"
    elif cut.replace("```", "").count("`") % 2 == 1:
        suffix = "`…"
    max_body = max(0, limit - len(suffix))
    return text[:max_body].rstrip() + suffix


def _card_header_template(title: str) -> str:
    if "审查通过" in title:
        return "green"
    if "需修改" in title:
        return "orange"
    if "裁决" in title or "确认" in title:
        return "wathet"
    if "写锁" in title:
        return "yellow"
    if "异常" in title or "上限" in title:
        return "red"
    return "blue"


def _card_button_label(title: str, target: str) -> str:
    suffix = f" {target}" if target else ""
    if "审查通过" in title:
        return f"前往合并{suffix}"
    if "需修改" in title:
        return f"查看{suffix} 审查详情"
    if "裁决" in title:
        return f"前往{suffix} 裁决"
    return f"查看{suffix} 详情".strip()


def _normalize_mention_rule(raw: str) -> tuple[str, str]:
    target = raw.strip()
    if ":" in target:
        prefix, rest = (part.strip() for part in target.split(":", 1))
        kind = prefix.lower()
        if kind in ("open_id", "union_id", "user_id", "name") and rest:
            return kind, rest
    if target[:3] == "ou_":
        return "open_id", target
    if target[:3] == "on_":
        return "union_id", target
    return "name", target


class FeishuClient:
    def __init__(self, config: ProjectConfig):
        self.config = config
        self._lock = threading.Lock()
        self._token = ""
        self._refresh_at = 0.0
        self._member_cache: dict[str, tuple[float, tuple[tuple[str, str], ...], bool]] = {}
        self._mentions_map: dict[str, tuple[str, str]] = {
            login.strip().casefold(): _normalize_mention_rule(val)
            for login, val in config.feishu_mentions
            if login.strip() and val.strip()
        }

    def redact(self, text: str) -> str:
        secrets = (self.config.token, self.config.webhook_secret, self.config.feishu_app_secret, self._token)
        return redact_secrets(text, secrets)

    def _request(self, method: str, path: str, data: dict | None = None, token: str = "") -> dict:
        headers: dict[str, str] = {}
        payload: bytes | None = None
        if data is not None:
            payload = json.dumps(data).encode()
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(
            f"https://{self.config.feishu_host}/open-apis/{path}",
            data=payload,
            headers=headers,
            method=method,
        )
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                with exc:
                    result = json.load(exc)
            except ValueError:
                raise exc from None
            if not result.get("code"):
                raise
        code = result.get("code")
        if type(code) is not int or code != 0:
            raise FeishuError(code if type(code) is int else -1)
        return result

    def _post(self, path: str, data: dict, token: str = "") -> dict:
        return self._request("POST", path, data, token)

    def _get(self, path: str, token: str = "") -> dict:
        return self._request("GET", path, None, token)

    def _access_token(self, rejected: str = "") -> str:
        with self._lock:
            now = time.monotonic()
            if self._token and self._token == rejected:
                self._refresh_at = 0.0
            if self._token and now < self._refresh_at:
                return self._token
            result = self._post("auth/v3/tenant_access_token/internal", {
                "app_id": self.config.feishu_app_id,
                "app_secret": self.config.feishu_app_secret,
            })
            token = result.get("tenant_access_token")
            ttl = int(result.get("expire", 7200))
            if not isinstance(token, str) or not token.strip() or ttl <= 0:
                raise FeishuError(-1)
            self._token = token
            self._refresh_at = now + ttl - min(60, ttl / 10)
            return token

    def check(self) -> None:
        try:
            self._access_token()
        except Exception as exc:
            raise ConfigError(f"{self.config.key}: Feishu tenant_access_token check failed ({_safe_reason(exc)})") from None

    def _targets(self) -> tuple[FeishuTarget, ...]:
        if self.config.feishu_targets:
            return self.config.feishu_targets
        if self.config.feishu_receive_id:
            return (FeishuTarget(self.config.feishu_receive_id, self.config.feishu_receive_id_type),)
        return ()

    def _chat_members(
        self, chat_id: str, token: str, *, force_refresh: bool = False
    ) -> tuple[tuple[tuple[str, str], ...], bool, str]:
        now = time.monotonic()
        with self._lock:
            cached = self._member_cache.get(chat_id)
        if cached is not None:
            fetched_at, items, is_complete = cached
            if not force_refresh and (now - fetched_at) < _MEMBER_CACHE_TTL:
                return items, is_complete, token
            if force_refresh and (now - fetched_at) < _MEMBER_REFRESH_COOLDOWN:
                return items, is_complete, token

        collected: list[tuple[str, str]] = []
        page_token = ""
        complete = False
        encoded_chat = urllib.parse.quote(chat_id, safe="")
        try:
            for _ in range(_MAX_MEMBER_PAGES):
                query = "member_id_type=open_id&page_size=100"
                if page_token:
                    query += f"&page_token={urllib.parse.quote(page_token, safe='')}"
                path = f"im/v1/chats/{encoded_chat}/members?{query}"
                result: dict = {}
                for attempt in range(2):
                    try:
                        result = self._get(path, token)
                        break
                    except FeishuError as exc:
                        if attempt or exc.code not in _INVALID_TOKEN:
                            raise
                        token = self._access_token(rejected=token)
                data = result.get("data")
                if not isinstance(data, dict):
                    break
                for row in data.get("items") or ():
                    if not isinstance(row, dict) or row.get("is_agent"):
                        continue
                    mid = str(row.get("member_id") or "").strip()
                    mname = str(row.get("name") or "").strip()
                    if mid and mname and mid.casefold() != "all" and _SAFE_USER_ID_RE.fullmatch(mid):
                        collected.append((mid, mname))
                if not data.get("has_more"):
                    complete = True
                    break
                next_token = str(data.get("page_token") or "").strip()
                if not next_token:
                    break
                page_token = next_token
        except Exception as exc:
            log.debug(
                "Feishu chat member lookup skipped project=%s reason=%s",
                self.config.key,
                _safe_reason(exc),
            )
            if cached is not None:
                return cached[1], cached[2], token
            return (), False, token

        frozen = tuple(collected) if complete else ()
        with self._lock:
            self._member_cache[chat_id] = (time.monotonic(), frozen, complete)
        return frozen, complete, token

    @staticmethod
    def _match_member_by_names(
        members: tuple[tuple[str, str], ...], candidates: Sequence[str]
    ) -> tuple[str, str] | None:
        """Return unique (member_id, name) match, or None on miss or homonym ambiguity."""
        for cand in candidates:
            needle = cand.strip().casefold()
            if not needle:
                continue
            matches: dict[str, str] = {}
            for mid, mname in members:
                if mname.strip().casefold() == needle and mid not in matches:
                    matches[mid] = mname
            if len(matches) == 1:
                return next(iter(matches.items()))
            if len(matches) > 1:
                return None
        return None

    def _resolve_chat_mentions(
        self, chat_id: str, mentions: Sequence[FeishuMention], token: str
    ) -> tuple[str, str]:
        if not mentions:
            return "", token
        seen_logins: set[str] = set()
        rendered: list[str] = []
        for item in mentions:
            login = item.login.strip()
            if not login:
                continue
            login_key = login.casefold()
            if login_key in seen_logins:
                continue
            seen_logins.add(login_key)
            display_name = item.name.strip()

            mapped = self._mentions_map.get(login_key)
            if mapped is not None and mapped[0] in ("open_id", "union_id", "user_id"):
                uid = mapped[1]
                if uid.casefold() != "all" and _SAFE_USER_ID_RE.fullmatch(uid):
                    rendered.append(f'<at id="{uid}"></at>')
                    continue

            if mapped is not None and mapped[0] == "name" and mapped[1].strip():
                # Explicit display-name mapping is authoritative; never fall back to Git name/login and risk @-ing someone else.
                candidates = [mapped[1].strip()]
            else:
                candidates = [c for c in (display_name, login) if c]

            members, complete, token = self._chat_members(chat_id, token)
            matched = self._match_member_by_names(members, candidates) if complete else None
            if complete and matched is None and members:
                refreshed, refreshed_complete, token = self._chat_members(chat_id, token, force_refresh=True)
                if refreshed_complete and refreshed != members:
                    matched = self._match_member_by_names(refreshed, candidates)
            if matched is not None:
                mid, _ = matched
                rendered.append(f'<at id="{mid}"></at>')
                continue

            if display_name and display_name.casefold() != login_key:
                rendered.append(f"@{_neutralize_at_tags(display_name)} ({_neutralize_at_tags(login)})")
            else:
                rendered.append(f"@{_neutralize_at_tags(display_name or login)}")

        return " ".join(rendered), token

    def _build_card_content(
        self,
        *,
        title: str,
        target: str,
        url: str,
        detail: str,
        subject: str,
        commit_sha: str,
        mention_text: str,
        is_reply: bool,
    ) -> str:
        safe_title = " ".join(_neutralize_at_tags(self.redact(title)).split())
        safe_target = " ".join(_neutralize_at_tags(self.redact(target)).split())
        safe_url = self.redact(url).strip()
        safe_subject = _escape_plain_markdown(" ".join(_neutralize_at_tags(self.redact(subject)).split()))
        safe_sha = " ".join(_neutralize_at_tags(self.redact(commit_sha)).split())
        repo_short = self.config.path.rsplit("/", 1)[-1]

        header_title = f"{safe_title} · {safe_target}" if safe_target else safe_title
        elements: list[dict] = []

        if is_reply:
            meta_parts: list[str] = []
            if mention_text:
                meta_parts.append(f"**负责人**：{mention_text}")
            if safe_sha:
                meta_parts.append(f"**提交**：`{safe_sha}`")
            if not meta_parts:
                meta_parts.append(f"**仓库**：`{repo_short}`")
            elements.append({"tag": "markdown", "content": "　|　".join(meta_parts)})
        else:
            first_line = f"**仓库**：`{repo_short}`"
            if safe_sha:
                first_line += f"　|　**提交**：`{safe_sha}`"
            meta_lines = [first_line]
            if safe_subject:
                meta_lines.append(f"**标题**：{safe_subject}")
            if mention_text:
                meta_lines.append(f"**负责人**：{mention_text}")
            elements.append({"tag": "markdown", "content": "\n".join(meta_lines)})

        if detail:
            elements.append({"tag": "hr"})
            elements.append({"tag": "markdown", "content": detail})

        if safe_url.startswith(("https://", "http://")):
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": _card_button_label(safe_title, safe_target)},
                            "type": "primary",
                            "url": safe_url,
                        }
                    ],
                }
            )

        elements.append(
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": f"{self.config.path} · Menderbug"}],
            }
        )

        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": _card_header_template(safe_title),
                "title": {"tag": "plain_text", "content": header_title},
            },
            "elements": elements,
        }
        return json.dumps(card, ensure_ascii=False)

    def send_with_threads(
        self,
        title: str,
        target: str,
        url: str,
        summary: str,
        *,
        subject: str = "",
        commit_sha: str = "",
        mentions: Sequence[FeishuMention] = (),
        thread_roots: Mapping[str, str] | None = None,
    ) -> tuple[bool, dict[str, str]]:
        updated_roots: dict[str, str] = {
            str(k): str(v).strip()
            for k, v in (thread_roots or {}).items()
            if str(k).strip() and str(v).strip()
        }
        targets = self._targets()
        if not targets:
            return False, updated_roots
        try:
            token = self._access_token()
        except Exception as exc:
            log.warning("Feishu notification failed project=%s reason=%s", self.config.key, _safe_reason(exc))
            return False, updated_roots

        detail = _format_markdown_summary(_neutralize_at_tags(self.redact(summary)), limit=500)
        delivered = 0

        for dest in targets:
            dest_key = f"{dest.receive_id_type}:{dest.receive_id}"
            mention_text = ""
            if dest.receive_id_type == "chat_id" and mentions:
                mention_text, token = self._resolve_chat_mentions(dest.receive_id, mentions, token)

            existing_root = updated_roots.get(dest_key, "") if dest.receive_id_type == "chat_id" else ""
            if existing_root and _SAFE_MSG_ID_RE.fullmatch(existing_root):
                reply_content = self._build_card_content(
                    title=title,
                    target=target,
                    url=url,
                    detail=detail,
                    subject=subject,
                    commit_sha=commit_sha,
                    mention_text=mention_text,
                    is_reply=True,
                )
                reply_path = f"im/v1/messages/{urllib.parse.quote(existing_root, safe='')}/reply"
                try:
                    for attempt in range(2):
                        try:
                            self._post(
                                reply_path,
                                {
                                    "msg_type": "interactive",
                                    "content": self.redact(reply_content),
                                    "reply_in_thread": True,
                                },
                                token,
                            )
                            delivered += 1
                            break
                        except FeishuError as exc:
                            if attempt or exc.code not in _INVALID_TOKEN:
                                raise
                            token = self._access_token(rejected=token)
                    continue
                except Exception as exc:
                    if not _is_stale_thread_root(exc):
                        log.warning(
                            "Feishu notification failed project=%s target_type=%s reason=%s",
                            self.config.key,
                            dest.receive_id_type,
                            _safe_reason(exc),
                        )
                        continue
                    log.info(
                        "Feishu thread root stale project=%s reason=%s; rebuilding topic card",
                        self.config.key,
                        _safe_reason(exc),
                    )
                    updated_roots.pop(dest_key, None)

            root_content = self._build_card_content(
                title=title,
                target=target,
                url=url,
                detail=detail,
                subject=subject,
                commit_sha=commit_sha,
                mention_text=mention_text,
                is_reply=False,
            )
            path = f"im/v1/messages?receive_id_type={dest.receive_id_type}"
            try:
                res: dict = {}
                for attempt in range(2):
                    try:
                        res = self._post(
                            path,
                            {
                                "receive_id": dest.receive_id,
                                "msg_type": "interactive",
                                "content": self.redact(root_content),
                            },
                            token,
                        )
                        delivered += 1
                        break
                    except FeishuError as exc:
                        if attempt or exc.code not in _INVALID_TOKEN:
                            raise
                        token = self._access_token(rejected=token)
                if dest.receive_id_type == "chat_id":
                    data = res.get("data")
                    msg_id = str(data.get("message_id") or "").strip() if isinstance(data, dict) else ""
                    if msg_id and _SAFE_MSG_ID_RE.fullmatch(msg_id):
                        updated_roots[dest_key] = msg_id
            except Exception as exc:
                log.warning(
                    "Feishu notification failed project=%s target_type=%s reason=%s",
                    self.config.key,
                    dest.receive_id_type,
                    _safe_reason(exc),
                )
        return delivered > 0, updated_roots

    def send(
        self,
        title: str,
        target: str,
        url: str,
        summary: str,
        *,
        subject: str = "",
        commit_sha: str = "",
        mentions: Sequence[FeishuMention] = (),
    ) -> bool:
        ok, _ = self.send_with_threads(
            title,
            target,
            url,
            summary,
            subject=subject,
            commit_sha=commit_sha,
            mentions=mentions,
        )
        return ok
