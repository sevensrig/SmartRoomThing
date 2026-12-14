import io
import json as _json
import urllib.error

import pytest


class FakeResponse:
    status = 204

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def spotify(server, monkeypatch):
    """Capture Spotify playback commands instead of sending them."""
    sent = []
    monkeypatch.setattr(server, "_spotify_access_token", lambda: "test-token")

    def fake_urlopen(req, timeout=None):
        sent.append(req)
        return FakeResponse()

    monkeypatch.setattr(server.urllib.request, "urlopen", fake_urlopen)
    return sent


@pytest.mark.parametrize("route,method,endpoint", [
    ("/spotify/play", "PUT", "play"),
    ("/spotify/pause", "PUT", "pause"),
    ("/spotify/next", "POST", "next"),
    ("/spotify/previous", "POST", "previous"),
    # Back button, past the first few seconds: seek to the start, don't skip.
    ("/spotify/restart", "PUT", "seek?position_ms=0"),
])
def test_playback_routes_send_the_right_command(client, spotify, route, method, endpoint):
    r = client.post(route)
    assert r.get_json() == {"ok": True, "status": 204}
    (req,) = spotify
    assert req.get_method() == method
    assert req.full_url == "https://api.spotify.com/v1/me/player/" + endpoint
    assert req.get_header("Authorization") == "Bearer test-token"


def test_no_active_device_gets_a_readable_error(server, client, monkeypatch):
    monkeypatch.setattr(server, "_spotify_access_token", lambda: "test-token")

    def not_found(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(server.urllib.request, "urlopen", not_found)
    r = client.post("/spotify/restart")
    assert r.status_code == 502
    assert r.get_json()["error"] == "no active Spotify device"


def test_commands_without_spotify_configured_fail_cleanly(client):
    r = client.post("/spotify/restart")
    assert r.status_code == 503


def test_now_playing_without_spotify_configured_is_empty(client):
    assert client.get("/spotify/now-playing").get_json() == {"item": None, "is_playing": False}


@pytest.mark.parametrize("url", [
    "http://i.scdn.co/image/abc",          # not https
    "https://evil.example/image.jpg",      # not a Spotify CDN
    "https://evil.example/?x=.scdn.co",    # CDN name only in the query
    "https://scdn.co.evil.example/a.jpg",  # CDN name as a prefix
])
def test_art_proxy_is_not_an_open_relay(client, url):
    assert client.get("/spotify/art", query_string={"u": url}).status_code == 403


# --- Refresh-token lifecycle ------------------------------------------------
# Spotify can rotate the refresh token on any refresh and later revoke the old
# one. A server that ignored the new token died with "invalid_grant: Refresh
# token revoked" and showed nothing playing until someone re-authorized.


@pytest.fixture
def creds(server, monkeypatch):
    """Configured Spotify credentials, restored afterwards."""
    monkeypatch.setattr(server, "SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setattr(server, "SPOTIFY_CLIENT_SECRET", "top-secret")
    monkeypatch.setattr(server, "SPOTIFY_REFRESH_TOKEN", "old-refresh")
    monkeypatch.setattr(server, "SPOTIFY_CONFIGURED", True)
    monkeypatch.setitem(server.CONFIG, "spotify_refresh_token", "old-refresh")
    monkeypatch.setattr(server, "_TOKEN_CACHE", {"access_token": None, "expires_at": 0.0})
    return server


def fake_token_endpoint(monkeypatch, server, payload, status=200):
    calls = []

    def fake_https(host, method, path, headers=None, body=None):
        calls.append((host, path, body.decode()))
        return status, {}, _json.dumps(payload).encode()

    monkeypatch.setattr(server, "_https", fake_https)
    return calls


def saved_refresh_token(server):
    with open(server.PRESETS_PATH) as f:
        return _json.load(f)["spotify_refresh_token"]


def test_rotated_refresh_token_is_adopted_and_saved(creds, monkeypatch):
    server = creds
    fake_token_endpoint(monkeypatch, server,
                        {"access_token": "acc", "expires_in": 3600, "refresh_token": "new-refresh"})
    assert server._spotify_access_token() == "acc"
    assert server.SPOTIFY_REFRESH_TOKEN == "new-refresh"
    assert saved_refresh_token(server) == "new-refresh"


def test_refresh_without_rotation_keeps_the_token(creds, monkeypatch):
    server = creds
    fake_token_endpoint(monkeypatch, server, {"access_token": "acc", "expires_in": 3600})
    assert server._spotify_access_token() == "acc"
    assert server.SPOTIFY_REFRESH_TOKEN == "old-refresh"


def test_auth_exchange_saves_the_new_refresh_token(creds, client, monkeypatch):
    server = creds
    calls = fake_token_endpoint(monkeypatch, server,
                                {"access_token": "acc", "expires_in": 3600, "refresh_token": "fresh"})
    r = client.post("/auth/exchange", json={"code": "the-code"})
    assert r.get_json() == {"ok": True}
    assert "grant_type=authorization_code" in calls[0][2]
    assert "code=the-code" in calls[0][2]
    assert server.SPOTIFY_REFRESH_TOKEN == "fresh"
    assert saved_refresh_token(server) == "fresh"
    # Usable immediately, without a restart or another refresh.
    assert server._spotify_access_token() == "acc"


def test_auth_exchange_rejection_keeps_the_old_token(creds, client, monkeypatch):
    server = creds
    fake_token_endpoint(monkeypatch, server,
                        {"error": "invalid_grant", "error_description": "Invalid authorization code"},
                        status=400)
    r = client.post("/auth/exchange", json={"code": "bogus"})
    assert r.status_code == 502
    assert r.get_json()["error"] == "Invalid authorization code"
    assert server.SPOTIFY_REFRESH_TOKEN == "old-refresh"


def test_auth_page_does_not_leak_the_client_secret(creds, client):
    # Port 5005 is reachable from the whole LAN.
    html = client.get("/auth").get_data(as_text=True)
    assert "cid" in html
    assert "top-secret" not in html
