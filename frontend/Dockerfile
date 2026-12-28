# Multi-stage non-root build for AgentForge React Frontend
# Build context must be repository root so nginx config can be included:
#   docker build -f frontend/Dockerfile -t agentforge-frontend:latest .

FROM node:24-alpine AS builder
WORKDIR /build

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --ignore-scripts

COPY frontend/ ./
RUN npm run build

FROM nginxinc/nginx-unprivileged:1.27-alpine
USER 101:101

COPY --chown=101:101 deploy/nginx/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY --chown=101:101 deploy/nginx/agentforge.conf /etc/nginx/conf.d/default.conf
COPY --from=builder --chown=101:101 /build/dist /usr/share/nginx/html

EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
