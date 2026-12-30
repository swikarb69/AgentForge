"""Unit tests for configuration system, secret management, and safety validation."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from backend.app.core.config import Settings


def test_default_settings() -> None:
    """Verify default values of configuration settings."""
    settings = Settings()
    assert settings.APP_NAME == "AgentForge"
    assert settings.APP_VERSION == "0.11.0"
    assert settings.ENVIRONMENT == "development"
    assert settings.is_production is False
    assert settings.AI_PROVIDER == "mock"
    assert settings.GITHUB_OWNER == "swikarb69"
    assert settings.GITHUB_REPO == "AgentForge"
    assert settings.STORAGE_BACKEND == "memory"
    assert settings.AUTO_MERGE_ALLOWED is False
    assert settings.HOST_EXECUTION_FALLBACK_ALLOWED is False
    assert settings.SANDBOX_TIMEOUT == 30
    assert settings.DEBUGGING_ENABLED is True


def test_missing_optional_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify application handles missing optional API credentials deterministically."""
    for env_var in ("GITHUB_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY", "SECRET_KEY"):
        monkeypatch.delenv(env_var, raising=False)
    settings = Settings(_env_file=None)
    assert settings.GITHUB_TOKEN is None
    assert settings.OPENAI_API_KEY is None
    assert settings.GEMINI_API_KEY is None
    assert settings.SECRET_KEY is None


def test_environment_variable_override() -> None:
    """Verify environment variables override default settings."""
    env_vars = {
        "APP_NAME": "AgentForge-Custom",
        "ENVIRONMENT": "production",
        "SANDBOX_TIMEOUT": "60",
        "AI_PROVIDER": "gemini",
        "GEMINI_API_KEY": "secret-gemini-test-key",
    }
    with patch.dict(os.environ, env_vars):
        custom_settings = Settings()
        assert custom_settings.APP_NAME == "AgentForge-Custom"
        assert custom_settings.ENVIRONMENT == "production"
        assert custom_settings.is_production is True
        assert custom_settings.SANDBOX_TIMEOUT == 60
        assert custom_settings.AI_PROVIDER == "gemini"
        assert custom_settings.GEMINI_API_KEY is not None
        assert (
            custom_settings.GEMINI_API_KEY.get_secret_value()
            == "secret-gemini-test-key"
        )


def test_secret_redaction_summary() -> None:
    """Verify secrets are cleanly redacted and never exposed in summaries."""
    settings = Settings(
        GEMINI_API_KEY=SecretStr("super-secret-gemini-key"),
        GITHUB_TOKEN=SecretStr("super-secret-github-token"),
    )
    summary = settings.get_redacted_summary()
    assert summary["GEMINI_API_KEY"] == "[CONFIGURED]"
    assert summary["GITHUB_TOKEN"] == "[CONFIGURED]"  # noqa: S105
    assert "super-secret-gemini-key" not in str(summary)
    assert "super-secret-github-token" not in str(summary)


def test_safety_validation_zero_auto_merge() -> None:
    """Verify validation strictly blocks any attempt to enable auto-merge."""
    settings = Settings(AUTO_MERGE_ALLOWED=True)
    errors = settings.validate_configuration()
    assert any("Zero Auto-Merge boundary violated" in err for err in errors)


def test_safety_validation_host_fallback() -> None:
    """Verify validation strictly blocks host execution fallback."""
    settings = Settings(HOST_EXECUTION_FALLBACK_ALLOWED=True)
    errors = settings.validate_configuration()
    assert any("Host execution fallback prohibited" in err for err in errors)


def test_safety_validation_production_requirements() -> None:
    """Verify production requires API keys when services are active."""
    # Production with API key auth enabled but no key provided
    prod_settings = Settings(
        ENVIRONMENT="production",
        API_KEY_AUTH_ENABLED=True,
        API_KEY=None,
    )
    errors = prod_settings.validate_configuration()
    assert any("API_KEY must be provided" in err for err in errors)

    # Production with gemini provider but no gemini key
    gemini_prod = Settings(
        ENVIRONMENT="production",
        AI_PROVIDER="gemini",
        GEMINI_API_KEY=None,
    )
    errors_gemini = gemini_prod.validate_configuration()
    assert any("GEMINI_API_KEY must be configured" in err for err in errors_gemini)


def test_safety_validation_clean_defaults() -> None:
    """Verify default development configuration produces zero validation errors."""
    settings = Settings()
    errors = settings.validate_configuration()
    assert len(errors) == 0


def test_secret_file_loading_and_validation(tmp_path: Path) -> None:
    """Verify *_FILE secret paths populate SecretStr and reject invalid files."""
    secret_file = tmp_path / "gemini_key.txt"
    secret_file.write_text("file-backed-secret-value\n", encoding="utf-8")

    cfg = Settings(
        _env_file=None,
        GEMINI_API_KEY_FILE=str(secret_file),
    )
    assert cfg.GEMINI_API_KEY is not None
    assert cfg.GEMINI_API_KEY.get_secret_value() == "file-backed-secret-value"
    summary = cfg.get_redacted_summary()
    assert "file-backed-secret-value" not in str(summary)

    empty_file = tmp_path / "empty_key.txt"
    empty_file.write_text("   \n", encoding="utf-8")
    with pytest.raises(ValueError, match="must not be empty"):
        Settings(_env_file=None, API_KEY_FILE=str(empty_file))

    with pytest.raises(ValueError, match="missing or non-file"):
        Settings(_env_file=None, API_KEY_FILE=str(tmp_path / "nonexistent.txt"))


def test_production_oidc_allows_disabled_static_api_key(tmp_path: Path) -> None:
    """Verify OIDC production can disable legacy shared API keys cleanly."""
    oidc_prod = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        OIDC_ENABLED=True,
        OIDC_ISSUER_URL="https://sso.example.com/realms/agentforge",
        OIDC_WEB_CLIENT_SECRET=SecretStr("prod-oidc-client-secret"),
        APP_PUBLIC_BASE_URL="https://app.example.com",
        CORS_ORIGINS=["https://app.example.com"],
        API_KEY_AUTH_ENABLED=False,
        API_KEY=None,
        BFF_COOKIE_SECURE=True,
        OIDC_ALLOW_INSECURE_HTTP=False,
        DOCKER_CONTAINER_GATEKEEPER_ENFORCED=True,
        AUTO_MERGE_ALLOWED=False,
        HOST_EXECUTION_FALLBACK_ALLOWED=False,
    )
    assert oidc_prod.validate_configuration() == []

    # Missing, blank, or whitespace OIDC_WEB_CLIENT_SECRET must fail closed in prod
    for bad_secret in (None, SecretStr(""), SecretStr("   ")):
        missing_sec = Settings(
            _env_file=None,
            ENVIRONMENT="production",
            OIDC_ENABLED=True,
            OIDC_ISSUER_URL="https://sso.example.com/realms/agentforge",
            OIDC_WEB_CLIENT_SECRET=bad_secret,
            APP_PUBLIC_BASE_URL="https://app.example.com",
            CORS_ORIGINS=["https://app.example.com"],
            API_KEY_AUTH_ENABLED=False,
            BFF_COOKIE_SECURE=True,
            OIDC_ALLOW_INSECURE_HTTP=False,
        )
        errs = missing_sec.validate_configuration()
        assert any("OIDC_WEB_CLIENT_SECRET must be configured" in e for e in errs)

    # Secret file injection satisfies OIDC_WEB_CLIENT_SECRET in production
    oidc_secret_file = tmp_path / "oidc_web_secret.txt"
    oidc_secret_file.write_text("file-backed-oidc-secret\n", encoding="utf-8")
    file_cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        OIDC_ENABLED=True,
        OIDC_ISSUER_URL="https://sso.example.com/realms/agentforge",
        OIDC_WEB_CLIENT_SECRET_FILE=str(oidc_secret_file),
        APP_PUBLIC_BASE_URL="https://app.example.com",
        CORS_ORIGINS=["https://app.example.com"],
        API_KEY_AUTH_ENABLED=False,
        BFF_COOKIE_SECURE=True,
        OIDC_ALLOW_INSECURE_HTTP=False,
    )
    assert file_cfg.validate_configuration() == []
    assert "file-backed-oidc-secret" not in str(file_cfg.get_redacted_summary())


def test_production_proxy_trust_validation_positive_and_negative() -> None:
    """Reject unsafe/mismatched proxy trust while allowing valid narrow CIDRs."""
    base_prod: dict[str, object] = {
        "_env_file": None,
        "ENVIRONMENT": "production",
        "OIDC_ENABLED": True,
        "OIDC_ISSUER_URL": "https://sso.example.com/realms/agentforge",
        "OIDC_WEB_CLIENT_SECRET": SecretStr("prod-oidc-client-secret"),
        "APP_PUBLIC_BASE_URL": "https://app.example.com",
        "CORS_ORIGINS": ["https://app.example.com"],
        "API_KEY_AUTH_ENABLED": False,
        "BFF_COOKIE_SECURE": True,
        "OIDC_ALLOW_INSECURE_HTTP": False,
        "DOCKER_CONTAINER_GATEKEEPER_ENFORCED": True,
        "AUTO_MERGE_ALLOWED": False,
        "HOST_EXECUTION_FALLBACK_ALLOWED": False,
    }

    # 1. Exact production Compose default (172.30.10.250/32) validates cleanly
    valid_default = Settings(
        **base_prod,  # type: ignore[arg-type]
        TLS_PROXY_INTERNAL_IP="172.30.10.250",
        AGENTFORGE_INTERNAL_SUBNET="172.30.10.0/24",
        AGENTFORGE_INTERNAL_IP_RANGE="172.30.10.0/25",
        RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"],
    )
    assert valid_default.validate_configuration() == []

    # 2. Dedicated upstream /28 LB + IPv6 /128 + exact proxy /32 remain valid
    valid_multi = Settings(
        **base_prod,  # type: ignore[arg-type]
        TLS_PROXY_INTERNAL_IP="172.30.10.250",
        AGENTFORGE_INTERNAL_SUBNET="172.30.10.0/24",
        AGENTFORGE_INTERNAL_IP_RANGE="172.30.10.0/25",
        RATE_LIMIT_TRUSTED_PROXIES=[
            "10.50.2.0/28",
            "2001:db8:1::10/128",
            "172.30.10.250/32",
        ],
    )
    assert valid_multi.validate_configuration() == []

    # 3. Custom proxy IP matching custom internal subnet/range passes cleanly
    valid_custom = Settings(
        **base_prod,  # type: ignore[arg-type]
        TLS_PROXY_INTERNAL_IP="10.20.0.250",
        AGENTFORGE_INTERNAL_SUBNET="10.20.0.0/24",
        AGENTFORGE_INTERNAL_IP_RANGE="10.20.0.0/25",
        RATE_LIMIT_TRUSTED_PROXIES=["10.20.0.250/32"],
    )
    assert valid_custom.validate_configuration() == []

    # 4. Wildcard & broad RFC1918 / IPv6 ranges MUST be rejected in production
    for unsafe_cidr in (
        "0.0.0.0/0",
        "::/0",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "fd00::/8",
        "2001:db8::/32",
    ):
        bad_broad = Settings(
            **base_prod,  # type: ignore[arg-type]
            RATE_LIMIT_TRUSTED_PROXIES=[unsafe_cidr],
        )
        errs = bad_broad.validate_configuration()
        assert errs, f"Expected unsafe CIDR rejection for {unsafe_cidr}"

    # 5. Co-tenant trusting /24, /25, /31 or stale proxy IP mismatch rejected
    for mismatch in (
        ["172.30.10.0/24"],
        ["172.30.10.0/25"],
        ["172.30.10.250/31"],
        ["172.30.10.249/32"],
    ):
        bad_cotenant = Settings(
            **base_prod,  # type: ignore[arg-type]
            TLS_PROXY_INTERNAL_IP="172.30.10.250",
            AGENTFORGE_INTERNAL_SUBNET="172.30.10.0/24",
            AGENTFORGE_INTERNAL_IP_RANGE="172.30.10.0/25",
            RATE_LIMIT_TRUSTED_PROXIES=mismatch,
        )
        assert bad_cotenant.validate_configuration(), (
            f"Expected mismatch error for {mismatch}"
        )

    # 6. Proxy IP inside dynamic pool or ip_range outside subnet rejected
    bad_pool = Settings(
        **base_prod,  # type: ignore[arg-type]
        TLS_PROXY_INTERNAL_IP="172.30.10.5",
        AGENTFORGE_INTERNAL_SUBNET="172.30.10.0/24",
        AGENTFORGE_INTERNAL_IP_RANGE="172.30.10.0/25",
        RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.5/32"],
    )
    assert any(
        "AGENTFORGE_INTERNAL_IP_RANGE" in e for e in bad_pool.validate_configuration()
    )

    bad_range = Settings(
        **base_prod,  # type: ignore[arg-type]
        TLS_PROXY_INTERNAL_IP="172.30.10.250",
        AGENTFORGE_INTERNAL_SUBNET="172.30.10.0/24",
        AGENTFORGE_INTERNAL_IP_RANGE="172.30.99.0/25",
        RATE_LIMIT_TRUSTED_PROXIES=["172.30.10.250/32"],
    )
    assert any("strict subnet" in e for e in bad_range.validate_configuration())

    # 7. Development remains flexible when topology constraints are omitted
    dev_flex = Settings(
        _env_file=None,
        ENVIRONMENT="development",
        RATE_LIMIT_TRUSTED_PROXIES=["10.0.0.0/8"],
    )
    assert dev_flex.validate_configuration() == []


def test_dotenv_disable_and_forbidden_db_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify AGENTFORGE_DISABLE_DOTENV edge cases and forbidden DB path guards."""
    import sqlite3
    import subprocess
    import sys

    from backend.app.approval.artifact_vault import (
        SqliteArtifactVault,
        resolve_vault_db_path,
    )
    from backend.app.approval.exceptions import ArtifactVaultError
    from backend.app.approval.governance_store import SqliteGovernanceStore
    from backend.app.approval.identity_store import SqliteIdentityStore
    from backend.app.core.config import (
        canonicalize_sqlite_target,
        is_forbidden_db_path,
        settings,
    )
    from backend.app.core.db_maintenance import (
        backup_sqlite_database,
        restore_sqlite_database,
    )
    from backend.app.core.rate_limit import SqliteRateLimitStore
    from backend.app.orchestration.storage import SqliteWorkflowStore

    dotenv_dir = tmp_path / "env probe"
    dotenv_dir.mkdir()
    (dotenv_dir / ".env").write_text(
        "AI_PROVIDER=gemini\nGEMINI_API_KEY=fake-dotenv-val\n", encoding="utf-8"
    )
    monkeypatch.chdir(dotenv_dir)
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    # 1. Absent & falsy boolean semantics keep .env loading
    monkeypatch.delenv("AGENTFORGE_DISABLE_DOTENV", raising=False)
    assert Settings().AI_PROVIDER == "gemini"
    for falsy in ("", "0", "false", "False", "no", "off"):
        monkeypatch.setenv("AGENTFORGE_DISABLE_DOTENV", falsy)
        cfg = Settings()
        assert cfg.AI_PROVIDER == "gemini"

    # 2. Truthy boolean semantics disable .env while preserving explicit env vars
    for truthy in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("AGENTFORGE_DISABLE_DOTENV", truthy)
        cfg = Settings()
        assert cfg.AI_PROVIDER == "mock"
        assert cfg.GEMINI_API_KEY is None

    monkeypatch.setenv("AI_PROVIDER", "openai")
    assert Settings().AI_PROVIDER == "openai"
    monkeypatch.delenv("AI_PROVIDER", raising=False)

    # 3. Invalid non-boolean values fail closed
    for bad in ("maybe", "tru", "invalid"):
        monkeypatch.setenv("AGENTFORGE_DISABLE_DOTENV", bad)
        with pytest.raises(ValueError, match="AGENTFORGE_DISABLE_DOTENV"):
            Settings()

    # 4. Child subprocess inherits AGENTFORGE_DISABLE_DOTENV without reading .env
    monkeypatch.setenv("AGENTFORGE_DISABLE_DOTENV", "1")
    child_env = os.environ.copy()
    child_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            (
                "from backend.app.core.config import settings; "
                "assert settings.AI_PROVIDER == 'mock'; "
                "assert settings.GEMINI_API_KEY is None"
            ),
        ],
        cwd=str(dotenv_dir),
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # 5. Canonical forbidden DB path guard across aliases, URIs, and stores
    protected_db = tmp_path / "env probe" / "protected app.db"
    monkeypatch.setenv("AGENTFORGE_FORBIDDEN_DB_PATH", str(protected_db))
    monkeypatch.setenv("RATE_LIMIT_DB_PATH", "")

    posix_uri = protected_db.resolve().as_uri()
    aliases = [
        str(protected_db),
        "./protected app.db",
        "../env probe/protected app.db",
        str(protected_db).replace("\\", "/"),
        f"file:{protected_db.name}?mode=rw",
        f"{posix_uri}?mode=rw#frag",
        f"sqlite:///{protected_db.as_posix()}",
        f"sqlite:///{protected_db.as_posix()}?mode=rw",
        f"sqlite:////{protected_db.as_posix().lstrip('/')}?cache=shared",
    ]
    if os.name == "nt":
        aliases.append(str(protected_db).upper())

    for alias in aliases:
        assert is_forbidden_db_path(alias) is True, f"Bypassed guard: {alias}"
        with pytest.raises(ArtifactVaultError, match="protected application database"):
            resolve_vault_db_path(alias)
        with pytest.raises(RuntimeError, match="protected application database"):
            SqliteWorkflowStore(database_url=alias)

    assert not protected_db.exists(), "Guard must never create protected sentinel DB"
    assert canonicalize_sqlite_target("file::memory:?cache=shared") is None
    assert resolve_vault_db_path(":memory:") == ":memory:"

    # Also verify stores, rate limiter, and backup/restore refuse sentinel target
    with pytest.raises(ArtifactVaultError):
        SqliteArtifactVault(db_path=protected_db)
    with pytest.raises(ArtifactVaultError):
        SqliteGovernanceStore(db_path=protected_db)
    with pytest.raises(ArtifactVaultError):
        SqliteIdentityStore(db_path=protected_db)
    with pytest.raises(ArtifactVaultError):
        SqliteRateLimitStore(db_path=protected_db)

    src_db = tmp_path / "src.db"
    sqlite3.connect(str(src_db)).close()
    with pytest.raises(ValueError, match="protected application database"):
        backup_sqlite_database(src_db, protected_db)
    with pytest.raises(ValueError, match="protected application database"):
        restore_sqlite_database(src_db, protected_db)

    monkeypatch.setattr(settings, "STORAGE_BACKEND", "sqlite")
    monkeypatch.setattr(
        settings, "DATABASE_URL", f"sqlite:///{protected_db.as_posix()}"
    )
    with pytest.raises(ArtifactVaultError, match="protected application database"):
        resolve_vault_db_path(None)
