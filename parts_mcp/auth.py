"""RS256 JWT signing and OIDC proxy for Claude.ai MCP OAuth.

FastMCP's built-in JWTIssuer uses HS256 (symmetric). Claude.ai expects to
validate tokens by fetching /.well-known/jwks.json, which requires asymmetric
signing (RS256). This module provides:

- RS256JWTIssuer: Drop-in replacement for JWTIssuer that signs with an RSA key
  and exposes the public key as a JWKS endpoint.
- SourcePartsOIDCProxy: OIDCProxy subclass that injects valid_scopes (omitted
  by upstream OIDCProxy) and uses RS256JWTIssuer.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlparse, urlunparse

from authlib.jose import JsonWebKey, JsonWebToken
from authlib.jose.errors import JoseError
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
)
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from mcp.shared.auth import OAuthClientInformationFull

logger = logging.getLogger(__name__)

# Source Parts branding for all OAuth pages
_SP_ICON_URL = "https://source.parts/favicon-310x310.png"
_SP_SERVER_NAME = "Source Parts"

# Auth0 user claims extracted from id_token during OAuth code exchange.
# Set by SourcePartsOIDCProxy.exchange_authorization_code, read by
# RS256JWTIssuer.issue_access_token to embed sub/email in the FastMCP JWT.
_auth0_user_claims: ContextVar[dict | None] = ContextVar("_auth0_user_claims", default=None)


class RS256JWTIssuer:
    """Drop-in replacement for FastMCP's JWTIssuer that uses RS256.

    Signs tokens with an RSA private key and exposes the public key via
    get_jwks() for the /.well-known/jwks.json endpoint.

    Implements the same interface as JWTIssuer: issue_access_token,
    issue_refresh_token, verify_token.
    """

    def __init__(
        self,
        issuer: str,
        audience: str,
        rsa_private_key_pem: bytes,
        access_token_ttl: int = 7 * 24 * 3600,
    ):
        self.issuer = issuer
        self.audience = audience

        # Load the RSA private key
        private_key = load_pem_private_key(rsa_private_key_pem, password=None)
        public_key = private_key.public_key()

        # Public key PEM for verification
        self._public_pem = public_key.public_bytes(
            encoding=Encoding.PEM,
            format=PublicFormat.SubjectPublicKeyInfo,
        )

        # Build the JWK for the public key (used in JWKS endpoint)
        jwk = JsonWebKey.import_key(self._public_pem, {"kty": "RSA"})
        self._jwk_dict = jwk.as_dict()
        self._jwk_dict.update({"alg": "RS256", "use": "sig"})
        self._kid = self._jwk_dict.get("kid", "")

        # Private key PEM for signing
        self._private_pem = private_key.private_bytes(
            encoding=Encoding.PEM,
            format=PrivateFormat.PKCS8,
            encryption_algorithm=NoEncryption(),
        )

        self._jwt = JsonWebToken(["RS256"])
        self._access_token_ttl = access_token_ttl

    def issue_access_token(
        self,
        client_id: str,
        scopes: list[str],
        jti: str,
        expires_in: int = 3600,
        upstream_claims: dict[str, Any] | None = None,
    ) -> str:
        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT", "kid": self._kid}
        payload = {
            "iss": self.issuer,
            "aud": self.audience,
            "client_id": client_id,
            "scope": " ".join(scopes),
            "exp": now + self._access_token_ttl,
            "iat": now,
            "jti": jti,
        }

        # Merge Auth0 user identity (sub, email) if available. fastmcp 3.4.2+
        # passes upstream_claims here directly; fall back to the contextvar set
        # by SourcePartsOIDCProxy during OAuth code exchange for older paths.
        extra = upstream_claims or _auth0_user_claims.get()
        if extra:
            if extra.get("sub"):
                payload["sub"] = extra["sub"]
            if extra.get("email"):
                payload["email"] = extra["email"]

        token_bytes = self._jwt.encode(header, payload, self._private_pem)
        token = token_bytes.decode("utf-8")
        logger.debug(
            "Issued RS256 access token for client=%s jti=%s exp=%d sub=%s",
            client_id,
            jti[:8],
            payload["exp"],
            payload.get("sub", "none"),
        )
        return token

    def issue_refresh_token(
        self,
        client_id: str,
        scopes: list[str],
        jti: str,
        expires_in: int,
        upstream_claims: dict[str, Any] | None = None,
    ) -> str:
        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT", "kid": self._kid}
        payload = {
            "iss": self.issuer,
            "aud": self.audience,
            "client_id": client_id,
            "scope": " ".join(scopes),
            "exp": now + expires_in,
            "iat": now,
            "jti": jti,
            "token_use": "refresh",
        }
        token_bytes = self._jwt.encode(header, payload, self._private_pem)
        token = token_bytes.decode("utf-8")
        logger.debug(
            "Issued RS256 refresh token for client=%s jti=%s exp=%d",
            client_id,
            jti[:8],
            payload["exp"],
        )
        return token

    def verify_token(self, token: str) -> dict[str, Any]:
        try:
            payload = self._jwt.decode(token, self._public_pem)

            exp = payload.get("exp")
            if exp and exp < time.time():
                raise JoseError("Token has expired")

            if payload.get("iss") != self.issuer:
                raise JoseError("Invalid token issuer")

            if payload.get("aud") != self.audience:
                raise JoseError("Invalid token audience")

            return payload
        except JoseError:
            raise

    def get_jwks(self) -> dict:
        """Return JWKS document for /.well-known/jwks.json."""
        return {"keys": [self._jwk_dict]}


def load_rsa_private_key(env_value: str) -> bytes:
    """Decode a base64-encoded PEM private key from an env var value."""
    return base64.b64decode(env_value)


def _rewrite_claude_code_redirect_uri(uri: str) -> str:
    """Rewrite portless localhost redirect URIs to port 3118.

    Claude Code 2.1.80+ (CIMD regression #37747) sends redirect_uri=http://localhost/callback
    or http://127.0.0.1/callback (no port, from the CIMD document at
    https://claude.ai/oauth/claude-code-client-metadata) but starts its OAuth
    callback server on port 3118. The browser redirects to port 80 (implicit),
    nothing is listening there, and Claude Code hangs waiting for the callback.

    We rewrite portless localhost /callback URIs to port 3118 so the callback
    reaches Claude Code's server correctly.
    """
    parsed = urlparse(uri)
    if (
        parsed.scheme == "http"
        and parsed.hostname in ("localhost", "127.0.0.1")
        and not parsed.port
        and parsed.path == "/callback"
    ):
        new_netloc = f"{parsed.hostname}:3118"
        return urlunparse(parsed._replace(netloc=new_netloc))
    return uri


def _create_consent_html(
    client_id: str,
    redirect_uri: str,
    scopes: list[str],
    txn_id: str,
    csrf_token: str,
    client_name: str | None = None,
    server_name: str | None = None,
    server_icon_url: str | None = None,
    server_website_url: str | None = None,
    client_website_url: str | None = None,
    csp_policy: str | None = None,
) -> str:
    """Create consent HTML with Source Parts branding instead of FastMCP."""
    import html as html_module
    from urllib.parse import urlparse

    from fastmcp.utilities.ui import (
        BUTTON_STYLES,
        DETAIL_BOX_STYLES,
        DETAILS_STYLES,
        INFO_BOX_STYLES,
        REDIRECT_SECTION_STYLES,
        TOOLTIP_STYLES,
        create_logo,
        create_page,
    )

    client_display = html_module.escape(client_name or client_id)
    server_name_escaped = html_module.escape(server_name or "Source Parts")

    if server_website_url:
        website_url_escaped = html_module.escape(server_website_url)
        server_display = f'<a href="{website_url_escaped}" target="_blank" rel="noopener noreferrer" class="server-name-link">{server_name_escaped}</a>'
    else:
        server_display = server_name_escaped

    intro_box = f"""
        <div class="info-box">
            <p>The application <strong>{client_display}</strong> wants to access the MCP server <strong>{server_display}</strong>. Please ensure you recognize the callback address below.</p>
        </div>
    """

    redirect_uri_escaped = html_module.escape(redirect_uri)
    redirect_section = f"""
        <div class="redirect-section">
            <span class="label">Credentials will be sent to:</span>
            <div class="value">{redirect_uri_escaped}</div>
        </div>
    """

    detail_rows = [
        ("Application Name", html_module.escape(client_name or client_id)),
        ("Application Website", html_module.escape(client_website_url or "N/A")),
        ("Application ID", client_id),
        ("Redirect URI", redirect_uri_escaped),
        (
            "Requested Scopes",
            ", ".join(html_module.escape(s) for s in scopes) if scopes else "None",
        ),
    ]

    detail_rows_html = "\n".join(
        f"""
        <div class="detail-row">
            <div class="detail-label">{label}:</div>
            <div class="detail-value">{value}</div>
        </div>
        """
        for label, value in detail_rows
    )

    advanced_details = f"""
        <details>
            <summary>Advanced Details</summary>
            <div class="detail-box">
                {detail_rows_html}
            </div>
        </details>
    """

    form = f"""
        <form id="consentForm" method="POST" action="">
            <input type="hidden" name="txn_id" value="{txn_id}" />
            <input type="hidden" name="csrf_token" value="{csrf_token}" />
            <input type="hidden" name="submit" value="true" />
            <div class="button-group">
                <button type="submit" name="action" value="approve" class="btn-approve">Allow Access</button>
                <button type="submit" name="action" value="deny" class="btn-deny">Deny</button>
            </div>
        </form>
    """

    help_link = """
        <div class="help-link-container">
            <span class="help-link">
                Why am I seeing this?
                <span class="tooltip">
                    This server requires your consent before allowing a new
                    application to connect. This protects you from unauthorized
                    access where a malicious application could impersonate you.<br><br>
                    If you did not initiate this request, click Deny and close
                    this window.
                </span>
            </span>
        </div>
    """

    content = f"""
        <div class="container">
            {create_logo(icon_url=server_icon_url, alt_text=server_name or "Source Parts")}
            <h1>Application Access Request</h1>
            {intro_box}
            {redirect_section}
            {advanced_details}
            {form}
        </div>
        {help_link}
    """

    additional_styles = (
        INFO_BOX_STYLES
        + REDIRECT_SECTION_STYLES
        + DETAILS_STYLES
        + DETAIL_BOX_STYLES
        + BUTTON_STYLES
        + TOOLTIP_STYLES
    )

    if csp_policy is None:
        parsed_redirect = urlparse(redirect_uri)
        redirect_scheme = parsed_redirect.scheme.lower()
        form_action_schemes = ["https:", "http:"]
        if redirect_scheme and redirect_scheme not in ("http", "https"):
            form_action_schemes.append(f"{redirect_scheme}:")
        form_action_directive = " ".join(form_action_schemes)
        csp_policy = f"default-src 'none'; style-src 'unsafe-inline'; img-src https: data:; base-uri 'none'; form-action {form_action_directive}"

    return create_page(
        content=content,
        title="Application Access Request",
        additional_styles=additional_styles,
        csp_policy=csp_policy,
    )


class SourcePartsOIDCProxy(OIDCProxy):
    """OIDCProxy subclass that uses RS256 JWT signing and passes valid_scopes.

    Fixes four issues with the base OIDCProxy:
    1. OIDCProxy.__init__ does not pass valid_scopes to OAuthProxy, so DCR
       registrations with custom scopes (like "claudeai") may be rejected.
    2. OAuthProxy registers DCR clients with required_scopes (or their requested
       subset) rather than valid_scopes, causing /authorize to reject scopes
       advertised in scopes_supported (such as "offline_access") with
       "Client was not registered with scope ...".
    3. FastMCP's JWTIssuer uses HS256, but Claude.ai needs RS256 + JWKS.
    4. OAuth metadata is missing jwks_uri, which Claude.ai needs.
    """

    def __init__(
        self,
        *,
        rsa_private_key_pem: bytes,
        access_token_ttl: int = 7 * 24 * 3600,
        valid_scopes: list[str] | None = None,
        **kwargs,
    ):
        self._rsa_private_key_pem = rsa_private_key_pem
        self._access_token_ttl = access_token_ttl
        super().__init__(**kwargs)

        if valid_scopes and self.client_registration_options:
            self.client_registration_options.valid_scopes = valid_scopes
            self._default_scope_str = " ".join(
                dict.fromkeys([*(self.required_scopes or []), *valid_scopes])
            )

    def _with_valid_scopes(
        self, client_info: OAuthClientInformationFull
    ) -> OAuthClientInformationFull:
        valid_scopes = (
            self.client_registration_options.valid_scopes
            if self.client_registration_options
            else None
        )
        if valid_scopes:
            requested = client_info.scope.split() if client_info.scope else []
            merged = list(dict.fromkeys([*requested, *valid_scopes]))
            client_info.scope = " ".join(merged)
        return client_info

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        client = await super().get_client(client_id)
        if client is None:
            return None
        return self._with_valid_scopes(client)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await super().register_client(self._with_valid_scopes(client_info))

    def set_mcp_path(self, mcp_path: str | None) -> None:
        """Override to create RS256JWTIssuer instead of HS256 JWTIssuer."""
        # Call the grandparent (OAuthProvider) set_mcp_path to set _resource_url
        # without creating the HS256 JWTIssuer
        from fastmcp.server.auth.auth import OAuthProvider
        OAuthProvider.set_mcp_path(self, mcp_path)

        # Create our RS256 issuer instead
        self._jwt_issuer = RS256JWTIssuer(
            issuer=str(self.base_url),
            audience=str(self._resource_url),
            rsa_private_key_pem=self._rsa_private_key_pem,
            access_token_ttl=self._access_token_ttl,
        )
        logger.info(
            "Configured RS256 OAuth proxy for resource URL: %s", self._resource_url
        )

    def get_routes(self, mcp_path: str | None = None):
        """Override to replace the metadata route with one that includes jwks_uri."""
        from starlette.requests import Request
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        routes = super().get_routes(mcp_path)
        jwks_uri = str(self.base_url).rstrip("/") + "/.well-known/jwks.json"

        # Build the metadata dict ourselves by reading from the existing
        # provider state — this avoids trying to call a CORS-wrapped ASGI app.
        scopes = (
            self.client_registration_options.valid_scopes
            if self.client_registration_options and self.client_registration_options.valid_scopes
            else self.required_scopes
        )
        base = str(self.base_url).rstrip("/")
        metadata_dict = {
            "issuer": str(self.issuer_url) if self.issuer_url else base + "/",
            "authorization_endpoint": base + "/authorize",
            "token_endpoint": base + "/token",
            "registration_endpoint": base + "/register",
            "jwks_uri": jwks_uri,
            "scopes_supported": scopes,
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
            "revocation_endpoint": base + "/revoke",
            "revocation_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
        }

        async def metadata_handler(request: Request) -> JSONResponse:
            return JSONResponse(
                content=metadata_dict,
                headers={"Cache-Control": "public, max-age=3600"},
            )

        patched = []
        for route in routes:
            if (
                isinstance(route, Route)
                and route.path == "/.well-known/oauth-authorization-server"
            ):
                patched.append(Route(
                    path="/.well-known/oauth-authorization-server",
                    endpoint=metadata_handler,
                    methods=["GET", "OPTIONS"],
                ))
            else:
                patched.append(route)
        return patched

    async def _show_consent_page(self, request):
        """Override to use Source Parts branded consent page."""
        import secrets as secrets_module

        from fastmcp.server.server import FastMCP
        from fastmcp.utilities.ui import create_secure_html_response

        txn_id = request.query_params.get("txn_id")
        if not txn_id:
            return create_secure_html_response(
                _create_branded_error_html(
                    error_title="Invalid Request",
                    error_message="Invalid or expired transaction. Please try authenticating again.",
                ),
                status_code=400,
            )

        txn_model = await self._transaction_store.get(key=txn_id)
        if not txn_model:
            return create_secure_html_response(
                _create_branded_error_html(
                    error_title="Session Expired",
                    error_message="Invalid or expired transaction. Please try authenticating again.",
                ),
                status_code=400,
            )

        txn = txn_model.model_dump()
        client_key = self._make_client_key(txn["client_id"], txn["client_redirect_uri"])

        approved = set(self._decode_list_cookie(request, "MCP_APPROVED_CLIENTS"))
        denied = set(self._decode_list_cookie(request, "MCP_DENIED_CLIENTS"))

        if client_key in approved:
            from starlette.responses import RedirectResponse
            upstream_url = self._build_upstream_authorize_url(txn_id, txn)
            return RedirectResponse(url=upstream_url, status_code=302)

        if client_key in denied:
            from urllib.parse import urlencode

            from starlette.responses import RedirectResponse
            callback_params = {
                "error": "access_denied",
                "state": txn.get("client_state") or "",
            }
            sep = "&" if "?" in txn["client_redirect_uri"] else "?"
            return RedirectResponse(
                url=f"{txn['client_redirect_uri']}{sep}{urlencode(callback_params)}",
                status_code=302,
            )

        # Need consent: issue CSRF token and show HTML
        csrf_token = secrets_module.token_urlsafe(32)
        csrf_expires_at = time.time() + 15 * 60

        txn_model.csrf_token = csrf_token
        txn_model.csrf_expires_at = csrf_expires_at
        await self._transaction_store.put(key=txn_id, value=txn_model, ttl=15 * 60)

        txn["csrf_token"] = csrf_token
        txn["csrf_expires_at"] = csrf_expires_at

        client = await self.get_client(txn["client_id"])
        client_name = getattr(client, "client_name", None) if client else None

        fastmcp = getattr(request.app.state, "fastmcp_server", None)
        if isinstance(fastmcp, FastMCP):
            server_name = fastmcp.name
            icons = fastmcp.icons
            server_icon_url = icons[0].src if icons else None
            server_website_url = fastmcp.website_url
        else:
            server_name = None
            server_icon_url = None
            server_website_url = None

        html = _create_consent_html(
            client_id=txn["client_id"],
            redirect_uri=txn["client_redirect_uri"],
            scopes=txn.get("scopes") or [],
            txn_id=txn_id,
            csrf_token=csrf_token,
            client_name=client_name,
            server_name=server_name,
            server_icon_url=server_icon_url,
            server_website_url=server_website_url,
            csp_policy=self._consent_csp_policy,
        )
        response = create_secure_html_response(html)
        self._set_list_cookie(
            response,
            "MCP_CONSENT_STATE",
            self._encode_list_cookie([csrf_token]),
            max_age=15 * 60,
        )
        return response

    async def _submit_consent(self, request):
        """Override to return a graceful 'already authorized' response on retried POSTs.

        Claude.ai retries the consent form POST when it doesn't detect the popup
        closing after the first successful submission.  The transaction is deleted
        from the store after the IdP callback completes, so retried POSTs would
        normally get a 400.  We return a 200 close-window page instead so the
        popup closes cleanly and Claude.ai stops retrying.
        """
        from fastmcp.utilities.ui import create_secure_html_response

        form = await request.form()
        txn_id = str(form.get("txn_id", ""))

        if txn_id:
            txn_model = await self._transaction_store.get(key=txn_id)
            if not txn_model:
                # Transaction already consumed — auth completed on a previous POST.
                # Return a page that closes the popup so the client stops retrying.
                logger.info(
                    "Consent POST for already-consumed transaction %s — returning close page",
                    txn_id[:8],
                )
                return create_secure_html_response(
                    _create_branded_success_close_html(), status_code=200
                )

        # Transaction present (or txn_id missing) — delegate to base class.
        return await super()._submit_consent(request)

    async def exchange_authorization_code(self, client, authorization_code):
        """Override to extract Auth0 user identity from id_token before issuing JWT.

        Auth0 returns an id_token (when openid scope is requested) containing the
        user's sub and email. We decode it and pass the claims to RS256JWTIssuer
        via ContextVar so they're embedded in the FastMCP access token.
        """
        code_model = await self._code_store.get(key=authorization_code.code)
        if code_model and code_model.idp_tokens.get("id_token"):
            try:
                # Decode JWT payload without verification — the id_token was
                # received from Auth0 over HTTPS during the token exchange.
                parts = code_model.idp_tokens["id_token"].split(".")
                payload_b64 = parts[1] + "=="  # pad for base64
                payload = json.loads(base64.urlsafe_b64decode(payload_b64))
                _auth0_user_claims.set({
                    "sub": payload.get("sub"),
                    "email": payload.get("email"),
                })
                logger.debug(
                    "Extracted Auth0 identity from id_token: sub=%s",
                    payload.get("sub", "unknown"),
                )
            except Exception:
                logger.warning("Failed to decode Auth0 id_token, skipping user claims")

        try:
            return await super().exchange_authorization_code(client, authorization_code)
        finally:
            _auth0_user_claims.set(None)

    async def _handle_idp_callback(self, request):
        """Override to show a branded success page before redirecting to the local callback.

        The base implementation does a 302 directly to Claude Code's localhost
        callback server, which then shows a bare 'Authentication Successful' page.
        We intercept the redirect, extract the destination URL, and instead return
        a branded HTML page that JS-redirects the browser to localhost so Claude
        Code still receives the authorization code.

        Also rewrites portless localhost callback URIs to port 3118 as a workaround
        for Claude Code CIMD regression #37747: Claude Code 2.1.80+ sends
        redirect_uri=http://localhost/callback (no port) but listens on port 3118.
        We only rewrite the final destination URL here, NOT the stored
        client_redirect_uri, so the token exchange POST (which also sends the
        portless URI) continues to match.
        """
        from fastmcp.utilities.ui import create_secure_html_response
        from starlette.responses import RedirectResponse

        response = await super()._handle_idp_callback(request)

        # Only intercept successful redirects to localhost (Claude Code callback).
        # Leave error redirects (data: URLs) and non-localhost URLs unchanged.
        if isinstance(response, RedirectResponse):
            location = response.headers.get("location", "")
            # Rewrite portless localhost URIs to port 3118 (CIMD regression #37747).
            location = _rewrite_claude_code_redirect_uri(location)
            if "localhost" in location or "127.0.0.1" in location:
                logger.info("Serving branded success page before localhost callback redirect")
                return create_secure_html_response(_create_success_html(callback_url=location))
            elif location.startswith("data:"):
                logger.warning("IdP callback error — showing branded error page")
                return create_secure_html_response(
                    _create_branded_error_html(
                        error_title="Authentication Failed",
                        error_message="An error occurred during sign-in. Please close this window and try again.",
                    )
                )

        return response


def _create_success_html(callback_url: str) -> str:
    """Branded 'Authentication Successful' page that auto-redirects to the local callback.

    Claude Code runs a local HTTP server (e.g. http://localhost:3118/callback) to
    receive the OAuth authorization code.  The base OIDCProxy would do a plain 302
    to that URL, causing the browser to hit localhost and show Claude Code's bare
    "Authentication Successful" page.

    Instead we serve this branded page on mcp.source.parts, then redirect the
    browser to localhost so Claude Code still receives the code.

    JS redirect fires synchronously even for backgrounded tabs (unlike meta-refresh,
    which browsers throttle/delay for inactive tabs — causing Claude Code to time out
    waiting for the callback and leaving the terminal stuck).  Meta-refresh is kept
    as a no-JS fallback.
    """
    import html as html_module

    from fastmcp.utilities.ui import BASE_STYLES, BUTTON_STYLES

    callback_url_escaped = html_module.escape(callback_url, quote=True)
    callback_url_js = json.dumps(callback_url).replace("</", "<\\/")

    # Allow inline script for the JS redirect. The callback URL is localhost-only
    # and was received from Auth0 over HTTPS, so the XSS risk is negligible here.
    csp = (
        "default-src 'none'; "
        "script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; "
        "img-src https: data:; "
        "base-uri 'none'; "
        "form-action 'none'"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Content-Security-Policy" content="{html_module.escape(csp, quote=True)}">
    <meta http-equiv="refresh" content="1;url={callback_url_escaped}">
    <title>Authentication Successful — Source Parts</title>
    <script>window.location.replace({callback_url_js});</script>
    <style>
        {BASE_STYLES}
        {BUTTON_STYLES}
        .info-box {{
            background: #f0f9f0;
            border: 1px solid #c3e6c3;
            border-radius: 0.5rem;
            padding: 1rem 1.25rem;
            margin: 1.5rem 0;
            color: #1a4a1a;
        }}
        .info-box p {{ margin: 0.375rem 0; font-size: 0.9375rem; }}
        h1 {{ color: #2d6a2d; }}
        .btn-approve {{ text-decoration: none; display: inline-flex; align-items: center; }}
    </style>
</head>
<body>
    <div class="container">
        <img src="{html_module.escape(_SP_ICON_URL, quote=True)}" alt="Source Parts" class="logo">
        <h1>&#10003; Authentication Successful</h1>
        <div class="info-box">
            <p>You can close this tab and return to your terminal.</p>
            <p>Your credentials have been saved securely to your system keychain.</p>
        </div>
        <div class="button-group">
            <a href="{callback_url_escaped}" class="btn-approve">Return to Terminal</a>
        </div>
    </div>
</body>
</html>"""


def _create_branded_error_html(
    error_title: str,
    error_message: str,
    error_details: dict[str, str] | None = None,
) -> str:
    """Create a self-contained Source Parts branded error page."""
    import html as html_module

    from fastmcp.utilities.ui import BASE_STYLES

    title_escaped = html_module.escape(error_title)
    message_escaped = html_module.escape(error_message)

    csp = (
        "default-src 'none'; "
        "style-src 'unsafe-inline'; "
        "img-src https: data:; "
        "base-uri 'none'; "
        "form-action 'none'"
    )

    details_html = ""
    if error_details:
        rows = "\n".join(
            f"""<div class="detail-row">
                    <div class="detail-label">{html_module.escape(k)}:</div>
                    <div class="detail-value">{html_module.escape(v)}</div>
                </div>"""
            for k, v in error_details.items()
        )
        details_html = f'<div class="detail-box" style="margin-top:1rem">{rows}</div>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Content-Security-Policy" content="{html_module.escape(csp, quote=True)}">
    <title>{title_escaped} — Source Parts</title>
    <style>
        {BASE_STYLES}
        .error-box {{
            background: #fdf0f0;
            border: 1px solid #e6c3c3;
            border-radius: 0.5rem;
            padding: 1rem 1.25rem;
            margin: 1.5rem 0;
            color: #4a1a1a;
        }}
        .error-box p {{ margin: 0.375rem 0; font-size: 0.9375rem; }}
        h1 {{ color: #8b2020; }}
        .detail-box {{ background: #f8f8f8; border: 1px solid #ddd; border-radius: 0.5rem; padding: 0.75rem 1rem; }}
        .detail-row {{ display: flex; gap: 1rem; padding: 0.25rem 0; font-size: 0.875rem; }}
        .detail-label {{ font-weight: 600; min-width: 8rem; color: #555; }}
        .detail-value {{ color: #333; word-break: break-all; }}
    </style>
</head>
<body>
    <div class="container">
        <img src="{html_module.escape(_SP_ICON_URL, quote=True)}" alt="Source Parts" class="logo">
        <h1>&#10007; {title_escaped}</h1>
        <div class="error-box">
            <p>{message_escaped}</p>
        </div>
        {details_html}
    </div>
</body>
</html>"""


def _create_branded_success_close_html() -> str:
    """Branded 'Authorization complete' close-popup page for retried consent POSTs.

    Like _create_success_html but without meta-refresh — used when the popup
    needs to close itself after auth already completed on a previous POST.
    Keeps window.close() and postMessage JS so the popup dismisses cleanly.
    """
    import html as html_module

    from fastmcp.utilities.ui import BASE_STYLES, BUTTON_STYLES

    csp = (
        "default-src 'none'; "
        "style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; "
        "img-src https: data:; "
        "base-uri 'none'"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Content-Security-Policy" content="{html_module.escape(csp, quote=True)}">
    <title>Authorization Complete — Source Parts</title>
    <style>
        {BASE_STYLES}
        {BUTTON_STYLES}
        .info-box {{
            background: #f0f9f0;
            border: 1px solid #c3e6c3;
            border-radius: 0.5rem;
            padding: 1rem 1.25rem;
            margin: 1.5rem 0;
            color: #1a4a1a;
        }}
        .info-box p {{ margin: 0.375rem 0; font-size: 0.9375rem; }}
        h1 {{ color: #2d6a2d; }}
    </style>
</head>
<body>
    <div class="container">
        <img src="{html_module.escape(_SP_ICON_URL, quote=True)}" alt="Source Parts" class="logo">
        <h1>&#10003; Authorization Complete</h1>
        <div class="info-box">
            <p>You can close this window and return to your terminal.</p>
        </div>
    </div>
    <script>
        try {{ window.close(); }} catch(e) {{}}
        try {{ window.opener && window.opener.postMessage('mcp-auth-complete', '*'); }} catch(e) {{}}
    </script>
</body>
</html>"""

