"""Keycloak OpenID Connect discovery, JWKS caching, and JWT verification.

Implements strict OIDC/JWT validation using PyJWT and ``cryptography``:
- OIDC discovery with issuer verification and bounded HTTP timeouts.
- Thread/async-safe JWKS caching with bounded TTL, single-flight refresh,
  unknown-``kid`` rotation lookup, and refresh rate limiting.
- Strict asymmetric-only algorithm allowlist (disallowing ``none`` and HMAC).
- Explicit issuer, audience, expiration, not-before, issued-at, subject,
  key ID, token type (rejecting ID tokens used as access tokens), and ``azp``
  verification.
- Least-privilege Keycloak role mapping ignoring unknown roles and groups.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import anyio
import httpx
import jwt
from jwt import InvalidTokenError, PyJWK

from backend.app.approval.exceptions import IdentityVerificationError
from backend.app.approval.models import ApprovalRole

_DISALLOWED_ALGORITHMS = frozenset({"none", "hs256", "hs384", "hs512"})
logger = logging.getLogger(__name__)

# Explicit, least-privilege Keycloak role -> AgentForge ApprovalRole mapping.
# Unknown roles or arbitrary group claims are silently ignored (no privileges).
KEYCLOAK_ROLE_MAPPING: dict[str, ApprovalRole] = {
    "user": ApprovalRole.REQUESTER,
    "requester": ApprovalRole.REQUESTER,
    "reviewer": ApprovalRole.REVIEWER,
    "approver": ApprovalRole.APPROVER,
    "operator": ApprovalRole.RELEASE_OPERATOR,
    "release_operator": ApprovalRole.RELEASE_OPERATOR,
    "administrator": ApprovalRole.ADMIN,
    "admin": ApprovalRole.ADMIN,
}


@dataclass(frozen=True)
class OidcMetadata:
    """Validated OIDC provider discovery metadata."""

    issuer: str
    jwks_uri: str
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    end_session_endpoint: str | None = None


@dataclass(frozen=True)
class VerifiedAccessTokenClaims:
    """Validated claims extracted from a Keycloak JWT access token."""

    issuer: str
    subject: str
    audience: list[str]
    username: str
    display_name: str
    email: str | None
    email_verified: bool
    roles: list[ApprovalRole]
    raw_roles: list[str]
    azp: str | None
    token_id: str | None


def map_keycloak_roles(claims: dict[str, Any]) -> tuple[list[ApprovalRole], list[str]]:
    """Map Keycloak role claims strictly to AgentForge ``ApprovalRole`` values.

    Only ``realm_access.roles`` is inspected by default; ``groups`` claims are
    never trusted for privilege escalation, and unknown role strings grant zero
    permissions.
    """
    realm_access = claims.get("realm_access")
    raw_roles: list[str] = []
    if isinstance(realm_access, dict):
        roles_obj = realm_access.get("roles")
        if isinstance(roles_obj, list):
            raw_roles = [str(r).strip() for r in roles_obj if isinstance(r, str)]

    mapped: list[ApprovalRole] = []
    seen: set[ApprovalRole] = set()
    for role_name in raw_roles:
        mapped_role = KEYCLOAK_ROLE_MAPPING.get(role_name.lower())
        if mapped_role is not None and mapped_role not in seen:
            mapped.append(mapped_role)
            seen.add(mapped_role)
    return mapped, raw_roles


def validate_endpoint_url(
    url: str,
    *,
    require_https: bool,
    label: str,
) -> str:
    """Validate OIDC endpoint URL scheme before outbound network requests."""
    cleaned = url.strip()
    if not cleaned:
        raise IdentityVerificationError(f"Missing required {label} URL.")
    lower = cleaned.lower()
    if require_https and not lower.startswith("https://"):
        raise IdentityVerificationError(
            f"Insecure {label} scheme rejected; HTTPS is required."
        )
    if not (lower.startswith("https://") or lower.startswith("http://")):
        raise IdentityVerificationError(f"Unsupported {label} URL scheme.")
    return cleaned


class KeycloakOidcClient:
    """Async Keycloak OIDC discovery, JWKS cache, and JWT validator."""

    def __init__(
        self,
        *,
        issuer_url: str,
        audience: str,
        discovery_url: str | None = None,
        jwks_uri: str | None = None,
        allowed_algorithms: list[str] | None = None,
        allowed_azp: list[str] | None = None,
        jwks_cache_ttl_seconds: int = 300,
        jwks_refresh_min_interval_seconds: int = 15,
        http_timeout_seconds: float = 5.0,
        clock_skew_seconds: int = 30,
        require_https: bool = True,
        require_email_verified: bool = True,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._require_https = require_https
        self._issuer_url = validate_endpoint_url(
            issuer_url, require_https=require_https, label="OIDC issuer"
        ).rstrip("/")
        self._audience = audience.strip()
        if not self._audience:
            raise IdentityVerificationError("OIDC audience must be non-empty.")

        self._discovery_url = (
            validate_endpoint_url(
                discovery_url, require_https=require_https, label="OIDC discovery"
            )
            if discovery_url
            else f"{self._issuer_url}/.well-known/openid-configuration"
        )
        self._explicit_jwks_uri = (
            validate_endpoint_url(
                jwks_uri, require_https=require_https, label="OIDC JWKS"
            )
            if jwks_uri
            else None
        )

        algs = [a.strip() for a in (allowed_algorithms or ["RS256", "PS256", "ES256"])]
        if not algs or any(a.lower() in _DISALLOWED_ALGORITHMS for a in algs):
            raise IdentityVerificationError(
                "Allowed JWT algorithms must exclude 'none' and symmetric HMAC."
            )
        self._allowed_algorithms = algs
        self._allowed_azp = {a.strip() for a in (allowed_azp or []) if a and a.strip()}
        self._jwks_cache_ttl = max(30, int(jwks_cache_ttl_seconds))
        self._refresh_min_interval = max(1, int(jwks_refresh_min_interval_seconds))
        self._http_timeout = float(http_timeout_seconds)
        self._clock_skew = max(0, int(clock_skew_seconds))
        self._require_email_verified = require_email_verified
        self._external_http_client = http_client

        self._lock = anyio.Lock()
        self._metadata: OidcMetadata | None = None
        self._metadata_fetched_at: float = 0.0
        self._jwks_by_kid: dict[str, PyJWK] = {}
        self._jwks_fetched_at: float = 0.0
        self._last_refresh_attempt_at: float = 0.0

    def _get_lock(self) -> anyio.Lock:
        return self._lock

    @property
    def issuer_url(self) -> str:
        return self._issuer_url

    async def _http_get_json(self, url: str) -> dict[str, Any]:
        """Fetch JSON document with bounded timeout and strict status checking."""
        try:
            if self._external_http_client is not None:
                resp = await self._external_http_client.get(
                    url, timeout=self._http_timeout
                )
            else:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(self._http_timeout),
                    follow_redirects=False,
                ) as client:
                    resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            raise IdentityVerificationError(
                "OIDC provider metadata or JWKS endpoint unavailable."
            ) from exc

        if not isinstance(data, dict):
            raise IdentityVerificationError("OIDC endpoint returned malformed JSON.")
        return data

    async def _http_post_form(
        self, url: str, form_data: dict[str, str]
    ) -> dict[str, Any]:
        """Submit form-encoded token/revocation request with bounded timeout."""
        try:
            if self._external_http_client is not None:
                resp = await self._external_http_client.post(
                    url, data=form_data, timeout=self._http_timeout
                )
            else:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(self._http_timeout),
                    follow_redirects=False,
                ) as client:
                    resp = await client.post(url, data=form_data)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            raise IdentityVerificationError(
                "OIDC token endpoint request failed."
            ) from exc

        if not isinstance(data, dict):
            raise IdentityVerificationError(
                "OIDC token endpoint returned malformed JSON."
            )
        return data

    async def _get_discovery_metadata_unlocked(
        self, *, force_refresh: bool = False
    ) -> OidcMetadata:
        now = time.monotonic()
        if (
            not force_refresh
            and self._metadata is not None
            and (now - self._metadata_fetched_at) < self._jwks_cache_ttl
        ):
            return self._metadata

        doc = await self._http_get_json(self._discovery_url)
        doc_issuer = str(doc.get("issuer") or "").strip().rstrip("/")
        if doc_issuer != self._issuer_url:
            raise IdentityVerificationError(
                "OIDC discovery issuer mismatch against configured issuer."
            )

        jwks_uri = self._explicit_jwks_uri or validate_endpoint_url(
            str(doc.get("jwks_uri") or ""),
            require_https=self._require_https,
            label="OIDC jwks_uri",
        )
        auth_ep = doc.get("authorization_endpoint")
        token_ep = doc.get("token_endpoint")
        end_session_ep = doc.get("end_session_endpoint")

        metadata = OidcMetadata(
            issuer=self._issuer_url,
            jwks_uri=jwks_uri,
            authorization_endpoint=(
                validate_endpoint_url(
                    str(auth_ep),
                    require_https=self._require_https,
                    label="OIDC authorization_endpoint",
                )
                if auth_ep
                else None
            ),
            token_endpoint=(
                validate_endpoint_url(
                    str(token_ep),
                    require_https=self._require_https,
                    label="OIDC token_endpoint",
                )
                if token_ep
                else None
            ),
            end_session_endpoint=(
                validate_endpoint_url(
                    str(end_session_ep),
                    require_https=self._require_https,
                    label="OIDC end_session_endpoint",
                )
                if end_session_ep
                else None
            ),
        )
        self._metadata = metadata
        self._metadata_fetched_at = time.monotonic()
        return metadata

    async def get_discovery_metadata(
        self, *, force_refresh: bool = False
    ) -> OidcMetadata:
        """Retrieve and validate OIDC discovery metadata with bounded caching."""
        now = time.monotonic()
        if (
            not force_refresh
            and self._metadata is not None
            and (now - self._metadata_fetched_at) < self._jwks_cache_ttl
        ):
            return self._metadata

        async with self._get_lock():
            return await self._get_discovery_metadata_unlocked(
                force_refresh=force_refresh
            )

    async def _resolve_jwks_uri_unlocked(self) -> str:
        if self._explicit_jwks_uri is not None:
            return self._explicit_jwks_uri
        meta = await self._get_discovery_metadata_unlocked()
        return meta.jwks_uri

    async def _refresh_jwks_unlocked(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if (
            not force
            and self._jwks_by_kid
            and (now - self._jwks_fetched_at) < self._jwks_cache_ttl
        ):
            return
        if (
            force
            and self._last_refresh_attempt_at > 0
            and (now - self._last_refresh_attempt_at) < self._refresh_min_interval
        ):
            # Protect JWKS endpoint against excessive refresh bursts
            return

        self._last_refresh_attempt_at = now
        jwks_uri = await self._resolve_jwks_uri_unlocked()
        jwks_doc = await self._http_get_json(jwks_uri)
        raw_keys = jwks_doc.get("keys")
        if not isinstance(raw_keys, list) or not raw_keys:
            raise IdentityVerificationError("OIDC JWKS response contained no keys.")

        parsed: dict[str, PyJWK] = {}
        for key_dict in raw_keys:
            if not isinstance(key_dict, dict):
                continue
            kid = str(key_dict.get("kid") or "").strip()
            use = key_dict.get("use")
            if not kid:
                continue
            if use is not None and str(use).lower() != "sig":
                continue
            try:
                parsed[kid] = PyJWK.from_dict(key_dict)
            except Exception:
                logger.debug("Skipping unusable JWK entry for kid=%s", kid)
                continue

        if not parsed:
            raise IdentityVerificationError(
                "OIDC JWKS response contained no usable signing keys."
            )

        self._jwks_by_kid = parsed
        self._jwks_fetched_at = time.monotonic()

    async def get_signing_key(self, kid: str) -> PyJWK:
        """Look up JWKS signing key by ``kid``, supporting bounded rotation refresh."""
        now = time.monotonic()
        if (
            self._jwks_by_kid
            and (now - self._jwks_fetched_at) < self._jwks_cache_ttl
            and kid in self._jwks_by_kid
        ):
            return self._jwks_by_kid[kid]

        async with self._get_lock():
            now = time.monotonic()
            is_expired = (
                not self._jwks_by_kid
                or (now - self._jwks_fetched_at) >= self._jwks_cache_ttl
            )
            if is_expired:
                await self._refresh_jwks_unlocked(force=False)
            if kid in self._jwks_by_kid:
                return self._jwks_by_kid[kid]

            # Key ID not in current cache: trigger rate-limited rotation refresh
            await self._refresh_jwks_unlocked(force=True)
            if kid in self._jwks_by_kid:
                return self._jwks_by_kid[kid]

        raise IdentityVerificationError("Signing key identifier is unknown.")

    async def verify_access_token(
        self,
        token: str,
        *,
        expected_typ: str | None = None,
    ) -> VerifiedAccessTokenClaims:
        """Cryptographically verify a Keycloak JWT access token."""
        if not token or not token.strip():
            raise IdentityVerificationError("Empty bearer token supplied.")
        cleaned_token = token.strip()

        # Quick structural check (header.payload.signature)
        if cleaned_token.count(".") != 2:
            raise IdentityVerificationError("Malformed bearer token format.")

        try:
            header = jwt.get_unverified_header(cleaned_token)
        except InvalidTokenError as exc:
            raise IdentityVerificationError("Malformed JWT header.") from exc

        alg = str(header.get("alg") or "").strip()
        if not alg or alg not in self._allowed_algorithms:
            raise IdentityVerificationError(
                "Token signing algorithm is missing or disallowed."
            )

        header_typ = str(header.get("typ") or "").strip().lower()
        if header_typ in ("id+jwt", "id"):
            raise IdentityVerificationError(
                "OIDC ID tokens cannot be used as API access tokens."
            )

        kid = str(header.get("kid") or "").strip()
        if not kid:
            raise IdentityVerificationError("Token header is missing key identifier.")

        signing_key = await self.get_signing_key(kid)

        try:
            claims = jwt.decode(
                cleaned_token,
                signing_key.key,
                algorithms=self._allowed_algorithms,
                issuer=self._issuer_url,
                audience=self._audience,
                leeway=self._clock_skew,
                options={
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iat": True,
                    "verify_iss": True,
                    "verify_aud": True,
                    "require": ["exp", "sub", "iat", "iss", "aud"],
                },
            )
        except InvalidTokenError as exc:
            raise IdentityVerificationError(
                "Bearer token failed cryptographic or claim validation."
            ) from exc

        if not isinstance(claims, dict):
            raise IdentityVerificationError("Decoded token payload is invalid.")

        # Validate issued-at is not unreasonably far in the future
        iat_val = claims.get("iat")
        now_ts = time.time()
        if not isinstance(iat_val, (int, float)) or float(iat_val) > (
            now_ts + self._clock_skew
        ):
            raise IdentityVerificationError("Token issued-at timestamp is invalid.")

        # Reject ID tokens presented in place of access tokens
        payload_typ = claims.get("typ")
        if payload_typ is not None:
            norm_typ = str(payload_typ).strip().lower()
            allowed_typs = (
                {expected_typ.lower()} if expected_typ else {"bearer", "at+jwt"}
            )
            if norm_typ not in allowed_typs:
                raise IdentityVerificationError(
                    "Invalid token type; access token is required."
                )
        elif expected_typ:
            raise IdentityVerificationError("Token is missing required typ claim.")

        if "at_hash" in claims or "c_hash" in claims or "nonce" in claims:
            raise IdentityVerificationError(
                "ID token claims are not permitted on API access tokens."
            )

        sub = str(claims.get("sub") or "").strip()
        if not sub:
            raise IdentityVerificationError("Token subject claim is missing.")

        azp = claims.get("azp") or claims.get("client_id")
        azp_str = str(azp).strip() if azp is not None else None
        if self._allowed_azp:
            if not azp_str or azp_str not in self._allowed_azp:
                raise IdentityVerificationError(
                    "Token authorized party is missing or not allowed."
                )

        email_raw = claims.get("email")
        email = (
            str(email_raw).strip()
            if isinstance(email_raw, str) and email_raw.strip()
            else None
        )
        email_verified = bool(claims.get("email_verified") is True)
        if self._require_email_verified and not email_verified:
            raise IdentityVerificationError(
                "Authenticated account requires verified email."
            )

        username = str(claims.get("preferred_username") or sub).strip() or sub
        display_name = str(claims.get("name") or username).strip() or username

        raw_aud = claims.get("aud")
        aud_list = (
            [str(a) for a in raw_aud]
            if isinstance(raw_aud, list)
            else ([str(raw_aud)] if raw_aud is not None else [])
        )

        mapped_roles, raw_roles = map_keycloak_roles(claims)
        jti_raw = claims.get("jti")
        token_id = (
            str(jti_raw).strip()
            if isinstance(jti_raw, str) and jti_raw.strip()
            else None
        )

        return VerifiedAccessTokenClaims(
            issuer=self._issuer_url,
            subject=sub,
            audience=aud_list,
            username=username,
            display_name=display_name,
            email=email,
            email_verified=email_verified,
            roles=mapped_roles,
            raw_roles=raw_roles,
            azp=azp_str,
            token_id=token_id,
        )

    async def verify_id_token_for_login(
        self,
        id_token: str,
        *,
        expected_nonce: str,
        client_id: str,
    ) -> dict[str, Any]:
        """Validate OIDC ID token from the Authorization Code exchange in BFF."""
        if not id_token or id_token.count(".") != 2:
            raise IdentityVerificationError("Malformed OIDC ID token.")
        try:
            header = jwt.get_unverified_header(id_token)
        except InvalidTokenError as exc:
            raise IdentityVerificationError("Malformed ID token header.") from exc

        alg = str(header.get("alg") or "").strip()
        kid = str(header.get("kid") or "").strip()
        if not alg or alg not in self._allowed_algorithms or not kid:
            raise IdentityVerificationError("ID token header missing valid alg or kid.")

        signing_key = await self.get_signing_key(kid)
        try:
            claims = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=self._allowed_algorithms,
                issuer=self._issuer_url,
                audience=client_id,
                leeway=self._clock_skew,
                options={
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iat": True,
                    "verify_iss": True,
                    "verify_aud": True,
                    "require": ["exp", "sub", "iat", "iss", "aud", "nonce"],
                },
            )
        except InvalidTokenError as exc:
            raise IdentityVerificationError("ID token failed validation.") from exc

        if not isinstance(claims, dict):
            raise IdentityVerificationError("Invalid ID token payload.")
        if str(claims.get("nonce") or "") != expected_nonce:
            raise IdentityVerificationError("ID token nonce mismatch.")
        return claims

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str,
        client_id: str,
        client_secret: str | None = None,
    ) -> dict[str, Any]:
        """Exchange authorization code + PKCE code_verifier at token endpoint."""
        meta = await self.get_discovery_metadata()
        if not meta.token_endpoint:
            raise IdentityVerificationError("OIDC discovery missing token_endpoint.")
        payload: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": code_verifier,
        }
        if client_secret:
            payload["client_secret"] = client_secret
        return await self._http_post_form(meta.token_endpoint, payload)


def parse_claims_json_safe(raw: str) -> dict[str, Any]:
    """Parse JSON safely without propagating raw secrets in error details."""
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object.")
    return parsed
