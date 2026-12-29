"""Render a deployment-specific Keycloak 26 realm configuration from the base template.

Reads ``deploy/keycloak/agentforge-realm.json``, substitutes exact callback
URIs, web origins, ``post.logout.redirect.uris`` (``##``-delimited for
Keycloak 26), and ``sslRequired`` without ever embedding secrets, static users,
or wildcard URIs.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_TEMPLATE_PATH = Path("deploy/keycloak/agentforge-realm.json")


def _validate_origin_url(raw_url: str, *, require_https: bool) -> str:
    """Validate and normalize an origin URL (scheme://host[:port])."""
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme in '{raw_url}'; expected http/https.")
    if require_https and scheme != "https":
        raise ValueError(f"HTTPS is required when sslRequired='all': '{raw_url}'.")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError(f"URL must contain a valid hostname: '{raw_url}'.")
    if "*" in cleaned:
        raise ValueError(f"Wildcard characters are prohibited in URL: '{raw_url}'.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"Embedded credentials are prohibited in URL: '{raw_url}'.")
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise ValueError(
            f"URL must be an origin without path, query, or fragment: '{raw_url}'."
        )
    return f"{scheme}://{parsed.netloc}"


def render_keycloak_realm(
    *,
    public_base_url: str,
    ssl_required: str = "all",
    additional_origins: list[str] | None = None,
    template_path: Path = DEFAULT_TEMPLATE_PATH,
) -> dict[str, Any]:
    """Return a hardened Keycloak realm dictionary bound to ``public_base_url``."""
    normalized_ssl = ssl_required.strip().lower()
    if normalized_ssl not in ("all", "external"):
        raise ValueError("ssl_required must be 'all' or 'external'.")
    require_https = normalized_ssl == "all"

    origins: list[str] = [
        _validate_origin_url(public_base_url, require_https=require_https)
    ]
    for extra in additional_origins or ():
        norm_extra = _validate_origin_url(extra, require_https=require_https)
        if norm_extra not in origins:
            origins.append(norm_extra)

    realm_doc: dict[str, Any] = json.loads(template_path.read_text(encoding="utf-8"))
    realm_doc["sslRequired"] = normalized_ssl
    realm_doc.pop("users", None)

    clients = realm_doc.get("clients", [])
    web_client = next(
        (c for c in clients if c.get("clientId") == "agentforge-web"),
        None,
    )
    if web_client is None:
        raise ValueError("Template realm is missing 'agentforge-web' client.")

    web_client.pop("secret", None)
    web_client["publicClient"] = False
    web_client["standardFlowEnabled"] = True
    web_client["implicitFlowEnabled"] = False
    web_client["directAccessGrantsEnabled"] = False
    web_client["serviceAccountsEnabled"] = False
    web_client["fullScopeAllowed"] = False
    web_client["webOrigins"] = origins
    web_client["redirectUris"] = [
        f"{origin}/api/v1/auth/callback" for origin in origins
    ]

    post_logout_uris: list[str] = []
    for origin in origins:
        post_logout_uris.append(f"{origin}/")
        post_logout_uris.append(f"{origin}/login")

    attrs = dict(web_client.get("attributes") or {})
    attrs["pkce.code.challenge.method"] = "S256"
    attrs["post.logout.redirect.uris"] = "##".join(post_logout_uris)
    web_client["attributes"] = attrs
    return realm_doc


def main() -> int:
    """CLI entrypoint for rendering a deployment Keycloak realm JSON file."""
    parser = argparse.ArgumentParser(
        description="Render a deployment-specific Keycloak 26 realm configuration."
    )
    parser.add_argument(
        "--public-base-url",
        required=True,
        help="Canonical public URL (e.g. https://agentforge.example.com)",
    )
    parser.add_argument(
        "--ssl-required",
        default="all",
        choices=("all", "external"),
        help="Keycloak sslRequired policy (default: all)",
    )
    parser.add_argument(
        "--additional-origin",
        action="append",
        default=[],
        help="Optional extra exact allowed origin (repeatable)",
    )
    parser.add_argument(
        "--template",
        type=Path,
        default=DEFAULT_TEMPLATE_PATH,
        help="Path to base realm JSON template",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Destination path for rendered realm JSON",
    )
    args = parser.parse_args()

    rendered = render_keycloak_realm(
        public_base_url=args.public_base_url,
        ssl_required=args.ssl_required,
        additional_origins=args.additional_origin,
        template_path=args.template,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(rendered, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
