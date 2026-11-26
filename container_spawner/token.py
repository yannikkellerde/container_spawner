"""Load the Claude setup token the spawner injects into every run.

The file is mounted only into the spawner. Spawned containers receive the
token as CLAUDE_CODE_OAUTH_TOKEN and never see this file. The expiring
``.claude`` credentials file is not a source.

Two formats are accepted:

* a Claude credentials JSON (``claudeAiOauth.accessToken``)
* a single-line token, as produced by ``claude setup-token``
"""

import json
import logging
import time

log = logging.getLogger(__name__)


class TokenError(Exception):
    pass


def load_token(path: str, now: float | None = None) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            raw = handle.read().strip()
    except OSError as exc:
        raise TokenError(f"cannot read token file: {exc.strerror}") from exc
    if not raw:
        raise TokenError("token file is empty")
    if raw.startswith("{"):
        return _from_credentials(raw, now if now is not None else time.time())
    line = raw.splitlines()[0].strip()
    if line.startswith("CLAUDE_CODE_OAUTH_TOKEN=") or line.startswith(
        "ANTHROPIC_API_KEY="
    ):
        line = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not line or any(ch.isspace() or ch == "\x00" for ch in line):
        raise TokenError("token file must be one token with no whitespace")
    return line


def _from_credentials(raw: str, now: float) -> str:
    try:
        data = json.loads(raw)
        oauth = data["claudeAiOauth"]
        token = oauth["accessToken"]
        expires_at = oauth.get("expiresAt")
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise TokenError(
            "credentials JSON has no claudeAiOauth.accessToken"
        ) from exc
    if not isinstance(token, str) or not token or any(
        ch.isspace() or ch == "\x00" for ch in token
    ):
        raise TokenError("credentials accessToken is empty")
    if isinstance(expires_at, (int, float)):
        seconds = expires_at / 1000 if expires_at > 10_000_000_000 else expires_at
        if seconds <= now:
            raise TokenError("claude access token is expired")
        remaining = seconds - now
        if remaining < 7200:
            log.warning(
                "claude access token expires in %.0f minutes", remaining / 60
            )
    return token


def redact(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[redacted]")
    return text
