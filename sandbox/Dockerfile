# AgentForge Execution Sandbox Container Foundation
# NOTE: Full sandbox enforcement and secure code execution will be implemented in Sprint 5.
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

WORKDIR /sandbox

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    RUFF_CACHE_DIR=/tmp/.ruff_cache \
    PYTHONPATH=/sandbox/workspace

# Create non-root unprivileged sandbox user
RUN groupadd -g 10001 sandboxuser && \
    useradd -u 10001 -g sandboxuser -m -s /bin/bash sandboxuser

# Install base toolchain for isolated test execution
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    build-essential \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install compatible, pinned verification tools required by PROFILE_COMMAND_MAP
RUN pip install --no-cache-dir \
    pytest==9.0.2 \
    ruff==0.15.1 && \
    mkdir -p /sandbox/workspace && \
    chown -R sandboxuser:sandboxuser /sandbox

USER sandboxuser

CMD ["python3", "-c", "print('AgentForge Sandbox Foundation Ready')"]
