import io
import urllib.error

import pytest

from hass_ops import ha_api

JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." + "e" * 120 + "." + "s" * 43


def test_a_token_that_is_not_a_jwt_is_called_cut_short_and_never_shown():
    token = "abc.def" + "x" * 60
    reason = ha_api.rejected_token("test", token)
    assert f"{len(token)} characters" in reason
    assert "cut short" in reason and "docs/setup.md" in reason
    assert token not in reason and "HA_TEST_TOKEN" in reason


def test_a_jwt_shaped_token_is_called_revoked_not_truncated():
    reason = ha_api.rejected_token("prod", JWT)
    assert "deleted" in reason and "cut short" not in reason
    assert JWT not in reason and str(len(JWT)) not in reason


def test_a_401_from_the_rest_api_carries_the_reason(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HA_INSTANCE", "test")
    monkeypatch.setenv("HA_TEST_URL", "https://test.example")
    monkeypatch.setenv("HA_TEST_TOKEN", "short.token")

    def refuse(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b"401: Unauthorized"))

    monkeypatch.setattr(ha_api.urllib.request, "urlopen", refuse)
    with pytest.raises(ha_api.HaApiError) as caught:
        ha_api.HaApi().get("states")
    message = str(caught.value)
    assert message.startswith("GET /api/states -> HTTP 401.")
    assert "11 characters" in message and "short.token" not in message


def test_auth_invalid_on_the_websocket_carries_the_reason(monkeypatch: pytest.MonkeyPatch):
    from hass_ops import ha_ws

    monkeypatch.setenv("HA_INSTANCE", "test")
    monkeypatch.setenv("HA_TEST_URL", "https://test.example")
    monkeypatch.setenv("HA_TEST_TOKEN", "short.token")
    ws = ha_ws.HaWs()
    frames = iter([{"type": "auth_required"}, {"type": "auth_invalid", "message": "Invalid access token or password"}])
    monkeypatch.setattr(ws, "_receive", lambda: next(frames))
    monkeypatch.setattr(ws, "_send", lambda payload: None)
    with pytest.raises(ha_ws.HaWsError) as caught:
        ws._authenticate()
    message = str(caught.value)
    assert message.startswith("Invalid access token or password. test rejected its token")
    assert "short.token" not in message
