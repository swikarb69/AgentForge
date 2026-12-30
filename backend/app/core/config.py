"""Application configuration management using Pydantic Settings."""

import ipaddress
import os
from pathlib import Path
from typing import Any, Self
from urllib.parse import unquote, urlparse, urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _read_secret_file(file_path: str, *, field_name: str) -> SecretStr:
    """Load a secret value from a mounted secret file without logging contents."""
    candidate = Path(file_path.strip())
    if not candidate.exists() or not candidate.is_file():
        raise ValueError(
            f"{field_name} points to missing or non-file path: {candidate}"
        )
    raw = candidate.read_text(encoding="utf-8").strip()
    if not raw:
        raise ValueError(f"{field_name} file must not be empty: {candidate}")
    return SecretStr(raw)


def _validate_public_url(
    url_value: str,
    *,
    field_name: str,
    require_https: bool,
    allow_path: bool,
) -> list[str]:
    """Validate a configured public URL for scheme, host, credentials, and path."""
    errors: list[str] = []
    parsed = urlparse(url_value.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        errors.append(f"{field_name} must use http or https scheme.")
        return errors
    if require_https and scheme != "https":
        errors.append(f"{field_name} must use HTTPS.")
    if not parsed.netloc or not parsed.hostname:
        errors.append(f"{field_name} must include a valid host.")
    if parsed.username is not None or parsed.password is not None:
        errors.append(f"{field_name} must not contain embedded credentials.")
    if parsed.query or parsed.fragment:
        errors.append(f"{field_name} must not contain query parameters or fragments.")
    if allow_path:
        if "\\" in parsed.path or ".." in parsed.path.split("/"):
            errors.append(f"{field_name} must not contain unsafe path traversal.")
        if not parsed.path.startswith("/"):
            errors.append(f"{field_name} must include an explicit callback path.")
    elif parsed.path not in ("", "/"):
        errors.append(
            f"{field_name} must not include a path component (expected scheme://host[:port])."
        )
    return errors


def _is_dotenv_disabled() -> bool:
    """Parse AGENTFORGE_DISABLE_DOTENV strictly without silently accepting typos."""
    raw = os.environ.get("AGENTFORGE_DISABLE_DOTENV", "").strip().lower()
    if raw in ("", "0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    raise ValueError(
        "Invalid boolean value for AGENTFORGE_DISABLE_DOTENV: "
        f"{raw!r}. Expected true/false/1/0/yes/no/on/off."
    )


def canonicalize_sqlite_target(raw_target: str | Path | None) -> str | None:
    """Resolve a SQLite path/URL/file URI to a normalized canonical path without I/O."""
    if raw_target is None:
        return None
    text = str(raw_target).strip()
    if not text or text == ":memory:":
        return None

    is_uri = False
    lowered = text.lower()
    if lowered.startswith("sqlite:///"):
        text = text[len("sqlite:///") :]
        lowered = text.lower()
        is_uri = lowered.startswith("file:") or "?" in text or "#" in text
    elif lowered.startswith("sqlite://"):
        text = text[len("sqlite://") :]
        lowered = text.lower()
        is_uri = lowered.startswith("file:") or "?" in text or "#" in text

    if not text or text == ":memory:":
        return None

    if text.lower().startswith("file:"):
        is_uri = True
        parsed = urlsplit(text)
        path_part = unquote(parsed.path)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path_part = f"//{parsed.netloc}{path_part}"
        text = path_part
    elif is_uri:
        text = unquote(text.split("#", 1)[0].split("?", 1)[0])

    if not text or text == ":memory:":
        return None

    if (
        os.name == "nt"
        and len(text) >= 3
        and text[0] in ("/", "\\")
        and text[1].isalpha()
        and text[2] == ":"
    ):
        text = text[1:]

    expanded = os.path.expanduser(text)
    resolved = Path(expanded).resolve(strict=False)
    return os.path.normcase(os.path.realpath(resolved))


def is_forbidden_db_path(resolved_path: str | Path) -> bool:
    """Return True if resolved_path canonicalizes to the protected DB path."""
    forbidden_raw = os.environ.get("AGENTFORGE_FORBIDDEN_DB_PATH", "").strip()
    if not forbidden_raw:
        return False
    canon_forbidden = canonicalize_sqlite_target(forbidden_raw)
    canon_candidate = canonicalize_sqlite_target(resolved_path)
    if canon_forbidden is None or canon_candidate is None:
        return False
    return canon_candidate == canon_forbidden


class Settings(BaseSettings):
    """AgentForge application settings and environment configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    def __init__(self, **values: Any) -> None:
        if _is_dotenv_disabled() and "_env_file" not in values:
            values["_env_file"] = None
        super().__init__(**values)

    # Rate Limiting Configuration
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_FAIL_CLOSED: bool = True
    RATE_LIMIT_DB_PATH: str | None = None
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    RATE_LIMIT_AUTH_LOGIN_MAX: int = 20
    RATE_LIMIT_AUTH_SESSION_MAX: int = 60
    RATE_LIMIT_EXPENSIVE_MAX: int = 20
    RATE_LIMIT_WRITE_MAX: int = 30
    RATE_LIMIT_DEFAULT_MAX: int = 120
    RATE_LIMIT_IP_MAX: int = 240
    RATE_LIMIT_TRUSTED_PROXIES: list[str] = []
    TLS_PROXY_INTERNAL_IP: str | None = None
    AGENTFORGE_INTERNAL_SUBNET: str | None = None
    AGENTFORGE_INTERNAL_IP_RANGE: str | None = None

    # Application Configuration
    APP_NAME: str = "AgentForge"
    APP_VERSION: str = "0.11.0"
    ENVIRONMENT: str = "development"
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "text"
    API_V1_STR: str = "/api/v1"
    MAX_REQUEST_BODY_BYTES: int = 2_097_152
    PUBLIC_METRICS_ENABLED: bool = False
    SECRET_KEY: SecretStr | None = None
    SECRET_KEY_FILE: str | None = None

    # AI Provider Configuration
    AI_PROVIDER: str = "mock"
    OPENAI_API_KEY: SecretStr | None = None
    OPENAI_API_KEY_FILE: str | None = None
    OPENAI_MODEL: str = "gpt-4o"
    GEMINI_API_KEY: SecretStr | None = None
    GEMINI_API_KEY_FILE: str | None = None
    GEMINI_MODEL: str = "gemini-2.5-flash"
    AI_TIMEOUT_SECONDS: int = 60
    AI_MAX_RETRIES: int = 3
    AI_TEMPERATURE: float = 0.2

    # GitHub Integration Configuration
    GITHUB_TOKEN: SecretStr | None = None
    GITHUB_TOKEN_FILE: str | None = None
    GITHUB_API_URL: str = "https://api.github.com"
    GITHUB_OWNER: str = "swikarb69"
    GITHUB_REPO: str = "AgentForge"

    # Storage & Persistence Configuration
    DATABASE_URL: str = "sqlite:///./agentforge.db"
    STORAGE_BACKEND: str = "memory"
    STORAGE_DIR: str = "agentforge-storage"

    # Sandbox & Isolated Execution Configuration
    SANDBOX_TIMEOUT: int = 30
    SANDBOX_MEMORY_LIMIT: str = "512m"
    SANDBOX_CPU_LIMIT: int = 1
    DOCKER_IMAGE: str = "agentforge-sandbox:latest"
    DOCKER_HOST: str | None = None
    WORKSPACE_ROOT: str = "agentforge-workspaces"
    WORKSPACE_SIZE_LIMIT: int = 50_000_000  # 50MB
    WORKSPACE_RETENTION_SECONDS: int = 3600  # 1 hour
    EXECUTION_TIMEOUT: int = 30
    EXECUTION_MEMORY_LIMIT: str = "512m"
    EXECUTION_CPU_LIMIT: float = 1.0
    EXECUTION_PROCESS_LIMIT: int = 64
    EXECUTION_MAX_OUTPUT: int = 100_000
    EXECUTION_NETWORK_ENABLED: bool = False
    ALLOWED_PROFILES: list[str] = [
        "python-unit-tests",
        "python-quality-checks",
    ]
    DOCKER_CONTAINER_GATEKEEPER_ENFORCED: bool = True
    DOCKER_NAMED_VOLUME: str | None = None
    DOCKER_PER_EXECUTION_VOLUMES: bool = True
    EXECUTION_BROKER_URL: str | None = None
    EXECUTION_BROKER_AUTH_TOKEN: SecretStr | None = None
    EXECUTION_BROKER_AUTH_TOKEN_FILE: str | None = None
    EXECUTION_BROKER_WORKSPACE_ROOT: str | None = None
    SANDBOX_ALLOWED_IMAGES: list[str] = [
        "agentforge-sandbox:latest",
        "agentforge-sandbox:0.11.0",
        "agentforge-sandbox",
    ]

    # Repository Scanner Configuration
    MAX_FILE_SIZE: int = 1_048_576  # 1MB limit per file
    MAX_FILES: int = 10_000  # Max files scanned per repo

    # Issue Intelligence Configuration
    MAX_ISSUE_TITLE_LENGTH: int = 256
    MAX_ISSUE_DESCRIPTION_LENGTH: int = 65_536  # 64KB max issue text

    # Code Generation Configuration
    GENERATION_PROVIDER: str = "mock"
    GENERATION_TIMEOUT: int = 60
    MAX_CONTEXT_SIZE: int = 100_000
    MAX_GENERATED_OUTPUT: int = 100_000
    MAX_FILES_PER_REQUEST: int = 10
    MAX_TASKS_PER_REQUEST: int = 20
    GENERATION_ARTIFACT_DIR: str = "agentforge-artifacts/generation"
    REPAIR_ARTIFACT_DIR: str = "agentforge-artifacts/repair"
    PROTECTED_PATHS: list[str] = [
        ".env",
        ".env.*",
        ".env*",
        "id_rsa",
        "id_rsa*",
        "id_ed25519",
        "id_ed25519*",
        "*.pem",
        "*.key",
        "*.secret",
        "secrets.json",
        "credentials.json",
    ]
    GENERATION_RETRY_LIMIT: int = 2

    # Debugging & Automatic Repair Configuration (Sprint 6)
    DEBUGGING_ENABLED: bool = True
    DEBUGGING_MAX_ATTEMPTS: int = 3
    DEBUGGING_MAX_ATTEMPTS_LIMIT: int = 5
    DEBUGGING_ALLOW_PROVIDER_DIAGNOSIS: bool = False
    DEBUGGING_AUTO_EXECUTE_REPAIRS: bool = True
    DEBUGGING_MAX_EVIDENCE_BYTES: int = 100_000
    DEBUGGING_MAX_TRACEBACK_LINES: int = 50
    DEBUGGING_REQUIRE_APPROVAL_FOR_HIGH_RISK: bool = True

    # Security & Production Safety Controls
    AUTO_MERGE_ALLOWED: bool = Field(
        default=False,
        description="Zero auto-merge policy flag; MUST remain false",
    )
    HOST_EXECUTION_FALLBACK_ALLOWED: bool = Field(
        default=False,
        description="Host execution fallback forbidden; MUST remain false",
    )
    CORS_ORIGINS: list[str] = ["*"]
    API_KEY_AUTH_ENABLED: bool = False
    API_KEY: SecretStr | None = None
    API_KEY_FILE: str | None = None

    # OpenID Connect (Keycloak) Production Identity & BFF Configuration
    OIDC_ENABLED: bool = False
    OIDC_PROVIDER_NAME: str = "keycloak"
    OIDC_ISSUER_URL: str | None = None
    OIDC_DISCOVERY_URL: str | None = None
    OIDC_JWKS_URI: str | None = None
    OIDC_AUDIENCE: str = "agentforge-api"
    OIDC_WEB_CLIENT_ID: str = "agentforge-web"
    OIDC_WEB_CLIENT_SECRET: SecretStr | None = None
    OIDC_WEB_CLIENT_SECRET_FILE: str | None = None
    OIDC_API_CLIENT_ID: str = "agentforge-api"
    OIDC_ALLOWED_ALGORITHMS: list[str] = ["RS256", "PS256", "ES256"]
    OIDC_ALLOWED_AZP: list[str] = ["agentforge-web", "agentforge-api"]
    OIDC_JWKS_CACHE_TTL_SECONDS: int = 300
    OIDC_JWKS_REFRESH_MIN_INTERVAL_SECONDS: int = 15
    OIDC_HTTP_TIMEOUT_SECONDS: float = 5.0
    OIDC_CLOCK_SKEW_SECONDS: int = 30
    OIDC_REQUIRE_EMAIL_VERIFIED: bool = True
    OIDC_ALLOW_INSECURE_HTTP: bool = False
    OIDC_AUTO_PROVISION_USERS: bool = True

    # Backend-for-Frontend (BFF) OIDC Cookie Session Configuration
    APP_PUBLIC_BASE_URL: str | None = None
    OIDC_REDIRECT_URI: str | None = None
    BFF_SESSION_ENABLED: bool = True
    BFF_COOKIE_NAME: str = "agentforge_session"
    BFF_CSRF_COOKIE_NAME: str = "agentforge_csrf"
    BFF_STATE_COOKIE_NAME: str = "agentforge_oidc_state"
    BFF_SESSION_TTL_SECONDS: int = 28_800
    BFF_COOKIE_SECURE: bool = True
    BFF_DEFAULT_REDIRECT_PATH: str = "/"

    @model_validator(mode="after")
    def _load_secret_files(self) -> Self:
        """Populate unset SecretStr settings from mounted *_FILE paths."""
        secret_file_pairs = (
            ("SECRET_KEY", "SECRET_KEY_FILE"),
            ("API_KEY", "API_KEY_FILE"),
            ("GEMINI_API_KEY", "GEMINI_API_KEY_FILE"),
            ("OPENAI_API_KEY", "OPENAI_API_KEY_FILE"),
            ("GITHUB_TOKEN", "GITHUB_TOKEN_FILE"),
            ("EXECUTION_BROKER_AUTH_TOKEN", "EXECUTION_BROKER_AUTH_TOKEN_FILE"),
            ("OIDC_WEB_CLIENT_SECRET", "OIDC_WEB_CLIENT_SECRET_FILE"),
        )
        for value_attr, file_attr in secret_file_pairs:
            file_path = getattr(self, file_attr, None)
            if not file_path or not str(file_path).strip():
                continue
            loaded = _read_secret_file(str(file_path), field_name=file_attr)
            current = getattr(self, value_attr, None)
            if current is None or not current.get_secret_value().strip():
                setattr(self, value_attr, loaded)
        return self

    @property
    def is_production(self) -> bool:
        """True if running in production mode."""
        return self.ENVIRONMENT.lower() in ("production", "prod")

    @property
    def is_oidc_configured(self) -> bool:
        """True if OIDC is enabled with required issuer and audience settings."""
        return bool(
            self.OIDC_ENABLED
            and self.OIDC_ISSUER_URL
            and self.OIDC_ISSUER_URL.strip()
            and self.OIDC_AUDIENCE
            and self.OIDC_AUDIENCE.strip()
        )

    @property
    def effective_ai_provider(self) -> str:
        """Resolve active AI provider (GENERATION_PROVIDER fallback to AI_PROVIDER)."""
        if self.GENERATION_PROVIDER and self.GENERATION_PROVIDER.lower() != "mock":
            return self.GENERATION_PROVIDER.lower()
        return self.AI_PROVIDER.lower()

    @property
    def is_auth_enforced(self) -> bool:
        """Require auth in production, API-key mode, or OIDC mode."""
        if self.is_production:
            return True
        return bool(self.API_KEY_AUTH_ENABLED or self.OIDC_ENABLED)

    def validate_configuration(self) -> list[str]:
        """Validate safety constraints and configuration consistency."""
        errors: list[str] = []

        # 1. Non-negotiable safety guardrails
        if self.AUTO_MERGE_ALLOWED:
            errors.append(
                "AUTO_MERGE_ALLOWED must never be enabled (Zero Auto-Merge "
                "boundary violated)."
            )
        if self.HOST_EXECUTION_FALLBACK_ALLOWED:
            errors.append(
                "HOST_EXECUTION_FALLBACK_ALLOWED must never be enabled (Host "
                "execution fallback prohibited)."
            )

        # 2. Production requirements
        if self.is_production:
            if not self.OIDC_ENABLED and not self.API_KEY_AUTH_ENABLED:
                errors.append(
                    "API_KEY_AUTH_ENABLED cannot be disabled in production "
                    "unless OIDC_ENABLED=true. Authentication is mandatory."
                )
            if (not self.OIDC_ENABLED or self.API_KEY_AUTH_ENABLED) and (
                not self.API_KEY or not self.API_KEY.get_secret_value().strip()
            ):
                errors.append(
                    "API_KEY must be provided with a non-empty secret in production."
                )
            if "*" in self.CORS_ORIGINS:
                errors.append(
                    "CORS_ORIGINS must not contain wildcard '*' in production. "
                    "Explicitly specify allowed origins."
                )
            if not self.DOCKER_CONTAINER_GATEKEEPER_ENFORCED:
                errors.append(
                    "DOCKER_CONTAINER_GATEKEEPER_ENFORCED cannot be disabled "
                    "in production."
                )
            active_provider = self.effective_ai_provider
            if active_provider == "gemini" and (
                not self.GEMINI_API_KEY
                or not self.GEMINI_API_KEY.get_secret_value().strip()
            ):
                errors.append(
                    "GEMINI_API_KEY must be configured when AI_PROVIDER is 'gemini'."
                )
            if active_provider == "openai" and (
                not self.OPENAI_API_KEY
                or not self.OPENAI_API_KEY.get_secret_value().strip()
            ):
                errors.append(
                    "OPENAI_API_KEY must be configured when AI_PROVIDER is 'openai'."
                )
            if self.EXECUTION_BROKER_URL and (
                not self.EXECUTION_BROKER_AUTH_TOKEN
                or not self.EXECUTION_BROKER_AUTH_TOKEN.get_secret_value().strip()
            ):
                errors.append(
                    "EXECUTION_BROKER_AUTH_TOKEN must be configured with a non-empty "
                    "secret when EXECUTION_BROKER_URL is configured in production."
                )

        # 3. OIDC / Keycloak security validation when enabled
        if self.OIDC_ENABLED:
            issuer = (self.OIDC_ISSUER_URL or "").strip()
            if not issuer:
                errors.append(
                    "OIDC_ISSUER_URL must be configured when OIDC_ENABLED is true."
                )
            elif self.is_production and not issuer.lower().startswith("https://"):
                errors.append("OIDC_ISSUER_URL must use HTTPS in production.")
            elif not self.is_production and not (
                issuer.lower().startswith("https://")
                or (
                    self.OIDC_ALLOW_INSECURE_HTTP
                    and issuer.lower().startswith("http://")
                )
            ):
                errors.append(
                    "OIDC_ISSUER_URL must use HTTPS unless "
                    "OIDC_ALLOW_INSECURE_HTTP=true in non-production."
                )
            if not self.OIDC_AUDIENCE or not self.OIDC_AUDIENCE.strip():
                errors.append(
                    "OIDC_AUDIENCE must be configured when OIDC_ENABLED is true."
                )
            disallowed_algs = {"none", "hs256", "hs384", "hs512"}
            if not self.OIDC_ALLOWED_ALGORITHMS or any(
                alg.strip().lower() in disallowed_algs
                for alg in self.OIDC_ALLOWED_ALGORITHMS
            ):
                errors.append(
                    "OIDC_ALLOWED_ALGORITHMS must specify asymmetric algorithms "
                    "(e.g. RS256, PS256, ES256) and never 'none' or symmetric HMAC."
                )
            if self.OIDC_JWKS_CACHE_TTL_SECONDS < 30:
                errors.append(
                    "OIDC_JWKS_CACHE_TTL_SECONDS must be at least 30 seconds."
                )
            if self.OIDC_HTTP_TIMEOUT_SECONDS <= 0:
                errors.append("OIDC_HTTP_TIMEOUT_SECONDS must be positive.")
            if self.is_production and self.BFF_SESSION_ENABLED:
                if (
                    not self.OIDC_WEB_CLIENT_SECRET
                    or not self.OIDC_WEB_CLIENT_SECRET.get_secret_value().strip()
                ):
                    errors.append(
                        "OIDC_WEB_CLIENT_SECRET must be configured with a non-empty "
                        "secret when OIDC_ENABLED and BFF_SESSION_ENABLED are true "
                        "in production."
                    )
            if self.is_production and self.OIDC_ALLOW_INSECURE_HTTP:
                errors.append(
                    "OIDC_ALLOW_INSECURE_HTTP cannot be enabled in production."
                )
            if self.is_production and not self.BFF_COOKIE_SECURE:
                errors.append("BFF_COOKIE_SECURE must be true in production.")

            pub_base = (self.APP_PUBLIC_BASE_URL or "").strip()
            redirect_uri = (self.OIDC_REDIRECT_URI or "").strip()
            require_https_urls = self.is_production or not self.OIDC_ALLOW_INSECURE_HTTP
            if self.is_production and not pub_base:
                errors.append(
                    "APP_PUBLIC_BASE_URL must be configured with HTTPS when "
                    "OIDC_ENABLED is true in production."
                )
            if pub_base:
                errors.extend(
                    _validate_public_url(
                        pub_base,
                        field_name="APP_PUBLIC_BASE_URL",
                        require_https=require_https_urls,
                        allow_path=False,
                    )
                )
            if redirect_uri:
                errors.extend(
                    _validate_public_url(
                        redirect_uri,
                        field_name="OIDC_REDIRECT_URI",
                        require_https=require_https_urls,
                        allow_path=True,
                    )
                )

        # 4. Rate limiting configuration & production guardrails
        if self.is_production and not self.RATE_LIMIT_ENABLED:
            errors.append("RATE_LIMIT_ENABLED must remain enabled in production.")
        if self.is_production and not self.RATE_LIMIT_FAIL_CLOSED:
            errors.append("RATE_LIMIT_FAIL_CLOSED must remain true in production.")
        for field_name in (
            "RATE_LIMIT_WINDOW_SECONDS",
            "RATE_LIMIT_AUTH_LOGIN_MAX",
            "RATE_LIMIT_AUTH_SESSION_MAX",
            "RATE_LIMIT_EXPENSIVE_MAX",
            "RATE_LIMIT_WRITE_MAX",
            "RATE_LIMIT_DEFAULT_MAX",
            "RATE_LIMIT_IP_MAX",
        ):
            if getattr(self, field_name) <= 0:
                errors.append(f"{field_name} must be a positive integer.")
        for cidr in self.RATE_LIMIT_TRUSTED_PROXIES:
            cleaned_cidr = str(cidr).strip()
            if not cleaned_cidr:
                continue
            try:
                ipaddress.ip_network(cleaned_cidr, strict=False)
            except ValueError:
                errors.append(
                    "RATE_LIMIT_TRUSTED_PROXIES contains invalid IP/CIDR: "
                    f"{cleaned_cidr!r}."
                )

        errors.extend(self._validate_proxy_trust_boundary())

        return errors

    def _validate_proxy_trust_boundary(self) -> list[str]:
        """Validate proxy trust CIDRs and deployment network IPAM consistency."""
        errors: list[str] = []
        parsed_trusted: list[
            tuple[str, ipaddress.IPv4Network | ipaddress.IPv6Network]
        ] = []
        for raw_cidr in self.RATE_LIMIT_TRUSTED_PROXIES:
            cleaned = str(raw_cidr).strip()
            if not cleaned:
                continue
            try:
                net = ipaddress.ip_network(cleaned, strict=False)
            except ValueError:
                continue
            if (
                isinstance(net, ipaddress.IPv6Network)
                and net.network_address.ipv4_mapped is not None
                and net.prefixlen >= 96
            ):
                net = ipaddress.ip_network(
                    f"{net.network_address.ipv4_mapped}/{net.prefixlen - 96}",
                    strict=False,
                )
            parsed_trusted.append((cleaned, net))

        if self.is_production:
            for raw_cidr, net in parsed_trusted:
                if net.prefixlen == 0:
                    errors.append(
                        "RATE_LIMIT_TRUSTED_PROXIES must not include wildcard CIDR "
                        f"{raw_cidr!r} in production."
                    )
                elif isinstance(net, ipaddress.IPv4Network):
                    if net.prefixlen < 16 or (net.is_private and net.prefixlen < 20):
                        errors.append(
                            "RATE_LIMIT_TRUSTED_PROXIES CIDR "
                            f"{raw_cidr!r} is overly broad for production trust."
                        )
                    elif net in (
                        ipaddress.IPv4Network("192.168.0.0/16"),
                        ipaddress.IPv4Network("172.16.0.0/12"),
                        ipaddress.IPv4Network("10.0.0.0/8"),
                        ipaddress.IPv4Network("100.64.0.0/10"),
                    ):
                        errors.append(
                            "RATE_LIMIT_TRUSTED_PROXIES CIDR "
                            f"{raw_cidr!r} is overly broad for production trust."
                        )
                elif net.prefixlen < 64:
                    errors.append(
                        "RATE_LIMIT_TRUSTED_PROXIES IPv6 CIDR "
                        f"{raw_cidr!r} is overly broad for production trust."
                    )

        internal_subnet: ipaddress.IPv4Network | ipaddress.IPv6Network | None = None
        if self.AGENTFORGE_INTERNAL_SUBNET and self.AGENTFORGE_INTERNAL_SUBNET.strip():
            try:
                internal_subnet = ipaddress.ip_network(
                    self.AGENTFORGE_INTERNAL_SUBNET.strip(), strict=False
                )
            except ValueError:
                errors.append(
                    "AGENTFORGE_INTERNAL_SUBNET is invalid: "
                    f"{self.AGENTFORGE_INTERNAL_SUBNET!r}."
                )

        internal_ip_range: ipaddress.IPv4Network | ipaddress.IPv6Network | None = None
        if (
            self.AGENTFORGE_INTERNAL_IP_RANGE
            and self.AGENTFORGE_INTERNAL_IP_RANGE.strip()
        ):
            try:
                internal_ip_range = ipaddress.ip_network(
                    self.AGENTFORGE_INTERNAL_IP_RANGE.strip(), strict=False
                )
            except ValueError:
                errors.append(
                    "AGENTFORGE_INTERNAL_IP_RANGE is invalid: "
                    f"{self.AGENTFORGE_INTERNAL_IP_RANGE!r}."
                )

        tls_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        if self.TLS_PROXY_INTERNAL_IP and self.TLS_PROXY_INTERNAL_IP.strip():
            try:
                addr = ipaddress.ip_address(self.TLS_PROXY_INTERNAL_IP.strip())
                tls_ip = (
                    addr.ipv4_mapped
                    if isinstance(addr, ipaddress.IPv6Address)
                    and addr.ipv4_mapped is not None
                    else addr
                )
            except ValueError:
                errors.append(
                    "TLS_PROXY_INTERNAL_IP must be a single valid IP address: "
                    f"{self.TLS_PROXY_INTERNAL_IP!r}."
                )

        if internal_subnet is not None and internal_ip_range is not None:
            if internal_subnet.version != internal_ip_range.version or (
                not internal_ip_range.subnet_of(internal_subnet)  # type: ignore[arg-type]
            ):
                errors.append(
                    "AGENTFORGE_INTERNAL_IP_RANGE must be a strict subnet of "
                    "AGENTFORGE_INTERNAL_SUBNET."
                )

        if tls_ip is not None and internal_subnet is not None:
            if tls_ip not in internal_subnet:
                errors.append(
                    "TLS_PROXY_INTERNAL_IP must fall within AGENTFORGE_INTERNAL_SUBNET."
                )
            elif (
                isinstance(internal_subnet, ipaddress.IPv4Network)
                and internal_subnet.prefixlen < 31
                and tls_ip
                in (
                    internal_subnet.network_address,
                    internal_subnet.broadcast_address,
                )
            ):
                errors.append(
                    "TLS_PROXY_INTERNAL_IP cannot be network or broadcast address."
                )

        if tls_ip is not None and internal_ip_range is not None:
            if tls_ip in internal_ip_range:
                errors.append(
                    "TLS_PROXY_INTERNAL_IP must lie outside "
                    "AGENTFORGE_INTERNAL_IP_RANGE dynamic pool."
                )

        if internal_ip_range is not None:
            for raw_cidr, net in parsed_trusted:
                if net.version == internal_ip_range.version and net.overlaps(
                    internal_ip_range
                ):
                    errors.append(
                        "RATE_LIMIT_TRUSTED_PROXIES CIDR "
                        f"{raw_cidr!r} overlaps dynamic container pool "
                        "AGENTFORGE_INTERNAL_IP_RANGE and would trust co-tenants."
                    )

        if tls_ip is not None:
            exact_host_net = ipaddress.ip_network(f"{tls_ip}/{tls_ip.max_prefixlen}")
            if not any(tls_ip in net for _, net in parsed_trusted):
                errors.append(
                    "RATE_LIMIT_TRUSTED_PROXIES must trust exact "
                    "TLS_PROXY_INTERNAL_IP host."
                )
            if internal_subnet is not None:
                for raw_cidr, net in parsed_trusted:
                    if (
                        net.version == internal_subnet.version
                        and net.overlaps(internal_subnet)
                        and net != exact_host_net
                    ):
                        errors.append(
                            "RATE_LIMIT_TRUSTED_PROXIES CIDR "
                            f"{raw_cidr!r} inside AGENTFORGE_INTERNAL_SUBNET must "
                            f"match exact proxy host {exact_host_net}."
                        )

        return errors

    def get_redacted_summary(self) -> dict[str, Any]:
        """Return configuration summary with all sensitive credentials redacted."""
        summary: dict[str, Any] = {}
        for field_name, field_val in self:
            if isinstance(field_val, SecretStr):
                summary[field_name] = (
                    "[CONFIGURED]" if field_val.get_secret_value() else None
                )
            elif field_val is None:
                summary[field_name] = None
            else:
                summary[field_name] = field_val
        return summary


settings = Settings()
