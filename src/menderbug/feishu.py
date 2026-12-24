"""Host-only Feishu app authentication and best-effort text messages."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request

from menderbug.config import ConfigError, FeishuTarget, ProjectConfig, redact_secrets

log = logging.getLogger(__name__)
_INVALID_TOKEN = {99991661, 99991663, 99991668}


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


class FeishuClient:
    def __init__(self, config: ProjectConfig):
        self.config = config
        self._lock = threading.Lock()
        self._token = ""
        self._refresh_at = 0.0

    def redact(self, text: str) -> str:
        secrets = (self.config.token, self.config.webhook_secret, self.config.feishu_app_secret, self._token)
        return redact_secrets(text, secrets)

    def _post(self, path: str, data: dict, token: str = "") -> dict:
        request = urllib.request.Request(
            f"https://{self.config.feishu_host}/open-apis/{path}",
            data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json; charset=utf-8"},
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

    def send(self, title: str, target: str, url: str, summary: str) -> bool:
        targets = self._targets()
        if not targets:
            return False
        try:
            token = self._access_token()
        except Exception as exc:
            log.warning("Feishu notification failed project=%s reason=%s", self.config.key, _safe_reason(exc))
            return False

        detail = " ".join(self.redact(summary).split())
        if len(detail) > 500:
            detail = detail[:499] + "…"
        text = f"【{title}】\n{self.config.path} · {target}\n{url}\n{detail}"
        delivered = 0
        for dest in targets:
            path = f"im/v1/messages?receive_id_type={dest.receive_id_type}"
            try:
                for attempt in range(2):
                    try:
                        self._post(path, {
                            "receive_id": dest.receive_id,
                            "msg_type": "text",
                            "content": json.dumps({"text": self.redact(text)}, ensure_ascii=False),
                        }, token)
                        delivered += 1
                        break
                    except FeishuError as exc:
                        if attempt or exc.code not in _INVALID_TOKEN:
                            raise
                        token = self._access_token(rejected=token)
            except Exception as exc:
                log.warning(
                    "Feishu notification failed project=%s target_type=%s reason=%s",
                    self.config.key,
                    dest.receive_id_type,
                    _safe_reason(exc),
                )
        return delivered > 0
