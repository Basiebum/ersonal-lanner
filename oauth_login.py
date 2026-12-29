"""Small OAuth login, so Claude can sign in to the training connector.

There is one user and one password: CONNECTOR_KEY. Codes and tokens are signed
with a key derived from it, so nothing needs to be stored and logins survive
restarts. Changing CONNECTOR_KEY signs everyone out.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
from urllib.parse import urlencode

from flask import Blueprint, jsonify, make_response, redirect, render_template, request

bp = Blueprint("oauth_login", __name__)

MIN_KEY_LENGTH = 32
CODE_SECONDS = 120
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 90 * 24 * 3600

# Codes are only ever sent to Claude, whatever client asks for them.
REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)

used_codes = {}


def connector_key():
    """The configured key, or None if it is missing or too short."""
    key = os.environ.get("CONNECTOR_KEY", "").strip()
    return key if len(key) >= MIN_KEY_LENGTH else None


def is_connector_key(value):
    key = connector_key()
    return key is not None and hmac.compare_digest(value.strip().encode(), key.encode())


def base_url():
    # Render ends TLS in front of the app, so the scheme seen here is http.
    return "https://" + request.host.lower()


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def signature(body):
    secret = hmac.new(connector_key().encode(), b"wigbo-oauth-v1", hashlib.sha256).digest()
    return b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())


def issue(kind, seconds, **claims):
    claims.update(kind=kind, exp=int(time.time()) + seconds, aud=base_url(),
                  jti=b64(os.urandom(12)))
    body = b64(json.dumps(claims).encode())
    return f"{body}.{signature(body)}"


def verify(kind, token):
    """The claims of a valid token of this kind, otherwise None."""
    if connector_key() is None:
        return None
    body, _, sig = token.partition(".")
    if not hmac.compare_digest(sig.encode(), signature(body).encode()):
        return None
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    if claims["kind"] != kind or claims["exp"] < time.time() or claims["aud"] != base_url():
        return None
    return claims


def authorized():
    """Accept a token from the login below, or CONNECTOR_KEY itself."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return False
    token = token.strip()
    return is_connector_key(token) or verify("access", token) is not None


def unauthorized():
    url = base_url() + "/.well-known/oauth-protected-resource/mcp"
    return (
        jsonify(error="unauthorized"), 401,
        {"WWW-Authenticate": f'Bearer resource_metadata="{url}"'},
    )


@bp.get("/.well-known/oauth-protected-resource")
@bp.get("/.well-known/oauth-protected-resource/mcp")
def resource_metadata():
    return jsonify(
        resource=base_url() + "/mcp",
        authorization_servers=[base_url()],
        bearer_methods_supported=["header"],
    )


@bp.get("/.well-known/oauth-authorization-server")
def server_metadata():
    base = base_url()
    return jsonify(
        issuer=base,
        authorization_endpoint=base + "/oauth/authorize",
        token_endpoint=base + "/oauth/token",
        registration_endpoint=base + "/oauth/register",
        response_types_supported=["code"],
        grant_types_supported=["authorization_code", "refresh_token"],
        code_challenge_methods_supported=["S256"],
        token_endpoint_auth_methods_supported=["none"],
        client_id_metadata_document_supported=True,
        authorization_response_iss_parameter_supported=True,
    )


@bp.post("/oauth/register")
def register():
    # Any client may register: the fixed redirect list is what protects codes.
    body = request.get_json(silent=True)
    uris = body.get("redirect_uris") if isinstance(body, dict) else None
    if not isinstance(uris, list) or not uris or any(u not in REDIRECT_URIS for u in uris):
        return jsonify(error="invalid_redirect_uri"), 400
    return jsonify(
        client_id="client-" + b64(os.urandom(12)),
        client_id_issued_at=int(time.time()),
        redirect_uris=uris,
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
    ), 201


def page(status=200, **context):
    response = make_response(render_template("connect.html", **context), status)
    response.headers.update({
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy":
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
    })
    return response


@bp.route("/oauth/authorize", methods=["GET", "POST"])
def authorize():
    args = request.args
    redirect_uri = args.get("redirect_uri", "")
    challenge = args.get("code_challenge", "")
    client_id = args.get("client_id", "")
    resource = args.get("resource", base_url() + "/mcp").rstrip("/").lower()

    problem = None
    if redirect_uri not in REDIRECT_URIS:
        problem = "This login only works for Claude."
    elif args.get("response_type") != "code" or not client_id:
        problem = "Claude sent an incomplete login request."
    elif args.get("code_challenge_method") != "S256" or not re.fullmatch(r"[\w-]{43}", challenge, re.A):
        problem = "Claude sent a login request without PKCE."
    elif resource != base_url() + "/mcp":
        problem = f"The connector URL in Claude must be {base_url()}/mcp"
    elif connector_key() is None:
        problem = (f"CONNECTOR_KEY is missing on the server, or shorter than "
                   f"{MIN_KEY_LENGTH} characters. Set it in Render under Environment.")
    if problem:
        return page(400, problem=problem)

    if request.method == "GET":
        return page()
    if not is_connector_key(request.form.get("key", "")):
        return page(401, error="That key doesn't match CONNECTOR_KEY in Render.")

    answer = {"code": issue("code", CODE_SECONDS, client=client_id,
                            redirect=redirect_uri, challenge=challenge),
              "iss": base_url()}
    if "state" in args:
        answer["state"] = args["state"]
    response = redirect(f"{redirect_uri}?{urlencode(answer)}", 303)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def token_error(code):
    return jsonify(error=code), 400, {"Cache-Control": "no-store"}


@bp.post("/oauth/token")
def token():
    form = request.form
    grant = form.get("grant_type")

    if grant == "authorization_code":
        claims = verify("code", form.get("code", ""))
        proof = b64(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
        if (
            claims is None
            or claims["client"] != form.get("client_id")
            or claims["redirect"] != form.get("redirect_uri")
            or not hmac.compare_digest(claims["challenge"], proof)
        ):
            return token_error("invalid_grant")
        now = time.time()
        for jti in [j for j, exp in used_codes.items() if exp < now]:
            del used_codes[jti]
        if claims["jti"] in used_codes:
            return token_error("invalid_grant")
        used_codes[claims["jti"]] = claims["exp"]
    elif grant == "refresh_token":
        claims = verify("refresh", form.get("refresh_token", ""))
        if claims is None or claims["client"] != form.get("client_id"):
            return token_error("invalid_grant")
    else:
        return token_error("unsupported_grant_type")

    return jsonify(
        access_token=issue("access", ACCESS_SECONDS, client=claims["client"]),
        token_type="Bearer",
        expires_in=ACCESS_SECONDS,
        refresh_token=issue("refresh", REFRESH_SECONDS, client=claims["client"]),
    ), 200, {"Cache-Control": "no-store"}
