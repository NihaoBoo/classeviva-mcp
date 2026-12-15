from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

import httpx
import keyring
import pytest

from classeviva_mcp import classroom_auth
from classeviva_mcp.credentials import CredentialStore


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CredentialStore:
    vault: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda service, key: vault.get((service, key)))
    monkeypatch.setattr(keyring, "set_password", lambda service, key, value: vault.__setitem__((service, key), value))
    monkeypatch.setattr(keyring, "delete_password", lambda service, key: vault.pop((service, key)))
    return CredentialStore(tmp_path)


@pytest.mark.asyncio
async def test_desktop_login_refresh_and_revoke(
    monkeypatch: pytest.MonkeyPatch, store: CredentialStore, caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = store.data_dir / "client.json"
    cfg.write_text(json.dumps({"installed": {
        "client_id": "test.apps.googleusercontent.com",
        "client_secret": "synthetic-client-secret",
        "auth_uri": "https://example.invalid",
        "token_uri": "https://example.invalid",
    }}))
    query: dict[str, list[str]] = {}
    operations: list[str] = []
    browser_tasks = []

    def fake_browser(url: str) -> bool:
        parsed = urlparse(url)
        assert parsed.netloc == "accounts.google.com"
        query.update(parse_qs(parsed.query))
        redirect = query["redirect_uri"][0]
        assert urlparse(redirect).hostname == "127.0.0.1"
        # The loopback listener must ignore an unrelated callback before the real one.
        def send() -> None:
            with pytest.raises(OSError):
                urlopen(redirect + "?code=unrelated&state=wrong", timeout=5)
            with urlopen(redirect + "?code=synthetic-code&state=" + query["state"][0], timeout=5) as response:
                assert response.status == 200

        browser_tasks.append(asyncio.create_task(asyncio.to_thread(send)))
        return True

    def google(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "oauth2.googleapis.com"
        assert not request.url.query
        form = parse_qs(request.content.decode())
        if request.url.path == "/revoke":
            assert form["token"] == ["synthetic-refresh"]
            operations.append("revoke")
            return httpx.Response(200)
        assert form["client_secret"] == ["synthetic-client-secret"]
        if form["grant_type"] == ["authorization_code"]:
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"][0].encode()).digest()).decode()
            assert query["code_challenge"] == [challenge.rstrip("=")]
            assert query["code_challenge_method"] == ["S256"]
            assert form["code"] == ["synthetic-code"]
            assert all("drive" not in scope for scope in query["scope"][0].split())
            operations.append("exchange")
            return httpx.Response(200, json={
                "access_token": "synthetic-first", "refresh_token": "synthetic-refresh",
                "scope": query["scope"][0], "token_type": "Bearer", "expires_in": 3600,
            })
        assert form["refresh_token"] == ["synthetic-refresh"]
        operations.append("refresh")
        return httpx.Response(200, json={
            "access_token": "synthetic-second", "token_type": "Bearer", "expires_in": 3600,
        })

    monkeypatch.setattr(classroom_auth.webbrowser, "open", fake_browser)
    monkeypatch.setattr(classroom_auth, "build_async_client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(google), **kw
    ))
    with caplog.at_level(logging.DEBUG):
        await classroom_auth.connect(store, cfg)
        await asyncio.gather(*browser_tasks)
        broker = classroom_auth.ClassroomTokens()
        assert await broker.access_token(store) == "synthetic-second"
        assert await broker.access_token(store) == "synthetic-second"
        assert await classroom_auth.disconnect(store)
        assert await broker.access_token(store) == ""
    assert "synthetic-code" not in caplog.text
    assert "synthetic-refresh" not in caplog.text
    assert operations == ["exchange", "refresh", "revoke"]
    assert store.load_classroom_grant() == {}


@pytest.mark.asyncio
async def test_revoke_offline_still_erases_local_grant(store: CredentialStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.save_classroom_grant({"refresh_token": "synthetic-refresh"})

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret body omitted", request=request)

    monkeypatch.setattr(classroom_auth, "build_async_client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(offline), **kw
    ))
    assert not await classroom_auth.disconnect(store)
    assert store.load_classroom_grant() == {}


def test_google_grant_never_uses_the_plaintext_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*args: object) -> None:
        raise RuntimeError("unavailable")

    monkeypatch.setattr(keyring, "set_password", unavailable)
    store = CredentialStore(tmp_path, allow_insecure_plaintext=True)
    store._dpapi = False
    with pytest.raises(RuntimeError, match="Archivio sicuro"):
        store.save_classroom_grant({"refresh_token": "synthetic-refresh"})
    assert not list(tmp_path.iterdir())


def test_scope_allowed_accepts_google_student_submissions_alias() -> None:
    valid_3 = " ".join([
        "https://www.googleapis.com/auth/classroom.courses.readonly",
        "https://www.googleapis.com/auth/classroom.student-submissions.me.readonly",
        "https://www.googleapis.com/auth/classroom.courseworkmaterials.readonly",
    ])
    assert classroom_auth._scope_allowed({"scope": valid_3}, required=True)

    valid_4 = valid_3 + " https://www.googleapis.com/auth/classroom.announcements.readonly"
    assert classroom_auth._scope_allowed({"scope": valid_4}, required=True)

    extra_scope = valid_4 + " https://www.googleapis.com/auth/drive.readonly"
    assert not classroom_auth._scope_allowed({"scope": extra_scope}, required=True)

    missing_scope = "https://www.googleapis.com/auth/classroom.courses.readonly"
    assert not classroom_auth._scope_allowed({"scope": missing_scope}, required=True)


@pytest.mark.asyncio
async def test_fetch_classroom_announcements_and_403_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    from classeviva_mcp import classroom_ical

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/courses"):
            return httpx.Response(200, json={"courses": [{"id": "c1", "name": "5AI Sistemi"}]})
        if request.url.path.endswith("/courses/c1/announcements"):
            return httpx.Response(200, json={"announcements": [{
                "id": "a1",
                "text": "Verifica Unita 2 venerdi",
                "creationTime": "2026-12-10T10:00:00Z",
                "alternateLink": "https://classroom.google.com/c/abc/p/a1",
            }]})
        return httpx.Response(404)

    monkeypatch.setattr(classroom_ical, "build_async_client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), **kw
    ))
    items, warnings = await classroom_ical.fetch_classroom_announcements("tok", query="Unita 2")
    assert len(items) == 1
    assert items[0]["subject"] == "5AI Sistemi"
    assert "Verifica Unita 2" in items[0]["text"]
    assert warnings == []

    def handler_403(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/courses"):
            return httpx.Response(200, json={"courses": [{"id": "c1", "name": "5AI Sistemi"}]})
        return httpx.Response(403)

    monkeypatch.setattr(classroom_ical, "build_async_client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(handler_403), **kw
    ))
    items2, warnings2 = await classroom_ical.fetch_classroom_announcements("tok")
    assert items2 == []
    assert any("classroom logout" in w for w in warnings2)


def test_wipe_all_and_secret_autodiscovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from classeviva_mcp import __main__ as cli_main
    from classeviva_mcp.credentials import find_google_desktop_secret_files

    vault: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda service, key: vault.get((service, key)))
    monkeypatch.setattr(keyring, "set_password", lambda service, key, value: vault.__setitem__((service, key), value))
    monkeypatch.setattr(keyring, "delete_password", lambda service, key: vault.pop((service, key)))

    data_dir = tmp_path / "appdata"
    store = CredentialStore(data_dir)
    store.save_classroom_grant({"client_id": "x.apps.googleusercontent.com", "refresh_token": "r"})
    assert data_dir.exists()
    res = store.wipe_all()
    assert res["keyring_remaining"] == 0
    assert res["data_dir_removed"] is True
    assert not data_dir.exists()

    dl = tmp_path / "dl"
    dl.mkdir()
    (dl / "client_secret_bad.json").write_text('{"web": {"client_id": "other"}}', encoding="utf-8")
    good = dl / "client_secret_123.apps.googleusercontent.com.json"
    good.write_text('{"installed": {"client_id": "123.apps.googleusercontent.com"}}', encoding="utf-8")
    assert find_google_desktop_secret_files(dl) == [good]

    parser = cli_main.build_parser()
    assert parser.parse_args(["today", "--compact"]).compact is True
    assert parser.parse_args(["homework", "--days", "14"]).days == 14
    assert parser.parse_args(["announcements", "--limit", "5"]).limit == 5
    assert parser.parse_args(["wipe", "--yes", "--remove-downloads"]).remove_downloads is True
    assert parser.parse_args(["classroom", "login"]).client_secrets is None
