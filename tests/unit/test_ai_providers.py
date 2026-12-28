"""Unit tests for live AI provider integrations, retry loops, and auth boundaries."""

import json
import os
from typing import Any

import httpx
import pytest

from backend.app.generation.models import (
    CreateGenerationRequest,
    GenerationRequest,
)
from backend.app.generation.provider import (
    GeminiCodeGenerationProvider,
    MockCodeGenerationProvider,
    OpenAICodeGenerationProvider,
    ProviderFactory,
    get_provider,
    parse_llm_code_response,
)
from backend.app.generation.service import GenerationService
from backend.app.planning.models import (
    ChangeType,
    FileChange,
    ImplementationPlan,
    PlanTask,
)


@pytest.fixture
def sample_plan() -> ImplementationPlan:
    """Fixture returning an implementation plan with authorized targets."""
    return ImplementationPlan(
        id="PLAN-AUTH-001",
        objective="Reject expired tokens",
        summary="Update verify_token function",
        files_to_modify=[
            FileChange(
                path="app/auth.py",
                change_type=ChangeType.MODIFY,
                reason="Update expired token check",
                affected_symbols=["verify_token"],
            )
        ],
        files_to_create=[
            FileChange(
                path="app/tokens.py",
                change_type=ChangeType.CREATE,
                reason="Create token helper",
            )
        ],
        tasks=[
            PlanTask(
                task_id="TASK-001",
                title="Update verify_token",
                description="Reject expired token",
                order=1,
                target_files=["app/auth.py"],
                change_type=ChangeType.MODIFY,
                verification="Check expired token fails",
                addressed_requirements=["REQ-1"],
            ),
            PlanTask(
                task_id="TASK-002",
                title="Create token helper",
                description="Add helper module",
                order=2,
                target_files=["app/tokens.py"],
                change_type=ChangeType.CREATE,
                verification="Check module syntax",
                addressed_requirements=["REQ-2"],
            ),
        ],
    )


@pytest.mark.anyio
async def test_gemini_header_based_authentication(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify Gemini provider passes API key in header and NEVER in URL query."""
    captured_requests: list[httpx.Request] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        resp_data = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "changes": [
                                            {
                                                "path": "app/auth.py",
                                                "change_type": "modify",
                                                "content": "def verify(): return False",
                                                "task_ids": ["TASK-001"],
                                                "requirement_ids": ["REQ-1"],
                                            }
                                        ]
                                    }
                                )
                            }
                        ]
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 85,
                "totalTokenCount": 205,
            },
        }
        return httpx.Response(200, json=resp_data)

    transport = httpx.MockTransport(mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = GeminiCodeGenerationProvider(
            api_key="secret-gemini-test-key",
            model="gemini-1.5-flash",
            http_client=client,
        )

        request = GenerationRequest(
            generation_id="GEN-TEST-01",
            plan=sample_plan,
            repository_path="/workspace/test",
            permitted_files=["app/auth.py"],
        )

        changes = await provider.generate(request, {"prompt": "Fix token expiration."})

        assert len(changes) == 1
        assert changes[0].path == "app/auth.py"
        assert changes[0].change_type == ChangeType.MODIFY
        assert "verify(): return False" in changes[0].content

        # Verify header auth security boundary: key MUST NOT appear in URL query
        assert len(captured_requests) == 1
        req = captured_requests[0]
        assert req.headers.get("x-goog-api-key") == "secret-gemini-test-key"
        assert "key=" not in str(req.url)
        assert req.headers.get("Content-Type") == "application/json"


@pytest.mark.anyio
async def test_gemini_rate_limit_retry_with_exponential_backoff(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify Gemini retries HTTP 429 rate limits and succeeds on retry."""
    attempts = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, text="Resource has been exhausted (rate limit)")

        resp_data = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "changes": [
                                            {
                                                "path": "app/auth.py",
                                                "change_type": "modify",
                                                "content": "# Patched on retry\n",
                                            }
                                        ]
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
        return httpx.Response(200, json=resp_data)

    transport = httpx.MockTransport(mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = GeminiCodeGenerationProvider(
            api_key="test-key",
            max_attempts=3,
            initial_delay=0.001,  # Fast in test
            backoff_factor=2.0,
            http_client=client,
        )

        request = GenerationRequest(
            generation_id="GEN-RETRY-01",
            plan=sample_plan,
            repository_path="/workspace/test",
            permitted_files=["app/auth.py"],
        )

        changes = await provider.generate(request, {"prompt": "Fix token."})
        assert attempts == 2
        assert len(changes) == 1
        assert "Patched on retry" in changes[0].content


@pytest.mark.anyio
async def test_gemini_server_error_retry_and_exhaustion(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify transient server errors (HTTP 500) retry and eventually raise."""
    attempts = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(500, text="Internal Server Error")

    transport = httpx.MockTransport(mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = GeminiCodeGenerationProvider(
            api_key="test-key",
            max_attempts=3,
            initial_delay=0.001,
            http_client=client,
        )

        request = GenerationRequest(
            generation_id="GEN-FAIL-01",
            plan=sample_plan,
            repository_path="/workspace/test",
            permitted_files=["app/auth.py"],
        )

        with pytest.raises(RuntimeError, match="Gemini API error \\(HTTP 500\\)"):
            await provider.generate(request, {"prompt": "Fix token."})

        assert attempts == 3


@pytest.mark.anyio
async def test_markdown_code_block_extraction_when_provider_returns_backticks(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify fallback parser recovers when provider returns markdown fences."""
    # Case 1: Markdown wrapped JSON
    wrapped_json = (
        "Here is the result:\n```json\n"
        + json.dumps(
            {
                "changes": [
                    {
                        "path": "app/auth.py",
                        "change_type": "modify",
                        "content": "def verify(): pass\n",
                    }
                ]
            }
        )
        + "\n```"
    )

    request = GenerationRequest(
        generation_id="GEN-PARSE-01",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
    )

    changes_1 = parse_llm_code_response(
        raw_text=wrapped_json,
        provider_name="gemini",
        request=request,
    )
    assert len(changes_1) == 1
    assert changes_1[0].path == "app/auth.py"
    assert "verify(): pass" in changes_1[0].content

    # Case 2: Direct Python code block with no JSON structure
    raw_markdown = (
        "I have updated the code to check for expired tokens:\n"
        "```python\n"
        "def verify_token(token: str) -> bool:\n"
        '    if token == "expired":\n'
        "        return False\n"
        "    return True\n"
        "```\n"
    )

    changes_2 = parse_llm_code_response(
        raw_text=raw_markdown,
        provider_name="gemini",
        request=request,
    )
    assert len(changes_2) == 1
    assert changes_2[0].path == "app/auth.py"
    assert changes_2[0].change_type == ChangeType.MODIFY
    assert 'token == "expired"' in changes_2[0].content

    # Case 3: Multiple file fences with path markers
    multi_file_markdown = (
        "Here are the changes:\n"
        "```python:app/auth.py\n"
        "def verify_token(): return False\n"
        "```\n\n"
        "```python:app/tokens.py\n"
        "def generate_token(): return 'tok'\n"
        "```\n"
    )
    multi_request = GenerationRequest(
        generation_id="GEN-PARSE-02",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py", "app/tokens.py"],
    )
    changes_3 = parse_llm_code_response(
        raw_text=multi_file_markdown,
        provider_name="gemini",
        request=multi_request,
    )
    assert len(changes_3) == 2
    assert {c.path for c in changes_3} == {"app/auth.py", "app/tokens.py"}


@pytest.mark.anyio
async def test_token_tracking_in_generation_result(
    tmp_path: Any,
    sample_plan: ImplementationPlan,
) -> None:
    """Verify provider token metadata is tracked and exposed in GenerationResult."""
    # Create sample repository file
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    auth_file = repo_dir / "app" / "auth.py"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text("def verify_token(token: str):\n    return True\n")

    def mock_handler(request: httpx.Request) -> httpx.Response:
        resp_data = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "changes": [
                                            {
                                                "path": "app/auth.py",
                                                "change_type": "modify",
                                                "content": (
                                                    "def verify_token(token: str):\n"
                                                    "    return token != 'expired'\n"
                                                ),
                                            }
                                        ]
                                    }
                                )
                            }
                        ]
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 250,
                "candidatesTokenCount": 110,
                "totalTokenCount": 360,
            },
        }
        return httpx.Response(200, json=resp_data)

    transport = httpx.MockTransport(mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = GeminiCodeGenerationProvider(
            api_key="test-key",
            http_client=client,
        )

        service = GenerationService()
        # Override service generator provider
        service.generator.provider = provider

        payload = CreateGenerationRequest(
            repository_path=str(repo_dir),
            plan=sample_plan,
        )

        result = await service.generate_code(payload)
        assert result.status.value in ("validated", "generated")
        assert result.usage_metadata is not None
        assert "tokens" in result.usage_metadata
        tokens = result.usage_metadata["tokens"]
        assert tokens["prompt_tokens"] == 250
        assert tokens["completion_tokens"] == 110
        assert tokens["total_tokens"] == 360


@pytest.mark.anyio
async def test_openai_provider_header_auth_and_usage(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify OpenAI provider uses Bearer token auth and extracts token usage."""
    captured_requests: list[httpx.Request] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        resp_data = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "changes": [
                                    {
                                        "path": "app/auth.py",
                                        "change_type": "modify",
                                        "content": "def verify(): return True\n",
                                    }
                                ]
                            }
                        )
                    }
                }
            ],
            "usage": {
                "prompt_tokens": 140,
                "completion_tokens": 60,
                "total_tokens": 200,
            },
        }
        return httpx.Response(200, json=resp_data)

    transport = httpx.MockTransport(mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = OpenAICodeGenerationProvider(
            api_key="sk-test-openai-key",
            model="gpt-4o",
            http_client=client,
        )

        request = GenerationRequest(
            generation_id="GEN-OAI-01",
            plan=sample_plan,
            repository_path="/workspace/test",
            permitted_files=["app/auth.py"],
        )

        changes = await provider.generate(request, {"prompt": "Generate auth code."})
        assert len(changes) == 1
        assert captured_requests[0].headers.get("Authorization") == (
            "Bearer sk-test-openai-key"
        )
        assert provider.last_usage == {
            "prompt_tokens": 140,
            "completion_tokens": 60,
            "total_tokens": 200,
        }


def test_provider_factory_resolution() -> None:
    """Verify ProviderFactory resolves mock, gemini, and openai cleanly."""
    mock_prov = ProviderFactory.create("mock")
    assert isinstance(mock_prov, MockCodeGenerationProvider)
    assert mock_prov.provider_type == "mock"

    gemini_prov = ProviderFactory.create("gemini", api_key="dummy-gemini")
    assert isinstance(gemini_prov, GeminiCodeGenerationProvider)
    assert gemini_prov.provider_type == "gemini"

    openai_prov = ProviderFactory.create("openai", api_key="dummy-openai")
    assert isinstance(openai_prov, OpenAICodeGenerationProvider)
    assert openai_prov.provider_type == "openai"

    get_prov_res = get_provider("mock")
    assert get_prov_res.provider_type == "mock"

    with pytest.raises(ValueError, match="Unsupported provider type"):
        ProviderFactory.create("anthropic-unsupported")


@pytest.mark.skipif(
    os.environ.get("AGENTFORGE_LIVE_INTEGRATION_TESTS") != "true"
    or not os.environ.get("GEMINI_API_KEY"),
    reason=(
        "Live Gemini integration test requires AGENTFORGE_LIVE_INTEGRATION_TESTS=true "
        "and GEMINI_API_KEY"
    ),
)
@pytest.mark.anyio
async def test_live_gemini_integration(sample_plan: ImplementationPlan) -> None:
    """Optional live test validating integration against Google Gemini endpoint."""
    provider = GeminiCodeGenerationProvider()
    request = GenerationRequest(
        generation_id="GEN-LIVE-01",
        plan=sample_plan,
        repository_path=".",
        permitted_files=["app/auth.py"],
    )
    changes = await provider.generate(
        request,
        {
            "prompt": (
                "Update auth.py to reject token 'expired'. Return JSON with changes."
            )
        },
    )
    assert len(changes) > 0
    assert provider.last_usage is not None


@pytest.mark.skipif(
    os.environ.get("AGENTFORGE_LIVE_INTEGRATION_TESTS") != "true"
    or not os.environ.get("OPENAI_API_KEY"),
    reason=(
        "Live OpenAI integration test requires AGENTFORGE_LIVE_INTEGRATION_TESTS=true "
        "and OPENAI_API_KEY"
    ),
)
@pytest.mark.anyio
async def test_live_openai_integration(sample_plan: ImplementationPlan) -> None:
    """Optional live test validating integration against OpenAI endpoint."""
    provider = OpenAICodeGenerationProvider()
    request = GenerationRequest(
        generation_id="GEN-LIVE-OAI-01",
        plan=sample_plan,
        repository_path=".",
        permitted_files=["app/auth.py"],
    )
    changes = await provider.generate(
        request,
        {
            "prompt": (
                "Update auth.py to reject token 'expired'. Return JSON with changes."
            )
        },
    )
    assert len(changes) > 0
    assert provider.last_usage is not None


def test_effective_ai_provider_resolution() -> None:
    """Verify effective_ai_provider resolves fallback to AI_PROVIDER."""
    from backend.app.core.config import settings

    orig_ai = settings.AI_PROVIDER
    orig_gen = settings.GENERATION_PROVIDER
    try:
        settings.AI_PROVIDER = "gemini"
        settings.GENERATION_PROVIDER = "mock"
        assert settings.effective_ai_provider == "gemini"

        settings.AI_PROVIDER = "openai"
        settings.GENERATION_PROVIDER = "mock"
        assert settings.effective_ai_provider == "openai"

        settings.AI_PROVIDER = "mock"
        settings.GENERATION_PROVIDER = "openai"
        assert settings.effective_ai_provider == "openai"

        settings.AI_PROVIDER = "mock"
        settings.GENERATION_PROVIDER = "mock"
        assert settings.effective_ai_provider == "mock"
    finally:
        settings.AI_PROVIDER = orig_ai
        settings.GENERATION_PROVIDER = orig_gen


def test_code_generator_and_repair_engine_wiring() -> None:
    """Verify CodeGenerator and repair engine default to effective_ai_provider."""
    from backend.app.core.config import settings
    from backend.app.debugging.repair_engine import RepairProposalEngine
    from backend.app.generation.generator import CodeGenerator

    orig_ai = settings.AI_PROVIDER
    orig_gen = settings.GENERATION_PROVIDER
    try:
        settings.AI_PROVIDER = "mock"
        settings.GENERATION_PROVIDER = "mock"
        gen = CodeGenerator()
        assert isinstance(gen.provider, MockCodeGenerationProvider)

        repair_engine = RepairProposalEngine()
        assert isinstance(repair_engine.provider, MockCodeGenerationProvider)
    finally:
        settings.AI_PROVIDER = orig_ai
        settings.GENERATION_PROVIDER = orig_gen


@pytest.mark.anyio
async def test_mock_provider_works_without_credentials(
    sample_plan: ImplementationPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify mock provider operates cleanly without any AI credentials configured."""
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", None)
    monkeypatch.setattr(settings, "AI_PROVIDER", "mock")
    monkeypatch.setattr(settings, "GENERATION_PROVIDER", "mock")

    provider = MockCodeGenerationProvider()
    assert provider.provider_type == "mock"

    request = GenerationRequest(
        generation_id="GEN-MOCK-CRED-01",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
    )
    changes = await provider.generate(
        request, {"prompt": "Implement token validation."}
    )
    assert len(changes) >= 1
    assert any(c.path == "app/auth.py" for c in changes)

    # Verify factory and helper resolution without credentials
    factory_prov = ProviderFactory.create("mock")
    assert isinstance(factory_prov, MockCodeGenerationProvider)
    get_prov = get_provider("mock")
    assert isinstance(get_prov, MockCodeGenerationProvider)


def test_gemini_provider_refuses_to_initialize_without_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Gemini provider fails fast if no API key is provided or configured."""
    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)

    # 1. Explicitly None
    with pytest.raises(ValueError, match="Gemini API key is not configured"):
        GeminiCodeGenerationProvider(api_key=None)

    # 2. Empty string
    with pytest.raises(ValueError, match="Gemini API key is not configured"):
        GeminiCodeGenerationProvider(api_key="")

    # 3. Whitespace string
    with pytest.raises(ValueError, match="Gemini API key is not configured"):
        GeminiCodeGenerationProvider(api_key="   \t\n")

    # 4. Via ProviderFactory without key
    with pytest.raises(ValueError, match="Gemini API key is not configured"):
        ProviderFactory.create("gemini")


def test_gemini_provider_initializes_with_mocked_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Gemini provider accepts str, SecretStr, or settings.GEMINI_API_KEY."""
    from pydantic import SecretStr

    from backend.app.core.config import settings

    # 1. Plain string
    p1 = GeminiCodeGenerationProvider(api_key="mocked-plain-key-12345")
    assert p1.provider_type == "gemini"
    assert p1._api_key == "mocked-plain-key-12345"
    assert p1.model == settings.GEMINI_MODEL

    # 2. SecretStr
    p2 = GeminiCodeGenerationProvider(api_key=SecretStr("mocked-secret-str-67890"))
    assert p2._api_key == "mocked-secret-str-67890"

    # 3. Via settings.GEMINI_API_KEY
    monkeypatch.setattr(
        settings, "GEMINI_API_KEY", SecretStr("settings-mocked-key-abcde")
    )
    p3 = GeminiCodeGenerationProvider()
    assert p3._api_key == "settings-mocked-key-abcde"


@pytest.mark.anyio
async def test_gemini_successful_response_handling(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify Gemini provider processes SDK response and tracks token usage."""
    from unittest.mock import AsyncMock, MagicMock

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "changes": [
                {
                    "path": "app/auth.py",
                    "change_type": "modify",
                    "content": "def verify_token(): return True\n",
                    "task_ids": ["TASK-001"],
                    "requirement_ids": ["REQ-1"],
                }
            ]
        }
    )
    mock_response.candidates = [MagicMock()]
    mock_response.usage_metadata = MagicMock(
        prompt_token_count=150,
        candidates_token_count=60,
        total_token_count=210,
    )
    mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)

    provider = GeminiCodeGenerationProvider(
        api_key="mocked-gemini-key",
        client=mock_client,
    )
    request = GenerationRequest(
        generation_id="GEN-SUCCESS-01",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
    )

    changes = await provider.generate(request, {"prompt": "Generate token auth."})
    assert len(changes) == 1
    assert changes[0].path == "app/auth.py"
    assert changes[0].change_type == ChangeType.MODIFY
    assert "def verify_token(): return True" in changes[0].content
    assert provider.last_usage == {
        "prompt_tokens": 150,
        "completion_tokens": 60,
        "total_tokens": 210,
    }


@pytest.mark.anyio
async def test_gemini_auth_error_no_retry(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify HTTP 401/403 authentication failures fail immediately without retrying."""
    from unittest.mock import AsyncMock, MagicMock

    from google.genai.errors import ClientError

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(
        side_effect=ClientError(
            code=401,
            response_json={"error": {"code": 401, "message": "API key invalid"}},
        )
    )

    provider = GeminiCodeGenerationProvider(
        api_key="bad-api-key",
        max_attempts=3,
        initial_delay=0.001,
        client=mock_client,
    )
    request = GenerationRequest(
        generation_id="GEN-AUTH-FAIL-01",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
    )

    with pytest.raises(
        RuntimeError, match="Gemini API authentication failed \\(HTTP 401\\)"
    ):
        await provider.generate(request, {"prompt": "Fix token."})

    # CRITICAL: Exactly 1 call made, no retries on auth failure
    assert mock_client.aio.models.generate_content.call_count == 1


@pytest.mark.anyio
async def test_gemini_rate_limit_handling(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify HTTP 429 rate limit errors trigger backoff retry and succeed on retry."""
    from unittest.mock import AsyncMock, MagicMock

    from google.genai.errors import ClientError

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "changes": [
                {
                    "path": "app/auth.py",
                    "change_type": "modify",
                    "content": "# Patched after rate limit\n",
                }
            ]
        }
    )
    mock_response.candidates = [MagicMock()]
    mock_response.usage_metadata = MagicMock(
        prompt_token_count=100, candidates_token_count=40, total_token_count=140
    )

    # First call fails with 429, second call succeeds
    mock_client.aio.models.generate_content = AsyncMock(
        side_effect=[
            ClientError(
                code=429,
                response_json={"error": {"code": 429, "message": "Quota exceeded"}},
            ),
            mock_response,
        ]
    )

    provider = GeminiCodeGenerationProvider(
        api_key="mocked-gemini-key",
        max_attempts=3,
        initial_delay=0.001,
        backoff_factor=1.5,
        client=mock_client,
    )
    request = GenerationRequest(
        generation_id="GEN-429-01",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
    )

    changes = await provider.generate(request, {"prompt": "Patch token auth."})
    assert mock_client.aio.models.generate_content.call_count == 2
    assert len(changes) == 1
    assert "Patched after rate limit" in changes[0].content


@pytest.mark.anyio
async def test_gemini_timeout_handling_and_bounded_retries(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify network timeouts are retried up to max_attempts and bounded safely."""
    from unittest.mock import AsyncMock, MagicMock

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(
        side_effect=httpx.ReadTimeout("Read timed out after 30s")
    )

    provider = GeminiCodeGenerationProvider(
        api_key="mocked-gemini-key",
        max_attempts=3,
        initial_delay=0.001,
        client=mock_client,
    )
    request = GenerationRequest(
        generation_id="GEN-TIMEOUT-01",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
    )

    with pytest.raises(RuntimeError, match="Gemini API network error: ReadTimeout"):
        await provider.generate(request, {"prompt": "Patch auth."})

    assert mock_client.aio.models.generate_content.call_count == 3


@pytest.mark.anyio
async def test_gemini_retry_limits(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify transient 5xx errors stop retrying after max_attempts."""
    from unittest.mock import AsyncMock, MagicMock

    from google.genai.errors import ServerError

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(
        side_effect=ServerError(
            code=503,
            response_json={"error": {"code": 503, "message": "Service Unavailable"}},
        )
    )

    provider = GeminiCodeGenerationProvider(
        api_key="mocked-gemini-key",
        max_attempts=4,
        initial_delay=0.001,
        client=mock_client,
    )
    request = GenerationRequest(
        generation_id="GEN-RETRY-LIMIT-01",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
    )

    with pytest.raises(RuntimeError, match="Gemini API error \\(HTTP 503\\)"):
        await provider.generate(request, {"prompt": "Patch auth."})

    assert mock_client.aio.models.generate_content.call_count == 4


@pytest.mark.anyio
async def test_gemini_no_silent_fallback_to_mock(
    sample_plan: ImplementationPlan,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify failing Gemini provider NEVER silently falls back to mock results."""
    from unittest.mock import AsyncMock, MagicMock

    from google.genai.errors import ClientError
    from pydantic import SecretStr

    from backend.app.core.config import settings

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    auth_file = repo_dir / "app" / "auth.py"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text("def verify(): return False\n")

    monkeypatch.setattr(settings, "AI_PROVIDER", "gemini")
    monkeypatch.setattr(settings, "GENERATION_PROVIDER", "mock")
    monkeypatch.setattr(
        settings, "GEMINI_API_KEY", SecretStr("test-failing-gemini-key")
    )

    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(
        side_effect=ClientError(
            code=401,
            response_json={"error": {"code": 401, "message": "Unauthorized"}},
        )
    )

    service = GenerationService()
    service.generator.provider = GeminiCodeGenerationProvider(
        api_key="test-failing-gemini-key",
        client=mock_client,
    )

    payload = CreateGenerationRequest(
        repository_path=str(repo_dir),
        plan=sample_plan,
    )

    result = await service.generate_code(payload)
    assert result.status.value == "failed"
    assert result.errors is not None and len(result.errors) > 0
    assert any("Gemini API authentication failed" in err for err in result.errors)
    assert len(result.changes) == 0


@pytest.mark.anyio
async def test_gemini_api_key_redaction(
    sample_plan: ImplementationPlan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify raw API keys are never exposed in exceptions, tracebacks, or prompts."""
    from unittest.mock import AsyncMock, MagicMock

    from pydantic import SecretStr

    from backend.app.core.config import settings
    from backend.app.generation.prompts import build_generation_prompt

    dummy_secret = "super-secret-gemini-token-xyz-12345"  # noqa: S105
    mock_client = MagicMock()
    mock_client.aio.models.generate_content = AsyncMock(
        side_effect=Exception(f"Failed with key {dummy_secret} in connection uri")
    )

    provider = GeminiCodeGenerationProvider(
        api_key=dummy_secret,
        max_attempts=1,
        client=mock_client,
    )
    request = GenerationRequest(
        generation_id="GEN-REDACT-01",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
    )

    with pytest.raises(RuntimeError) as exc_info:
        await provider.generate(request, {"prompt": "Generate code."})

    # The raw secret MUST be redacted from the exception message
    err_msg = str(exc_info.value)
    assert dummy_secret not in err_msg
    assert "[REDACTED]" in err_msg

    # Verify secret is also redacted from generation prompt construction
    monkeypatch.setattr(settings, "GEMINI_API_KEY", SecretStr(dummy_secret))
    from backend.app.generation.models import FileContext, SourceContext

    ctx = SourceContext(
        repository_path="/workspace/test",
        target_files={
            "app/auth.py": FileContext(
                path="app/auth.py",
                change_type=ChangeType.MODIFY,
                original_content=f"// Context leaking {dummy_secret}",
            )
        },
        reference_files={},
    )
    built_prompt = build_generation_prompt(sample_plan, ctx)
    assert dummy_secret not in built_prompt
    assert "[REDACTED_SECRET]" in built_prompt


def test_no_gemini_key_passed_to_broker() -> None:
    """Verify broker gatekeeper and policy reject requests containing GEMINI_API_KEY."""
    from unittest.mock import MagicMock

    from backend.app.execution.broker import (
        ExecutionBrokerRequest,
        SandboxExecutionBroker,
    )
    from backend.app.execution.exceptions import ContainerSecurityError
    from backend.app.execution.gatekeeper import SandboxContainerPayloadValidator

    # 1. SandboxExecutionBroker server policy rejects request containing GEMINI_API_KEY
    req = ExecutionBrokerRequest(
        command=["python3", "-c", "print(1)"],
        environment={"GEMINI_API_KEY": "leaked-secret-gemini-key"},
    )
    broker = SandboxExecutionBroker(docker_client=MagicMock())
    with pytest.raises(
        ContainerSecurityError,
        match="Environment variable 'GEMINI_API_KEY' is prohibited by broker",
    ):
        broker._validate_and_constrain_policy(req)

    # 2. Gatekeeper payload validator rejects container create containing GEMINI_API_KEY
    with pytest.raises(
        ContainerSecurityError,
        match="Environment variable 'GEMINI_API_KEY' is prohibited",
    ):
        SandboxContainerPayloadValidator.validate_docker_api_payload(
            {
                "Image": "agentforge-sandbox:latest",
                "User": "1000:1000",
                "Env": ["GEMINI_API_KEY=leaked-secret-gemini-key"],
                "HostConfig": {
                    "Privileged": False,
                    "ReadonlyRootfs": True,
                },
            }
        )


def test_no_gemini_key_passed_to_sandbox(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify policy strips GEMINI_API_KEY and patch validator rejects leaked keys."""
    from pydantic import SecretStr

    from backend.app.core.config import settings
    from backend.app.execution.models import ExecutionPolicy
    from backend.app.execution.policy import ExecutionPolicyEnforcer
    from backend.app.generation.models import GeneratedFileChange, SourceContext
    from backend.app.generation.validator import PatchValidator
    from backend.app.planning.models import ImplementationPlan

    # 1. ExecutionPolicyEnforcer sanitizes GEMINI_API_KEY out of container environment
    raw_env = {
        "GEMINI_API_KEY": "forbidden-secret-in-env",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "PYTHONPATH": "/workspace",
    }
    sanitized = ExecutionPolicyEnforcer.sanitize_environment(
        raw_env, policy=ExecutionPolicy()
    )
    assert "GEMINI_API_KEY" not in sanitized
    assert "PATH" in sanitized

    # 2. PatchValidator rejects proposed changes containing GEMINI_API_KEY
    test_key = "gemini-api-key-leak-check-99999"  # noqa: S105
    monkeypatch.setattr(settings, "GEMINI_API_KEY", SecretStr(test_key))

    validator = PatchValidator()
    plan = ImplementationPlan(
        id="PLAN-LEAK-01",
        objective="Security test",
        summary="Test leak rejection",
        files_to_modify=[],
        files_to_create=[],
        tasks=[],
    )
    ctx = SourceContext(
        repository_path=str(tmp_path),
        target_files={},
        reference_files={},
    )
    leaked_change = GeneratedFileChange(
        path="app/config.py",
        change_type=ChangeType.CREATE,
        content=f'GEMINI_KEY = "{test_key}"\n',
    )
    validation = validator.validate([leaked_change], plan, ctx)
    assert not validation.valid
    assert any("GEMINI_API_KEY credential leak" in err for err in validation.errors)


def test_gemini_model_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify configurable model selection and propagation to generate_content."""
    from unittest.mock import AsyncMock, MagicMock

    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")

    # Default model
    p_default = GeminiCodeGenerationProvider(api_key="mocked-key")
    assert p_default.model == "gemini-2.5-flash"

    # Custom model via constructor
    p_custom = GeminiCodeGenerationProvider(
        api_key="mocked-key",
        model="gemini-2.5-pro",
    )
    assert p_custom.model == "gemini-2.5-pro"

    # Verify model is passed to generate_content call
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = '{"changes": []}'
    mock_response.candidates = []
    mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)
    p_custom._client = mock_client

    import anyio

    async def _run() -> None:
        from backend.app.generation.models import GenerationRequest
        from backend.app.planning.models import ImplementationPlan

        plan = ImplementationPlan(
            id="P-1",
            objective="O",
            summary="S",
            files_to_modify=[],
            files_to_create=[],
            tasks=[],
        )
        req = GenerationRequest(
            generation_id="G-1",
            plan=plan,
            repository_path="/workspace/test",
            permitted_files=[],
        )
        await p_custom.generate(req, {"prompt": "Test model call."})

    anyio.run(_run)

    mock_client.aio.models.generate_content.assert_called_once()
    kwargs = mock_client.aio.models.generate_content.call_args.kwargs
    assert kwargs.get("model") == "gemini-2.5-pro"


def test_existing_workflows_select_intended_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify workflows and ProviderFactory respect provider selection."""
    from pydantic import SecretStr

    from backend.app.core.config import settings
    from backend.app.debugging.repair_engine import RepairProposalEngine
    from backend.app.generation.generator import CodeGenerator

    orig_ai = settings.AI_PROVIDER
    orig_gen = settings.GENERATION_PROVIDER
    orig_key = settings.GEMINI_API_KEY
    orig_oai_key = settings.OPENAI_API_KEY

    try:
        # 1. Default mock provider
        settings.AI_PROVIDER = "mock"
        settings.GENERATION_PROVIDER = "mock"
        gen_mock = CodeGenerator()
        assert isinstance(gen_mock.provider, MockCodeGenerationProvider)
        repair_mock = RepairProposalEngine()
        assert isinstance(repair_mock.provider, MockCodeGenerationProvider)

        # 2. Gemini provider selection
        settings.AI_PROVIDER = "gemini"
        settings.GENERATION_PROVIDER = "mock"
        settings.GEMINI_API_KEY = SecretStr("mocked-gemini-key")
        gen_gemini = CodeGenerator()
        assert isinstance(gen_gemini.provider, GeminiCodeGenerationProvider)
        repair_gemini = RepairProposalEngine()
        assert isinstance(repair_gemini.provider, GeminiCodeGenerationProvider)

        # 3. OpenAI provider selection
        settings.AI_PROVIDER = "openai"
        settings.GENERATION_PROVIDER = "mock"
        settings.OPENAI_API_KEY = SecretStr("sk-mocked-openai-key")
        gen_openai = CodeGenerator()
        assert isinstance(gen_openai.provider, OpenAICodeGenerationProvider)
        repair_openai = RepairProposalEngine()
        assert isinstance(repair_openai.provider, OpenAICodeGenerationProvider)

        # 4. GENERATION_PROVIDER override takes precedence over AI_PROVIDER
        settings.AI_PROVIDER = "mock"
        settings.GENERATION_PROVIDER = "gemini"
        gen_override = CodeGenerator()
        assert isinstance(gen_override.provider, GeminiCodeGenerationProvider)
    finally:
        settings.AI_PROVIDER = orig_ai
        settings.GENERATION_PROVIDER = orig_gen
        settings.GEMINI_API_KEY = orig_key
        settings.OPENAI_API_KEY = orig_oai_key


def test_gemini_http_options_timeout_conversion() -> None:
    """Verify timeout_seconds is converted to milliseconds for types.HttpOptions."""
    from unittest.mock import patch

    # 1. timeout_seconds=60 -> 60,000 ms, api_version="v1beta"
    with patch("google.genai.Client") as mock_client_cls:
        GeminiCodeGenerationProvider(
            api_key="mocked-gemini-test-key",
            timeout_seconds=60,
        )
        mock_client_cls.assert_called_once()
        opts = mock_client_cls.call_args.kwargs.get("http_options")
        assert opts is not None
        assert opts.api_version == "v1beta"
        assert opts.timeout == 60_000

    # 2. timeout_seconds=30 -> 30,000 ms, api_version="v1beta"
    with patch("google.genai.Client") as mock_client_cls:
        GeminiCodeGenerationProvider(
            api_key="mocked-gemini-test-key",
            timeout_seconds=30,
        )
        opts = mock_client_cls.call_args.kwargs.get("http_options")
        assert opts is not None
        assert opts.api_version == "v1beta"
        assert opts.timeout == 30_000

    # 3. Explicit timeout_seconds=None falls back to settings (60 -> 60000 ms)
    with patch("google.genai.Client") as mock_client_cls:
        GeminiCodeGenerationProvider(
            api_key="mocked-gemini-test-key",
            timeout_seconds=None,
        )
        opts = mock_client_cls.call_args.kwargs.get("http_options")
        assert opts is not None
        assert opts.api_version == "v1beta"
        assert opts.timeout == 60_000

    # 4. Omitting the parameter also falls back to settings (60 -> 60000 ms)
    with patch("google.genai.Client") as mock_client_cls:
        GeminiCodeGenerationProvider(
            api_key="mocked-gemini-test-key",
        )
        opts = mock_client_cls.call_args.kwargs.get("http_options")
        assert opts is not None
        assert opts.api_version == "v1beta"
        assert opts.timeout == 60_000


def test_gemini_http_client_injection_with_timeout_conversion() -> None:
    """Verify HTTP client injection is preserved alongside timeout_ms conversion."""
    from unittest.mock import MagicMock, patch

    custom_http_client = MagicMock(spec=httpx.AsyncClient)
    with patch("google.genai.Client") as mock_client_cls:
        GeminiCodeGenerationProvider(
            api_key="mocked-gemini-test-key",
            timeout_seconds=45,
            http_client=custom_http_client,
        )
        mock_client_cls.assert_called_once()
        opts = mock_client_cls.call_args.kwargs.get("http_options")
        assert opts is not None
        assert opts.api_version == "v1beta"
        assert opts.timeout == 45_000
        assert opts.httpx_async_client is custom_http_client


@pytest.mark.anyio
async def test_gemini_outer_generation_timeout_in_seconds(
    sample_plan: ImplementationPlan,
) -> None:
    """Verify outer generation timeout uses seconds via anyio.fail_after."""
    from unittest.mock import AsyncMock, MagicMock

    import anyio

    mock_client = MagicMock()

    async def slow_generate(*args: Any, **kwargs: Any) -> Any:
        await anyio.sleep(1.2)

    mock_client.aio.models.generate_content = AsyncMock(side_effect=slow_generate)
    provider = GeminiCodeGenerationProvider(
        api_key="mocked-gemini-key",
        max_attempts=1,
        client=mock_client,
    )
    request = GenerationRequest(
        generation_id="GEN-OUTER-TIMEOUT",
        plan=sample_plan,
        repository_path="/workspace/test",
        permitted_files=["app/auth.py"],
        timeout_seconds=1,
    )
    with pytest.raises(TimeoutError, match=r"timed out after 1\.0s"):
        await provider.generate(request, {})


@pytest.mark.anyio
async def test_gemini_default_constructs_owned_httpx_client_and_closes(
    sample_plan: ImplementationPlan,
) -> None:
    """Default construction creates a provider-owned httpx.AsyncClient and closes it."""
    from unittest.mock import AsyncMock, MagicMock, patch

    fake_genai_client = MagicMock()
    fake_genai_client.aio.aclose = AsyncMock()
    fake_genai_client.close = MagicMock()

    with patch("google.genai.Client", return_value=fake_genai_client) as mock_cls:
        provider = ProviderFactory.create(
            "gemini",
            api_key="mocked-gemini-test-key",
        )
        assert isinstance(provider, GeminiCodeGenerationProvider)
        opts = mock_cls.call_args.kwargs.get("http_options")
        assert opts is not None
        assert opts.api_version == "v1beta"
        assert opts.timeout == 60_000
        assert isinstance(opts.httpx_async_client, httpx.AsyncClient)
        assert opts.httpx_async_client is provider._http_client
        assert provider._owns_http_client is True
        assert not opts.httpx_async_client.is_closed

        await provider.aclose()
        assert opts.httpx_async_client.is_closed
        fake_genai_client.aio.aclose.assert_awaited_once()
        fake_genai_client.close.assert_called_once()

        # Idempotent second close
        await provider.aclose()
        fake_genai_client.aio.aclose.assert_awaited_once()

        # Fail closed when generating after explicit close
        req = GenerationRequest(
            generation_id="GEN-CLOSED",
            plan=sample_plan,
            repository_path="/workspace/test",
            permitted_files=["app/auth.py"],
        )
        with pytest.raises(RuntimeError, match="has been closed"):
            await provider.generate(req, {"prompt": "test"})


@pytest.mark.anyio
async def test_gemini_async_context_manager_and_external_client_ownership() -> None:
    """Async context manager closes owned clients but preserves external ones."""
    from unittest.mock import AsyncMock, MagicMock, patch

    fake_genai_client = MagicMock()
    fake_genai_client.aio.aclose = AsyncMock()
    fake_genai_client.close = MagicMock()

    # 1. Provider-owned client closed by `async with`
    with patch("google.genai.Client", return_value=fake_genai_client):
        async with GeminiCodeGenerationProvider(
            api_key="mocked-gemini-test-key"
        ) as owned_provider:
            owned_http = owned_provider._http_client
            assert owned_http is not None
            assert not owned_http.is_closed
        assert owned_http.is_closed

    # 2. Externally owned http_client MUST NOT be closed by provider.aclose()
    async with httpx.AsyncClient() as external_http:
        with patch("google.genai.Client", return_value=fake_genai_client):
            provider = GeminiCodeGenerationProvider(
                api_key="mocked-gemini-test-key",
                http_client=external_http,
            )
            assert provider._owns_http_client is False
            await provider.aclose()
            assert not external_http.is_closed


@pytest.mark.anyio
async def test_gemini_network_error_retries_and_auth_error_fails_fast(
    sample_plan: ImplementationPlan,
) -> None:
    """Network errors retry with backoff and redacted errors; 401 fails fast."""
    secret_key = "secret-gemini-never-log"  # noqa: S105
    net_attempts = 0

    def network_fail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal net_attempts
        net_attempts += 1
        raise httpx.ConnectError(
            f"DNS lookup failed using {secret_key}", request=request
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(network_fail_handler)
    ) as net_client:
        provider = GeminiCodeGenerationProvider(
            api_key=secret_key,
            max_attempts=2,
            initial_delay=0.001,
            http_client=net_client,
        )
        req = GenerationRequest(
            generation_id="GEN-NET-ERR",
            plan=sample_plan,
            repository_path="/workspace/test",
            permitted_files=["app/auth.py"],
        )
        with pytest.raises(RuntimeError, match="Gemini API"):
            await provider.generate(req, {"prompt": "test"})
        assert net_attempts == 2

    auth_attempts = 0

    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal auth_attempts
        auth_attempts += 1
        return httpx.Response(
            401, json={"error": {"message": f"Invalid key {secret_key}"}}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(auth_fail_handler)
    ) as auth_client:
        auth_provider = GeminiCodeGenerationProvider(
            api_key=secret_key,
            max_attempts=3,
            initial_delay=0.001,
            http_client=auth_client,
        )
        with pytest.raises(RuntimeError, match="authentication failed") as exc_info:
            await auth_provider.generate(
                GenerationRequest(
                    generation_id="GEN-AUTH-ERR",
                    plan=sample_plan,
                    repository_path="/workspace/test",
                    permitted_files=["app/auth.py"],
                ),
                {"prompt": "test"},
            )
        assert auth_attempts == 1
        assert secret_key not in str(exc_info.value)


@pytest.mark.anyio
async def test_generation_service_closes_transient_and_default_providers(
    tmp_path: Any,
    sample_plan: ImplementationPlan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GenerationService closes transient per-request providers even on error."""
    from unittest.mock import AsyncMock, MagicMock, patch

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    auth_file = repo_dir / "app" / "auth.py"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text("def verify_token(token: str):\n    return True\n")

    from pydantic import SecretStr

    from backend.app.core.config import settings

    monkeypatch.setattr(settings, "GEMINI_API_KEY", SecretStr("mocked-gemini-key"))

    def fail_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "Forbidden"}})

    owned_http = httpx.AsyncClient(transport=httpx.MockTransport(fail_transport))
    fake_client = MagicMock()
    fake_client.aio.aclose = AsyncMock()
    fake_client.close = MagicMock()
    transient = GeminiCodeGenerationProvider(
        api_key="mocked-gemini-key",
        max_attempts=1,
        http_client=owned_http,
    )
    transient._owns_http_client = True

    service = GenerationService()
    with patch("backend.app.generation.service.get_provider", return_value=transient):
        result = await service.generate_code(
            CreateGenerationRequest(
                repository_path=str(repo_dir),
                plan=sample_plan,
                provider_type="gemini",
            )
        )
    assert result.status.value == "failed"
    assert owned_http.is_closed

    # Default mock provider remains unaffected by aclose / ensure_open
    mock_svc = GenerationService(provider=MockCodeGenerationProvider())
    await mock_svc.aclose()
    mock_svc.ensure_open()
    assert isinstance(mock_svc.generator.provider, MockCodeGenerationProvider)

    # Lifespan shutdown closes route-level owned providers and reopens safely
    from backend.app.api.routes import generation as gen_routes
    from backend.app.main import app, lifespan

    orig_gen_svc = gen_routes.generation_service
    test_owned = GeminiCodeGenerationProvider(api_key="mocked-gemini-key")
    test_http = test_owned._http_client
    assert test_http is not None
    gen_routes.generation_service = GenerationService(provider=test_owned)
    gen_routes.generation_service._owns_default_generator = True
    try:
        async with lifespan(app):
            assert not test_http.is_closed
        assert test_http.is_closed
    finally:
        gen_routes.generation_service = orig_gen_svc


@pytest.mark.anyio
async def test_gemini_aclose_closes_owned_http_even_if_sdk_close_raises() -> None:
    """Owned httpx.AsyncClient closes even when SDK aclose() raises."""
    from unittest.mock import AsyncMock, MagicMock, patch

    failing_sdk = MagicMock()
    failing_sdk.aio.aclose = AsyncMock(side_effect=RuntimeError("sdk close error"))
    failing_sdk.close = MagicMock()

    with patch("google.genai.Client", return_value=failing_sdk):
        provider = GeminiCodeGenerationProvider(api_key="mocked-gemini-key")
        owned_http = provider._http_client
        assert owned_http is not None
        assert not owned_http.is_closed

        with pytest.raises(RuntimeError, match="sdk close error"):
            await provider.aclose()
        assert owned_http.is_closed


@pytest.mark.anyio
async def test_gemini_concurrent_requests_isolate_client_lifecycle(
    tmp_path: Any,
    sample_plan: ImplementationPlan,
) -> None:
    """Concurrent singleton requests share open client; transient override closes."""
    from unittest.mock import patch

    import anyio

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    auth_file = repo_dir / "app" / "auth.py"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text("def verify_token(token: str):\n    return True\n")

    payload_json = json.dumps(
        {
            "changes": [
                {
                    "path": "app/auth.py",
                    "change_type": "modify",
                    "content": "def verify(): return True\n",
                }
            ]
        }
    )

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": payload_json}]}}]},
        )

    shared_http = httpx.AsyncClient(transport=httpx.MockTransport(ok_handler))
    shared_provider = GeminiCodeGenerationProvider(
        api_key="mocked-gemini-key",
        http_client=shared_http,
    )
    shared_provider._owns_http_client = True

    transient_http = httpx.AsyncClient(transport=httpx.MockTransport(ok_handler))
    transient_provider = GeminiCodeGenerationProvider(
        api_key="mocked-gemini-key",
        http_client=transient_http,
    )
    transient_provider._owns_http_client = True

    service = GenerationService(provider=shared_provider)
    results: list[str] = []

    async def run_shared() -> None:
        res = await service.generate_code(
            CreateGenerationRequest(repository_path=str(repo_dir), plan=sample_plan)
        )
        results.append(res.provider_type)

    async def run_transient() -> None:
        res = await service.generate_code(
            CreateGenerationRequest(
                repository_path=str(repo_dir),
                plan=sample_plan,
                provider_type="gemini",
            )
        )
        results.append(f"transient:{res.provider_type}")

    with patch(
        "backend.app.generation.service.get_provider", return_value=transient_provider
    ):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run_shared)
            tg.start_soon(run_shared)
            tg.start_soon(run_transient)

    assert sorted(results) == ["gemini", "gemini", "transient:gemini"]
    assert not shared_http.is_closed
    assert transient_http.is_closed
    await service.aclose()
    assert shared_http.is_closed


def test_debugging_ensure_open_preserves_custom_injected_provider() -> None:
    """DebuggingService.ensure_open() must not clobber externally injected providers."""
    from backend.app.debugging.repair_controller import BoundedRepairController
    from backend.app.debugging.repair_engine import RepairProposalEngine
    from backend.app.debugging.service import DebuggingService

    custom_provider = GeminiCodeGenerationProvider(api_key="mocked-gemini-key")
    custom_provider._closed = True
    engine = RepairProposalEngine(provider=custom_provider)
    dbg_svc = DebuggingService(
        controller=BoundedRepairController(repair_proposal_engine=engine)
    )
    dbg_svc.ensure_open()
    assert dbg_svc.controller.repair_proposal_engine.provider is custom_provider
