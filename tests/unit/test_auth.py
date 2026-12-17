"""OAuth scope handling for SourcePartsOIDCProxy."""

from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastmcp.server.auth.oidc_proxy import OIDCConfiguration
from fastmcp.server.auth.providers.jwt import JWTVerifier
from key_value.aio.stores.memory import MemoryStore
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from starlette.requests import Request

from parts_mcp.auth import SourcePartsOIDCProxy

VALID_SCOPES = ["openid", "profile", "email", "offline_access"]


def _make_request(method: str, path: str, *, query: str = "", body: dict | None = None) -> Request:
    raw_body = json.dumps(body).encode() if body is not None else b""
    headers = [(b"content-type", b"application/json")] if body is not None else []
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": headers,
        "server": ("mcp.source.parts", 443),
    }

    async def receive():
        return {"type": "http.request", "body": raw_body, "more_body": False}

    return Request(scope, receive)


@pytest.fixture
def rsa_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch, rsa_pem: bytes) -> SourcePartsOIDCProxy:
    oidc_config = OIDCConfiguration(
        issuer="https://auth.source.parts/",
        authorization_endpoint="https://auth.source.parts/authorize",
        token_endpoint="https://auth.source.parts/oauth/token",
        jwks_uri="https://auth.source.parts/.well-known/jwks.json",
        response_types_supported=["code"],
        subject_types_supported=["public"],
        id_token_signing_alg_values_supported=["RS256"],
    )
    monkeypatch.setattr(
        SourcePartsOIDCProxy, "get_oidc_configuration", lambda *a, **kw: oidc_config
    )
    monkeypatch.setattr(
        SourcePartsOIDCProxy,
        "get_token_verifier",
        lambda self, **kw: JWTVerifier(
            public_key="unused",
            issuer="https://auth.source.parts/",
            audience="https://api.source.parts",
            algorithm="RS256",
            required_scopes=kw.get("required_scopes"),
        ),
    )

    provider = SourcePartsOIDCProxy(
        rsa_private_key_pem=rsa_pem,
        valid_scopes=VALID_SCOPES,
        config_url="https://auth.source.parts/.well-known/openid-configuration",
        client_id="upstream-client",
        client_secret="upstream-secret",
        audience="https://api.source.parts",
        base_url="https://mcp.source.parts",
        issuer_url="https://mcp.source.parts/",
        redirect_path="/auth/callback",
        required_scopes=["openid"],
        client_storage=MemoryStore(),
    )
    provider.set_mcp_path("/mcp")
    return provider


async def _register(proxy: SourcePartsOIDCProxy, body: dict) -> tuple[int, dict]:
    handler = RegistrationHandler(provider=proxy, options=proxy.client_registration_options)
    payload = {
        "redirect_uris": ["http://localhost:3118/callback"],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        **body,
    }
    response = await handler.handle(_make_request("POST", "/register", body=payload))
    return response.status_code, json.loads(response.body)


async def _authorize(proxy: SourcePartsOIDCProxy, client_id: str, scope: str):
    handler = AuthorizationHandler(provider=proxy)
    query = (
        f"response_type=code&client_id={client_id}"
        "&redirect_uri=http%3A%2F%2Flocalhost%3A3118%2Fcallback"
        f"&scope={scope.replace(' ', '+')}&state=abc"
        "&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        "&code_challenge_method=S256"
    )
    return await handler.handle(_make_request("GET", "/authorize", query=query))


@pytest.mark.asyncio
async def test_dcr_without_scope_can_authorize_all_advertised_scopes(proxy):
    status, registration = await _register(proxy, {})

    assert status == 201
    assert set(registration["scope"].split()) == set(VALID_SCOPES)

    response = await _authorize(proxy, registration["client_id"], "openid profile email offline_access")

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("https://mcp.source.parts/consent?txn_id=")


@pytest.mark.asyncio
async def test_dcr_with_subset_scope_can_authorize_offline_access(proxy):
    status, registration = await _register(proxy, {"scope": "openid profile email"})

    assert status == 201

    response = await _authorize(proxy, registration["client_id"], "openid profile email offline_access")

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("https://mcp.source.parts/consent?txn_id=")

    txn_id = parse_qs(urlparse(location).query)["txn_id"][0]
    txn = await proxy._transaction_store.get(key=txn_id)
    upstream_url = proxy._build_upstream_authorize_url(txn_id, txn.model_dump())
    upstream_scopes = parse_qs(urlparse(upstream_url).query)["scope"][0]
    assert upstream_scopes == "openid profile email offline_access"


@pytest.mark.asyncio
async def test_previously_registered_client_can_authorize_offline_access(proxy):
    status, registration = await _register(proxy, {"scope": "openid profile email"})
    assert status == 201
    client_id = registration["client_id"]

    stored_client = await proxy.get_client(client_id)
    stored_client.scope = "openid"
    await proxy._client_store.put(key=client_id, value=stored_client)

    response = await _authorize(proxy, client_id, "openid profile email offline_access")

    assert response.status_code == 302
    assert response.headers["location"].startswith("https://mcp.source.parts/consent?txn_id=")


@pytest.mark.asyncio
async def test_dcr_rejects_unknown_scopes(proxy):
    status, body = await _register(proxy, {"scope": "openid admin"})

    assert status == 400
    assert body["error"] == "invalid_client_metadata"


@pytest.mark.asyncio
async def test_consent_page_renders_for_registered_client(proxy):
    status, registration = await _register(proxy, {"client_name": "kimi-code (parts)"})
    assert status == 201

    response = await _authorize(proxy, registration["client_id"], "openid profile email offline_access")
    assert response.status_code == 302
    txn_id = parse_qs(urlparse(response.headers["location"]).query)["txn_id"][0]

    request = _make_request("GET", "/consent", query=f"txn_id={txn_id}")
    request.scope["app"] = SimpleNamespace(state=SimpleNamespace(fastmcp_server=None))
    consent = await proxy._handle_consent(request)

    assert consent.status_code == 200
    body = consent.body.decode()
    assert "Source Parts" in body
    assert "kimi-code (parts)" in body
    assert 'name="txn_id"' in body
    assert 'name="csrf_token"' in body
    assert 'name="action" value="approve"' in body
    assert 'name="action" value="deny"' in body
