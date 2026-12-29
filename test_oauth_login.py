import base64
import hashlib
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

import oauth_login
from app import app

KEY = "k" * 40
HOST = "https://www.wigbo.nl"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(
    hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("CONNECTOR_KEY", KEY + "\n")  # pasted with a line break
    client = app.test_client()
    plain_open = client.open
    client.open = lambda *a, **k: plain_open(*a, base_url=HOST, **k)
    return client


def login_url(**changes):
    params = {"response_type": "code", "client_id": "c1", "redirect_uri": CALLBACK,
              "code_challenge": CHALLENGE, "code_challenge_method": "S256",
              "state": "s&1", "resource": HOST + "/mcp", **changes}
    return "/oauth/authorize?" + urlencode(params)


def get_code(client):
    r = client.post(login_url(), data={"key": KEY})
    assert r.status_code == 303 and r.location.startswith(CALLBACK + "?")
    query = parse_qs(urlparse(r.location).query)
    assert query["state"] == ["s&1"] and query["iss"] == [HOST]
    return query["code"][0]


def exchange(client, code, **changes):
    return client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "client_id": "c1",
        "redirect_uri": CALLBACK, "code_verifier": VERIFIER, **changes})


def mcp_status(client, token):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={"Authorization": f"Bearer {token}"}).status_code


def test_full_login(client):
    r = client.post("/mcp", json={})
    assert r.status_code == 401
    url = r.headers["WWW-Authenticate"].split('"')[1]
    assert url.startswith(HOST)
    meta = client.get(urlparse(url).path).json
    assert meta["resource"] == HOST + "/mcp"
    server = client.get("/.well-known/oauth-authorization-server").json
    assert server["issuer"] == meta["authorization_servers"][0] == HOST
    assert client.post("/oauth/register", json={"redirect_uris": [CALLBACK]}).status_code == 201
    assert client.get(login_url()).status_code == 200

    tokens = exchange(client, get_code(client)).json
    assert mcp_status(client, tokens["access_token"]) == 200
    assert mcp_status(client, tokens["refresh_token"]) == 401
    refreshed = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "client_id": "c1",
        "refresh_token": tokens["refresh_token"]}).json
    assert mcp_status(client, refreshed["access_token"]) == 200


def test_code_works_once(client):
    code = get_code(client)
    assert exchange(client, code).status_code == 200
    assert exchange(client, code).json == {"error": "invalid_grant"}


@pytest.mark.parametrize("change", [
    {"code_verifier": "x" * 64}, {"client_id": "other"}, {"redirect_uri": "https://x.nl"}])
def test_stolen_code_is_useless(client, change):
    assert exchange(client, get_code(client), **change).status_code == 400


def test_wrong_key(client):
    r = client.post(login_url(), data={"key": "wrong"})
    assert r.status_code == 401 and b"match CONNECTOR_KEY" in r.data


@pytest.mark.parametrize("change", [
    {"redirect_uri": "https://evil.example/cb"}, {"redirect_uri": CALLBACK + "/x"},
    {"code_challenge_method": "plain"}, {"code_challenge": ""},
    {"resource": "https://wigbo.nl/mcp"}])
def test_bad_login_requests(client, change):
    r = client.post(login_url(**change), data={"key": KEY})
    assert r.status_code == 400 and "Location" not in r.headers


def test_register_refuses_other_sites(client):
    for uris in (["https://evil.example/cb"], [CALLBACK, "https://evil.example"], [], "x", [{}]):
        assert client.post("/oauth/register", json={"redirect_uris": uris}).status_code == 400


def test_missing_key_is_explained(client, monkeypatch):
    monkeypatch.setenv("CONNECTOR_KEY", "")
    r = client.post(login_url(), data={"key": ""})
    assert r.status_code == 400 and b"CONNECTOR_KEY is missing" in r.data


def test_expired_forged_and_revoked_tokens(client, monkeypatch):
    token = exchange(client, get_code(client)).json["access_token"]
    body, sig = token.split(".")
    for bad in (body, body + ".", body + "." + sig[::-1], "x." + sig, ".", "é.é"):
        assert mcp_status(client, bad.encode().decode("latin-1")) == 401
    now = oauth_login.time.time()
    with monkeypatch.context() as m:
        m.setattr(oauth_login.time, "time", lambda: now + 3700)
        assert mcp_status(client, token) == 401
    monkeypatch.setenv("CONNECTOR_KEY", "n" * 40)
    assert mcp_status(client, token) == 401
