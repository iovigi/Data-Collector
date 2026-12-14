"""Standards-compliant OAuth 2.1 provider & verifier (PKCE S256, RS256 JWKS, refresh rotation)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKClient
from pymongo.database import Database

from data_collector.config import Settings
from data_collector.domain.exceptions import AuthenticationError, BadRequestError, ValidationError
from data_collector.domain.identities import Actor, PrincipalType, Scope
from data_collector.infrastructure.crypto import hash_token

# Scopes an OAuth (MCP) client can be granted. Workspace administration, audit and
# permanent collection deletion use separate management paths.
MCP_OAUTH_SCOPES: list[str] = [
    "workspace:read",
    "collection:read",
    "collection:manage",
    "sources:manage",
    "indexes:read",
    "indexes:manage",
    "records:read",
    "records:write",
    "records:delete",
    "jobs:read",
    "jobs:create",
    "export:read",
]
SUPPORTED_OAUTH_SCOPES: frozenset[str] = frozenset(MCP_OAUTH_SCOPES)
CHATGPT_CONNECTOR_CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
DEFAULT_CLIENT_SCOPES: list[str] = ["workspace:read", "collection:read", "records:read"]
WRITE_OAUTH_SCOPES: frozenset[str] = frozenset(
    {
        "records:write", "records:delete", "jobs:create", "sources:manage",
        "collection:manage", "workspace:manage", "indexes:manage",
    }
)
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
GRANT_LAST_USED_THROTTLE = timedelta(seconds=60)


def normalize_resource(value: str) -> str:
    """Compare resource indicators without a trailing slash (".../mcp" == ".../mcp/")."""
    return value.strip().rstrip("/")


def is_chatgpt_callback(uri: str) -> bool:
    return uri == CHATGPT_CONNECTOR_CALLBACK or bool(
        re.fullmatch(r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,256}", uri)
    )


def redirect_uri_matches(registered: str, requested: str) -> bool:
    """Exact match, except loopback http redirects may use any port (RFC 8252 section 7.3)."""
    if registered == requested:
        return True
    a, b = urlparse(registered), urlparse(requested)
    return (
        a.scheme == b.scheme == "http"
        and a.hostname in LOOPBACK_HOSTS
        and a.hostname == b.hostname
        and a.path == b.path
        and a.query == b.query
    )


def _b64url_uint(val: int) -> str:
    raw = val.to_bytes((val.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """Verify RFC 7636 PKCE S256 challenge."""
    if not code_verifier or len(code_verifier) < 43 or len(code_verifier) > 128:
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return secrets.compare_digest(computed, code_challenge)


def validate_redirect_uri(uri: str, *, allow_localhost_dev: bool = True) -> str:
    """Validate OAuth redirect URI (strict scheme, no fragments/wildcards/userinfo)."""
    if not uri or "*" in uri or "#" in uri or any(ord(c) > 127 for c in uri):
        raise ValidationError("Invalid redirect_uri syntax")
    parsed = urlparse(uri)
    if parsed.username or parsed.password:
        raise ValidationError("redirect_uri must not contain userinfo")
    if parsed.scheme == "https" and parsed.netloc and parsed.hostname:
        return uri
    # Native clients (Claude Code, Claude Desktop, CLI tools) receive the code on a
    # loopback listener; RFC 8252 requires allowing http for loopback in every env.
    if parsed.scheme == "http" and parsed.hostname in LOOPBACK_HOSTS:
        return uri
    del allow_localhost_dev  # kept for call-site compatibility
    raise ValidationError("redirect_uri must use https (or http on a loopback address)")


def parse_and_validate_scopes(raw_scope: str) -> list[str]:
    """Parse space-delimited scope string and reject any unknown scope."""
    # Unknown scopes (e.g. "openid", "offline_access", "profile" sent by generic clients)
    # are ignored rather than failing the whole request (RFC 6749 section 3.3).
    scopes = [s for s in dict.fromkeys(raw_scope.split()) if s in SUPPORTED_OAUTH_SCOPES]
    return scopes or list(DEFAULT_CLIENT_SCOPES)


class OAuthService:
    """Builtin OAuth 2.1 provider and RS256/JWKS token verifier."""

    def __init__(
        self, settings: Settings, db: Database[Any], *,
        local_write_policy: Callable[[], bool] | None = None,
    ) -> None:
        self._settings = settings
        self._local_write_policy = local_write_policy
        self._db = db
        self._clients = db.oauth_clients
        self._codes = db.oauth_codes
        self._refresh_tokens = db.oauth_refresh_tokens
        self._revoked = db.oauth_revoked_jtis
        self._grants = db.oauth_grants
        self._jwk_client: PyJWKClient | None = None

        self._private_key: rsa.RSAPrivateKey | None = None
        self._public_key: rsa.RSAPublicKey | None = None
        self._kid: str | None = None

        if settings.oauth_mode == "external":
            if settings.oauth_jwks_url:
                self._jwk_client = PyJWKClient(settings.oauth_jwks_url)
        else:
            if settings.oauth_rsa_private_key_pem.strip():
                self._private_key = self._load_signing_key(settings.oauth_rsa_private_key_pem)
            elif settings.app_env == "production":
                raise ValueError(
                    "OAUTH_RSA_PRIVATE_KEY_PEM is required in production when OAUTH_MODE=builtin"
                )
            else:
                self._private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

            self._public_key = self._private_key.public_key()
            pub_pem = self._public_key.public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            self._kid = hashlib.sha256(pub_pem).hexdigest()[:16]

    @staticmethod
    def _load_signing_key(pem_str: str) -> rsa.RSAPrivateKey:
        pem_bytes = pem_str.replace("\\n", "\n").encode("utf-8")
        key = serialization.load_pem_private_key(pem_bytes, password=None)
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
            raise ValueError("OAUTH_RSA_PRIVATE_KEY_PEM must be an RSA key >= 2048 bits")
        return key

    def jwks(self) -> dict[str, Any]:
        """Return RFC 7517 JWKS containing the active RS256 public key."""
        if self._public_key is None or self._kid is None:
            return {"keys": []}
        numbers = self._public_key.public_numbers()
        return {
            "keys": [
                {
                    "kty": "RSA",
                    "use": "sig",
                    "alg": "RS256",
                    "kid": self._kid,
                    "n": _b64url_uint(numbers.n),
                    "e": _b64url_uint(numbers.e),
                }
            ]
        }

    def register_client(
        self,
        *,
        client_name: str,
        redirect_uris: list[str],
        scope: str | None = None,
    ) -> dict[str, Any]:
        """RFC 7591 Dynamic Client Registration (public PKCE clients).

        Without an explicit `scope` the client may later request any MCP scope; what it
        actually gets is decided on the consent screen, by the user's role and by
        MCP_ALLOW_WRITES.
        """
        if not redirect_uris:
            raise ValidationError("At least one redirect_uri is required")
        allow_local = self._settings.app_env != "production"
        validated_uris = [
            validate_redirect_uri(u, allow_localhost_dev=allow_local) for u in redirect_uris
        ]
        allowed_scopes = parse_and_validate_scopes(scope) if scope else list(MCP_OAUTH_SCOPES)
        client_id = f"dc_oauth_{secrets.token_hex(12)}"
        doc = {
            "client_id": client_id,
            "client_name": client_name[:120],
            "redirect_uris": validated_uris,
            "allowed_scopes": allowed_scopes,
            "token_endpoint_auth_method": "none",
            "created_at": datetime.now(UTC),
        }
        self._clients.insert_one(doc)
        return {
            "client_id": client_id,
            "client_name": doc["client_name"],
            "redirect_uris": validated_uris,
            "scope": " ".join(allowed_scopes),
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        return self._clients.find_one({"client_id": client_id})

    def writes_enabled(self) -> bool:
        if self._settings.oauth_mode == "builtin" and self._local_write_policy is not None:
            return self._local_write_policy()
        return self._settings.mcp_allow_writes

    def validate_authorize_request(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        raw_scope: str,
        code_challenge: str,
        code_challenge_method: str,
        resource: str | None = None,
        chatgpt_consent: bool = False,
    ) -> tuple[dict[str, Any], list[str], str]:
        """Validate authorize request parameters and enforce client scope boundaries."""
        client = self.get_client(client_id)
        if client is None:
            raise BadRequestError("Unknown client_id")
        if not any(redirect_uri_matches(r, redirect_uri) for r in client.get("redirect_uris", [])):
            raise BadRequestError("redirect_uri is not registered for this client")
        if code_challenge_method != "S256" or not code_challenge:
            raise BadRequestError("PKCE code_challenge_method=S256 is required")

        if resource and normalize_resource(resource) != normalize_resource(
            self._settings.mcp_public_url
        ):
            raise BadRequestError("Requested resource does not match this MCP server")
        # Tokens always carry the canonical MCP_PUBLIC_URL as audience.
        target_resource = self._settings.mcp_public_url

        requested = parse_and_validate_scopes(raw_scope)
        client_allowed = set(client.get("allowed_scopes") or DEFAULT_CLIENT_SCOPES)
        if chatgpt_consent and is_chatgpt_callback(redirect_uri):
            # The known ChatGPT callback can receive a broader grant only after signed,
            # workspace-bound interactive consent. Routine authorization retains DCR caps.
            client_allowed = set(MCP_OAUTH_SCOPES)
        escalated = [s for s in requested if s not in client_allowed]
        if escalated:
            raise BadRequestError(
                f"Requested scope(s) exceed client registration: {' '.join(escalated)}"
            )
        return client, requested, target_resource

    def create_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        user_id: str,
        email: str,
        scopes: list[str],
        code_challenge: str,
        code_challenge_method: str,
        resource: str | None = None,
        workspace_id: str | None = None,
        chatgpt_consent: bool = False,
    ) -> str:
        """Issue a single-use authorization code bound to client, PKCE, resource, and scopes.

        `workspace_id` (chosen on the consent screen) restricts every token of the grant
        to that one workspace.
        """
        _, validated_scopes, target_resource = self.validate_authorize_request(
            client_id=client_id,
            redirect_uri=redirect_uri,
            raw_scope=" ".join(scopes),
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            resource=resource,
            chatgpt_consent=chatgpt_consent and bool(workspace_id),
        )
        code = secrets.token_urlsafe(32)
        self._codes.insert_one(
            {
                "code_hash": hash_token(code),
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "user_id": user_id,
                "email": email,
                "scopes": validated_scopes,
                "code_challenge": code_challenge,
                "resource": target_resource,
                "workspace_id": workspace_id,
                "used": False,
                "expires_at": datetime.now(UTC) + timedelta(minutes=5),
            }
        )
        return code

    def exchange_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> dict[str, Any]:
        """Validate client/redirect/PKCE before atomically consuming the authorization code."""
        code_hash = hash_token(code)
        doc = self._codes.find_one({"code_hash": code_hash})
        if doc is None or doc.get("used"):
            raise AuthenticationError("Invalid or already-used authorization code")
        if doc["client_id"] != client_id or doc["redirect_uri"] != redirect_uri:
            raise AuthenticationError("Client or redirect_uri mismatch")
        exp = doc["expires_at"]
        if isinstance(exp, datetime):
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp < datetime.now(UTC):
                raise AuthenticationError("Authorization code expired")
        if not verify_pkce_s256(code_verifier, doc["code_challenge"]):
            raise AuthenticationError("Invalid PKCE code_verifier")

        # Atomic compare-and-consume only after caller proved client + PKCE possession
        consumed = self._codes.find_one_and_update(
            {"_id": doc["_id"], "used": False},
            {"$set": {"used": True}},
        )
        if consumed is None:
            raise AuthenticationError("Authorization code already redeemed")

        family_id = secrets.token_hex(12)
        client = self.get_client(client_id) or {}
        now = datetime.now(UTC)
        self._grants.insert_one(
            {
                "family_id": family_id,
                "user_id": doc["user_id"],
                "email": doc["email"],
                "client_id": client_id,
                "client_name": client.get("client_name", client_id),
                "workspace_id": doc.get("workspace_id"),
                "scopes": doc["scopes"],
                "created_at": now,
                "last_used_at": None,
                "revoked_at": None,
            }
        )
        return self._mint_oauth_tokens(
            user_id=doc["user_id"],
            email=doc["email"],
            client_id=client_id,
            scopes=doc["scopes"],
            resource=doc["resource"],
            family_id=family_id,
            workspace_id=doc.get("workspace_id"),
        )

    def exchange_refresh_token(
        self,
        *,
        refresh_token: str,
        client_id: str,
        raw_scope: str | None = None,
    ) -> dict[str, Any]:
        """Atomically rotate OAuth refresh token with replay revocation and scope checks."""
        tok_hash = hash_token(refresh_token)
        rec = self._refresh_tokens.find_one_and_update(
            {"token_hash": tok_hash, "revoked_at": None},
            {"$set": {"revoked_at": datetime.now(UTC)}},
        )
        if rec is None:
            existing = self._refresh_tokens.find_one({"token_hash": tok_hash})
            if existing is not None and existing.get("revoked_at") is not None:
                self._refresh_tokens.update_many(
                    {"family_id": existing["family_id"]},
                    {"$set": {"revoked_at": datetime.now(UTC)}},
                )
                raise AuthenticationError("Refresh token reused; OAuth session revoked")
            raise AuthenticationError("Invalid refresh token")

        if rec["client_id"] != client_id:
            raise AuthenticationError("Refresh token does not belong to client_id")
        grant = self._grants.find_one({"family_id": rec["family_id"]})
        if grant is not None and grant.get("revoked_at") is not None:
            raise AuthenticationError("This connection was revoked")

        exp = rec["expires_at"]
        if isinstance(exp, datetime):
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp < datetime.now(UTC):
                raise AuthenticationError("Refresh token expired")

        user = self._db.users.find_one({"_id": rec["user_id"]})
        if user is not None and user.get("status") != "active":
            raise AuthenticationError("User account is disabled")

        granted_scopes: list[str] = list(rec["scopes"])
        if raw_scope:
            requested = parse_and_validate_scopes(raw_scope)
            if not set(requested).issubset(set(granted_scopes)):
                raise BadRequestError("Requested refresh scope exceeds original grant")
            granted_scopes = requested

        return self._mint_oauth_tokens(
            user_id=rec["user_id"],
            email=rec["email"],
            client_id=client_id,
            scopes=granted_scopes,
            resource=rec["resource"],
            family_id=rec["family_id"],
            workspace_id=rec.get("workspace_id"),
        )

    def _mint_oauth_tokens(
        self,
        *,
        user_id: str,
        email: str,
        client_id: str,
        scopes: list[str],
        resource: str,
        family_id: str,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        if self._private_key is None or self._kid is None:
            raise AuthenticationError("Local OAuth signing key is not available")
        now = datetime.now(UTC)
        jti = secrets.token_hex(12)
        issuer = self._settings.auth_issuer.rstrip("/")
        payload = {
            "sub": user_id,
            "email": email,
            "client_id": client_id,
            "iss": issuer,
            "aud": resource,
            "iat": int(now.timestamp()),
            "nbf": int(now.timestamp()),
            "exp": int(
                (now + timedelta(seconds=self._settings.access_token_ttl_seconds)).timestamp()
            ),
            "jti": jti,
            "scope": " ".join(scopes),
            "scopes": scopes,
            "fam": family_id,
        }
        if workspace_id:
            payload["wid"] = workspace_id
        access_token = jwt.encode(
            payload,
            self._private_key,
            algorithm="RS256",
            headers={"kid": self._kid},
        )
        raw_refresh = secrets.token_urlsafe(48)
        self._refresh_tokens.insert_one(
            {
                "token_hash": hash_token(raw_refresh),
                "family_id": family_id,
                "client_id": client_id,
                "user_id": user_id,
                "email": email,
                "scopes": scopes,
                "resource": resource,
                "workspace_id": workspace_id,
                "revoked_at": None,
                "expires_at": now + timedelta(seconds=self._settings.refresh_token_ttl_seconds),
                "created_at": now,
            }
        )
        return {
            "access_token": access_token,
            "refresh_token": raw_refresh,
            "token_type": "Bearer",
            "expires_in": self._settings.access_token_ttl_seconds,
            "scope": " ".join(scopes),
        }

    def revoke_token(self, token: str, *, client_id: str) -> None:
        """RFC 7009 revocation bound to verified signature or hashed refresh token + client_id."""
        if not client_id:
            raise BadRequestError("client_id is required for revocation")

        # 1. Try revoking as OAuth refresh token owned by client_id
        tok_hash = hash_token(token)
        rt = self._refresh_tokens.find_one({"token_hash": tok_hash, "client_id": client_id})
        if rt is not None:
            self._refresh_tokens.update_many(
                {"family_id": rt["family_id"]},
                {"$set": {"revoked_at": datetime.now(UTC)}},
            )
            return

        # 2. Otherwise verify access token signature cryptographically before trusting jti
        if self._public_key is None:
            return
        try:
            payload = jwt.decode(
                token,
                self._public_key,
                algorithms=["RS256"],
                issuer=self._settings.auth_issuer.rstrip("/"),
                audience=self._settings.mcp_public_url,
            )
        except jwt.PyJWTError:
            return  # RFC 7009: invalid/unknown token returns 200 without leaking state

        if not hmac.compare_digest(str(payload.get("client_id", "")), client_id):
            return
        jti = payload.get("jti")
        if isinstance(jti, str) and jti:
            self._revoked.update_one(
                {"jti": jti},
                {"$set": {"revoked_at": datetime.now(UTC)}},
                upsert=True,
            )

    def verify_bearer_token(self, token: str, *, is_mcp: bool = True) -> Actor:
        """Verify RS256/ES256 OAuth access token bound strictly to MCP_PUBLIC_URL."""
        issuer = self._settings.auth_issuer.rstrip("/")
        audience = self._settings.mcp_public_url
        try:
            if self._settings.oauth_mode == "external":
                if self._jwk_client is None:
                    raise AuthenticationError("External JWKS URL is not configured")
                signing_key = self._jwk_client.get_signing_key_from_jwt(token)
                payload = jwt.decode(
                    token,
                    signing_key.key,
                    algorithms=["RS256", "ES256"],
                    issuer=issuer,
                    audience=audience,
                )
            else:
                if self._public_key is None:
                    raise AuthenticationError("Builtin OAuth public key is not available")
                payload = jwt.decode(
                    token,
                    self._public_key,
                    algorithms=["RS256"],
                    issuer=issuer,
                    audience=audience,
                )
        except jwt.PyJWTError as exc:
            raise AuthenticationError("Invalid, expired, or wrong-audience OAuth token") from exc

        jti = payload.get("jti")
        if isinstance(jti, str) and self._revoked.find_one({"jti": jti}) is not None:
            raise AuthenticationError("OAuth token has been revoked")

        sub = payload.get("sub")
        if not isinstance(sub, str) or not sub:
            raise AuthenticationError("OAuth token missing subject")

        fam = payload.get("fam")
        if isinstance(fam, str) and fam:
            grant = self._grants.find_one({"family_id": fam}, {"revoked_at": 1})
            if grant is not None and grant.get("revoked_at") is not None:
                raise AuthenticationError("This connection was revoked")
            now = datetime.now(UTC)
            self._grants.update_one(
                {
                    "family_id": fam,
                    "$or": [
                        {"last_used_at": None},
                        {"last_used_at": {"$lt": now - GRANT_LAST_USED_THROTTLE}},
                    ],
                },
                {"$set": {"last_used_at": now}},
            )
        wid = payload.get("wid")

        raw_scopes = payload.get("scopes")
        if not isinstance(raw_scopes, list):
            scope_str = str(payload.get("scope", ""))
            raw_scopes = [s for s in scope_str.split() if s]

        parsed_scopes: set[Scope] = set()
        for s in raw_scopes:
            with contextlib.suppress(ValueError):
                parsed_scopes.add(Scope(s))

        return Actor(
            principal_id=sub,
            principal_type=PrincipalType.OAUTH_CLIENT,
            email=payload.get("email"),
            scopes=frozenset(parsed_scopes),
            client_id=payload.get("client_id"),
            workspace_id=wid if isinstance(wid, str) and wid else None,
            is_mcp=is_mcp,
            mcp_allow_writes=bool(parsed_scopes & WRITE_OAUTH_SCOPES)
            and self.writes_enabled()
            and (
                self._settings.oauth_mode != "builtin" or bool(wid)
                or self._settings.mcp_allow_writes
            ),
            credential="oauth",
            token_id=jti if isinstance(jti, str) else None,
            grant_id=fam if isinstance(fam, str) else None,
            expires_at=int(payload["exp"]) if "exp" in payload else None,
        )

    # ── connected clients (grants) ────────────────────────────────────────────
    def list_grants(self, *, workspace_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
        """Active grants bound to a workspace (optionally only one user's)."""
        query: dict[str, Any] = {"workspace_id": workspace_id, "revoked_at": None}
        if user_id is not None:
            query["user_id"] = user_id
        out = []
        for g in self._grants.find(query).sort("created_at", -1).limit(200):
            out.append(
                {
                    "id": g["family_id"],
                    "client_id": g.get("client_id"),
                    "client_name": g.get("client_name"),
                    "user_id": g.get("user_id"),
                    "email": g.get("email"),
                    "scopes": g.get("scopes", []),
                    "created_at": g.get("created_at"),
                    "last_used_at": g.get("last_used_at"),
                }
            )
        return out

    def get_grant(self, family_id: str) -> dict[str, Any] | None:
        return self._grants.find_one({"family_id": family_id})

    def revoke_grant(self, family_id: str) -> None:
        now = datetime.now(UTC)
        self._grants.update_one({"family_id": family_id}, {"$set": {"revoked_at": now}})
        self._refresh_tokens.update_many({"family_id": family_id}, {"$set": {"revoked_at": now}})

    def mint_probe_token(self, *, user_id: str, email: str, workspace_id: str) -> str:
        """60-second read-only access token for the admin "Test connection" probe.

        No refresh token and no grant record; it can only list tools / read.
        """
        if self._private_key is None or self._kid is None:
            raise AuthenticationError("Local OAuth signing key is not available")
        now = datetime.now(UTC)
        payload = {
            "sub": user_id,
            "email": email,
            "client_id": "dc-connection-check",
            "iss": self._settings.auth_issuer.rstrip("/"),
            "aud": self._settings.mcp_public_url,
            "iat": int(now.timestamp()),
            "nbf": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=60)).timestamp()),
            "jti": secrets.token_hex(12),
            "scope": " ".join(DEFAULT_CLIENT_SCOPES),
            "scopes": list(DEFAULT_CLIENT_SCOPES),
            "wid": workspace_id,
        }
        return jwt.encode(payload, self._private_key, algorithm="RS256", headers={"kid": self._kid})
