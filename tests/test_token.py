import json

import pytest

from container_spawner.token import TokenError, load_token, redact


def test_plain_token_and_env_assignment(tmp_path):
    path = tmp_path / "token"
    path.write_text("setup-token-value\n")
    assert load_token(str(path)) == "setup-token-value"
    path.write_text('CLAUDE_CODE_OAUTH_TOKEN="setup-token-value"\n')
    assert load_token(str(path)) == "setup-token-value"


def test_credentials_json_uses_the_access_token_only(tmp_path):
    path = tmp_path / "credentials.json"
    path.write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "access-token-value",
                    "refreshToken": "refresh-token-value",
                    "expiresAt": 20_000_000_000_000,
                }
            }
        )
    )
    assert load_token(str(path), now=1_000) == "access-token-value"


def test_expired_access_token_is_rejected(tmp_path):
    path = tmp_path / "credentials.json"
    path.write_text(
        json.dumps(
            {"claudeAiOauth": {"accessToken": "access-token-value", "expiresAt": 1_000}}
        )
    )
    with pytest.raises(TokenError, match="expired"):
        load_token(str(path), now=5_000)


def test_redact_replaces_the_token():
    assert redact("saw sekret in the log", "sekret") == "saw [redacted] in the log"
