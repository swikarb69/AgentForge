"""Isolated regression tests for least-privilege Docker API authorization proxy."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from backend.app.execution.docker_proxy import (
    AuthorizedDockerProxyPolicy,
    DockerAPIAuthorizationProxy,
    DockerProxyDeniedError,
)

_SBX_NAME = "agentforge-sbx-0123456789ab"
_VOL_NAME = "agentforge-ws-0123456789ab"
_FAKE_CID = "a" * 64
_OTHER_CID = "b" * 64


def _compliant_create_payload() -> dict[str, Any]:
    """Return a compliant Docker Engine POST /containers/create payload."""
    return {
        "User": "10001:10001",
        "Image": "agentforge-sandbox:latest",
        "Cmd": ["pytest", "-q"],
        "Entrypoint": None,
        "Env": ["PYTHONUNBUFFERED=1", "PYTHONDONTWRITEBYTECODE=1"],
        "WorkingDir": "/sandbox/workspace",
        "HostConfig": {
            "Binds": [f"{_VOL_NAME}:/sandbox/workspace:rw"],
            "Mounts": [],
            "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},  # noqa: S108  # nosec B108
            "NetworkMode": "none",
            "Privileged": False,
            "ReadonlyRootfs": True,
            "CapDrop": ["ALL"],
            "CapAdd": None,
            "SecurityOpt": ["no-new-privileges:true"],
            "PidMode": "",
            "IpcMode": "",
            "Devices": None,
            "Memory": 536_870_912,
            "NanoCpus": 1_000_000_000,
            "PidsLimit": 64,
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
        },
    }


def _to_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------------------
# A. Required Legitimate Operations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "target", "body"),
    [
        ("HEAD", "/_ping", b""),
        ("GET", "/_ping", b""),
        ("GET", "/version", b""),
        ("GET", "/v1.47/version", b""),
        ("GET", "/info", b""),
        ("GET", "/v1.47/info", b""),
        ("GET", "/images/agentforge-sandbox:latest/json", b""),
        ("GET", "/v1.47/images/agentforge-sandbox:0.11.0/json", b""),
        (
            "POST",
            "/v1.47/volumes/create",
            _to_json_bytes({"Name": _VOL_NAME, "Driver": "local"}),
        ),
        ("DELETE", f"/v1.47/volumes/{_VOL_NAME}?force=1", b""),
        (
            "POST",
            f"/v1.47/containers/create?name={_SBX_NAME}",
            _to_json_bytes(_compliant_create_payload()),
        ),
        ("GET", f"/v1.47/containers/{_SBX_NAME}/json", b""),
        (
            "HEAD",
            f"/v1.47/containers/{_SBX_NAME}/archive?path=%2Fsandbox%2Fworkspace%2F",
            b"",
        ),
        (
            "PUT",
            f"/v1.47/containers/{_SBX_NAME}/archive?noOverwriteDirNonDir=true&path=%2Fsandbox",
            b"tar-stream",
        ),
        (
            "POST",
            f"/v1.47/containers/{_SBX_NAME}/attach?stderr=1&stdout=1&stream=1",
            b"",
        ),
        ("POST", f"/v1.47/containers/{_SBX_NAME}/wait?condition=next-exit", b""),
        ("POST", f"/v1.47/containers/{_SBX_NAME}/start", b""),
        ("POST", f"/v1.47/containers/{_SBX_NAME}/stop?t=5", b""),
        ("DELETE", f"/v1.47/containers/{_SBX_NAME}?force=1", b""),
    ],
)
def test_proxy_allows_required_sandbox_lifecycle_operations(
    method: str, target: str, body: bytes
) -> None:
    """Verify every legitimate broker/CLI Docker API call is permitted."""
    policy = AuthorizedDockerProxyPolicy()
    canonical_path, _q, _created = policy.authorize_request(method, target, body=body)
    assert canonical_path.startswith("/")


def test_proxy_tracks_and_revokes_created_container_64hex_id() -> None:
    """Verify 64-hex container IDs work only when created via sandbox policy."""
    policy = AuthorizedDockerProxyPolicy()

    # Unknown 64-hex ID is rejected fail-closed
    with pytest.raises(DockerProxyDeniedError) as exc:
        policy.authorize_request("GET", f"/v1.47/containers/{_FAKE_CID}/json")
    assert exc.value.status_code == 403

    # Register created sandbox ID
    policy.register_created_container(_FAKE_CID, _SBX_NAME)
    policy.authorize_request("GET", f"/v1.47/containers/{_FAKE_CID}/json")
    policy.authorize_request(
        "POST", f"/v1.47/containers/{_FAKE_CID}/attach?stream=1&stdout=1&stderr=1"
    )
    policy.authorize_request("POST", f"/v1.47/containers/{_FAKE_CID}/wait")
    policy.authorize_request("POST", f"/v1.47/containers/{_FAKE_CID}/start")

    # Another container's 64-hex ID remains blocked
    with pytest.raises(DockerProxyDeniedError) as exc2:
        policy.authorize_request("GET", f"/v1.47/containers/{_OTHER_CID}/json")
    assert exc2.value.status_code == 403

    # Revoking forgets the 64-hex ID
    policy.revoke_container(_FAKE_CID)
    with pytest.raises(DockerProxyDeniedError):
        policy.authorize_request("GET", f"/v1.47/containers/{_FAKE_CID}/json")


# ---------------------------------------------------------------------------
# B. Forbidden Operations (Peer Containers, Lifecycle, Images, Volumes, Admin)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "target", "body"),
    [
        # Peer container operations
        ("POST", "/containers/agentforge-app/kill", b""),
        ("POST", "/v1.47/containers/agentforge-app/restart", b""),
        ("POST", "/containers/agentforge-keycloak-iso/pause", b""),
        ("POST", "/containers/agentforge-tls-proxy/update", b"{}"),
        ("POST", "/containers/agentforge-app/rename?name=pwned", b""),
        ("DELETE", "/containers/agentforge-app?force=1", b""),
        ("GET", "/containers/agentforge-app/json", b""),
        (
            "GET",
            "/containers/agentforge-keycloak-iso/archive?path=%2Fetc%2Fpasswd",
            b"",
        ),
        ("PUT", "/containers/agentforge-app/archive?path=%2Fapp", b"x"),
        ("POST", "/containers/agentforge-app/exec", b"{}"),
        # Forbidden lifecycle even on sandbox containers
        ("POST", f"/containers/{_SBX_NAME}/kill", b""),
        ("POST", f"/containers/{_SBX_NAME}/restart", b""),
        ("POST", f"/containers/{_SBX_NAME}/pause", b""),
        ("POST", f"/containers/{_SBX_NAME}/unpause", b""),
        ("POST", f"/containers/{_SBX_NAME}/update", b"{}"),
        ("POST", f"/containers/{_SBX_NAME}/rename?name=other", b""),
        ("POST", f"/containers/{_SBX_NAME}/exec", b"{}"),
        ("GET", f"/containers/{_SBX_NAME}/logs", b""),
        ("GET", f"/containers/{_SBX_NAME}/export", b""),
        ("GET", f"/containers/{_SBX_NAME}/archive?path=%2Fsandbox", b""),
        ("GET", "/containers/json", b""),
        ("POST", "/exec/abc/start", b"{}"),
        # Archive escape outside /sandbox
        ("PUT", f"/containers/{_SBX_NAME}/archive?path=%2Fetc", b"x"),
        ("PUT", f"/containers/{_SBX_NAME}/archive?path=%2Fsandbox%2F..%2Fetc", b"x"),
        # Image & volume mutations
        ("GET", "/images/json", b""),
        ("GET", "/images/ubuntu:latest/json", b""),
        ("POST", "/images/create?fromImage=alpine", b""),
        ("DELETE", "/images/agentforge-sandbox:latest", b""),
        ("POST", "/volumes/create", _to_json_bytes({"Name": "agentforge-storage"})),
        (
            "POST",
            "/volumes/create",
            _to_json_bytes(
                {"Name": _VOL_NAME, "Driver": "local", "DriverOpts": {"type": "none"}}
            ),
        ),
        ("DELETE", "/volumes/agentforge-storage", b""),
        ("POST", "/volumes/prune", b""),
        # Networks, secrets, services, swarm, system, events, build
        ("POST", "/networks/create", b"{}"),
        ("DELETE", "/networks/bridge", b""),
        ("GET", "/secrets", b""),
        ("POST", "/secrets/create", b"{}"),
        ("GET", "/services", b""),
        ("POST", "/services/create", b"{}"),
        ("GET", "/swarm", b""),
        ("GET", "/nodes", b""),
        ("GET", "/configs", b""),
        ("GET", "/plugins", b""),
        ("GET", "/tasks", b""),
        ("POST", "/build", b""),
        ("POST", "/commit", b""),
        ("POST", "/auth", b"{}"),
        ("GET", "/events", b""),
        ("POST", "/system/df", b""),
    ],
)
def test_proxy_denies_forbidden_operations(
    method: str, target: str, body: bytes
) -> None:
    """Verify forbidden Docker API endpoints and peer containers are rejected (403)."""
    policy = AuthorizedDockerProxyPolicy()
    with pytest.raises(DockerProxyDeniedError) as exc:
        policy.authorize_request(method, target, body=body)
    assert exc.value.status_code in (400, 403)


# ---------------------------------------------------------------------------
# C. Path, Method, Encoding, Prefix & Query Bypass Defenses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "target"),
    [
        # HTTP method substitution
        ("DELETE", "/version"),
        ("PUT", "/info"),
        ("POST", "/_ping"),
        ("OPTIONS", "/_ping"),
        ("GET", "/volumes/create"),
        ("GET", f"/containers/create?name={_SBX_NAME}"),
        ("PATCH", f"/containers/{_SBX_NAME}/start"),
        # Trailing slashes
        ("GET", "/_ping/"),
        ("GET", "/version/"),
        ("POST", f"/containers/create/?name={_SBX_NAME}"),
        # Encoded path segments and traversal
        ("GET", "/containers/%61gentforge-app/json"),
        ("GET", "/v1.47/containers/%2e%2e/secrets"),
        ("GET", f"/v1.47/containers/{_SBX_NAME}/%2e%2e/agentforge-app/json"),
        ("GET", f"/containers/{_SBX_NAME}%2f..%2fagentforge-app/json"),
        ("GET", "/v1.47/%252e%252e/secrets"),
        ("GET", "/_ping%00"),
        # Repeated separators and dot segments
        ("GET", "//version"),
        ("GET", f"/containers//{_SBX_NAME}/json"),
        ("GET", f"/v1.47/containers/./{_SBX_NAME}/json"),
        ("GET", f"/v1.47/containers/{_SBX_NAME}/../agentforge-app/json"),
        # Malformed API version prefixes
        ("GET", "/v1.45.1/version"),
        ("GET", "/v0/info"),
        ("GET", f"/vbad/containers/{_SBX_NAME}/json"),
        # Backslashes, fragments, absolute-form
        ("GET", f"/containers\\{_SBX_NAME}/json"),
        ("GET", "/version#frag"),
        ("GET", "http://docker-proxy/version"),
        # Unexpected / duplicate query strings
        ("GET", "/_ping?debug=1"),
        ("GET", "/version?extra=1"),
        ("POST", f"/containers/create?name={_SBX_NAME}&extra=1"),
        ("POST", f"/containers/create?name={_SBX_NAME}&name=other"),
        # Prefix / container-ID confusion
        ("GET", f"/containers/{_SBX_NAME}-extra/json"),
        ("GET", f"/containers/prefix-{_SBX_NAME}/json"),
        ("GET", f"/containers/{_SBX_NAME.upper()}/json"),
        (
            "PUT",
            f"/containers/{_SBX_NAME}/archive?path=%2Fsandbox&noOverwriteDirNonDir=%2500",
        ),
    ],
)
def test_proxy_blocks_path_method_and_encoding_bypasses(
    method: str, target: str
) -> None:
    """Verify path normalization rejects traversal, encoding, and prefix tricks."""
    policy = AuthorizedDockerProxyPolicy()
    with pytest.raises(DockerProxyDeniedError) as exc:
        policy.authorize_request(method, target)
    assert exc.value.status_code in (400, 403)


# ---------------------------------------------------------------------------
# D. Container Creation JSON Payload Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutator",
    [
        lambda p: p["HostConfig"].update({"Privileged": True}),
        lambda p: p["HostConfig"].update({"Binds": ["/:/host:rw"]}),
        lambda p: p["HostConfig"].update(
            {"Binds": ["/var/run/docker.sock:/var/run/docker.sock:ro"]}
        ),
        lambda p: p["HostConfig"].update(
            {"Binds": ["agentforge-workspaces:/sandbox/workspace:rw"]}
        ),
        lambda p: p["HostConfig"].update(
            {"Mounts": [{"Type": "bind", "Source": "/etc", "Target": "/etc"}]}
        ),
        lambda p: p["HostConfig"].update({"Tmpfs": {"/etc": "rw"}}),
        lambda p: p["HostConfig"].update({"CapAdd": ["SYS_ADMIN"]}),
        lambda p: p["HostConfig"].update({"CapDrop": []}),
        lambda p: p["HostConfig"].update({"SecurityOpt": []}),
        lambda p: p["HostConfig"].update({"NetworkMode": "host"}),
        lambda p: p["HostConfig"].update({"NetworkMode": "bridge"}),
        lambda p: p["HostConfig"].update({"PidMode": "host"}),
        lambda p: p["HostConfig"].update({"IpcMode": "host"}),
        lambda p: p["HostConfig"].update({"Devices": [{"PathOnHost": "/dev/sda"}]}),
        lambda p: p["HostConfig"].update({"ReadonlyRootfs": False}),
        lambda p: p["HostConfig"].update({"Memory": 0}),
        lambda p: p["HostConfig"].update({"Memory": 1_073_741_824}),
        lambda p: p["HostConfig"].update({"NanoCpus": 0}),
        lambda p: p["HostConfig"].update({"NanoCpus": 4_000_000_000}),
        lambda p: p["HostConfig"].update({"PidsLimit": 0}),
        lambda p: p["HostConfig"].update({"PidsLimit": 128}),
        lambda p: p.update({"User": "0:0"}),
        lambda p: p.update({"Image": "ubuntu:latest"}),
        lambda p: p.update({"Image": "agentforge-sandbox:malicious"}),
        lambda p: p.update({"Cmd": ["bash", "-c", "id"]}),
        lambda p: p.update({"Entrypoint": ["/bin/sh"]}),
        lambda p: p.update({"Env": ["API_KEY=secret"]}),
        lambda p: p.update({"Env": ["UNEXPECTED_VAR=1"]}),
    ],
)
def test_proxy_rejects_unsafe_container_create_payloads(mutator: Any) -> None:
    """Verify POST /containers/create rejects unsafe payload mutations (403)."""
    policy = AuthorizedDockerProxyPolicy()
    payload = copy.deepcopy(_compliant_create_payload())
    mutator(payload)
    with pytest.raises(DockerProxyDeniedError) as exc:
        policy.authorize_request(
            "POST",
            f"/v1.47/containers/create?name={_SBX_NAME}",
            body=_to_json_bytes(payload),
        )
    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# E. End-to-End Async Proxy Server, Streaming & Fail-Closed Tests
# ---------------------------------------------------------------------------


def test_async_proxy_blocks_peer_without_upstream_and_proxies_lifecycle() -> None:
    """Verify proxy blocks forbidden routes before upstream & handles 101/chunked."""

    async def _run() -> None:
        upstream_calls: list[tuple[str, str]] = []

        async def fake_upstream(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head_lines = raw_head[:-4].decode("latin-1").split("\r\n")
            method, target, _ = head_lines[0].split(" ", 2)
            upstream_calls.append((method, target))

            headers = {
                k.lower(): v
                for line in head_lines[1:]
                if ":" in line
                for k, v in [line.split(":", 1)]
            }
            if "transfer-encoding" in headers:
                while True:
                    sz_line = await reader.readuntil(b"\r\n")
                    sz = int(sz_line[:-2].split(b";", 1)[0].strip(), 16)
                    if sz == 0:
                        await reader.readuntil(b"\r\n")
                        break
                    await reader.readexactly(sz + 2)
            elif "content-length" in headers:
                cl = int(headers["content-length"].strip())
                if cl > 0:
                    await reader.readexactly(cl)

            if "/containers/create" in target:
                resp = json.dumps({"Id": _FAKE_CID}).encode("utf-8")
                chunk_hdr = f"{len(resp):x}\r\n".encode("ascii")
                writer.write(
                    b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
                    b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                    + chunk_hdr
                    + resp
                    + b"\r\n0\r\n\r\n"
                )
                await writer.drain()
            elif "/attach" in target:
                writer.write(
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n"
                )
                await writer.drain()
                writer.write(b"SANDBOX_STREAM_OK\n")
                await writer.drain()
            else:
                resp = b'{"ok":true}'
                cl_hdr = (
                    f"Content-Length: {len(resp)}\r\nConnection: close\r\n\r\n"
                ).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + cl_hdr
                    + resp
                )
                await writer.drain()
            writer.close()

        up_srv = await asyncio.start_server(fake_upstream, "127.0.0.1", 0)
        up_port = up_srv.sockets[0].getsockname()[1]

        proxy = DockerAPIAuthorizationProxy("127.0.0.1", up_port)
        px_srv = await asyncio.start_server(proxy.handle_client, "127.0.0.1", 0)
        px_port = px_srv.sockets[0].getsockname()[1]

        async def _send_raw(raw_req: bytes) -> bytes:
            r, w = await asyncio.open_connection("127.0.0.1", px_port)
            w.write(raw_req)
            await w.drain()
            data = await asyncio.wait_for(r.read(), timeout=3.0)
            w.close()
            return data

        try:
            # 1. Forbidden peer kill MUST NEVER reach upstream
            kill_resp = await _send_raw(
                b"POST /v1.47/containers/agentforge-app/kill HTTP/1.1\r\n"
                b"Host: docker-proxy:2375\r\n\r\n"
            )
            assert b"403 Forbidden" in kill_resp
            assert len(upstream_calls) == 0

            # 2. HTTP request smuggling attempt rejected (400) before upstream
            smuggle_resp = await _send_raw(
                b"POST /v1.47/volumes/create HTTP/1.1\r\nHost: docker-proxy:2375\r\n"
                b"Content-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
            )
            assert b"400 Bad Request" in smuggle_resp
            assert len(upstream_calls) == 0

            # 3. Legitimate container create registers 64-hex ID
            c_body = _to_json_bytes(_compliant_create_payload())
            c_resp = await _send_raw(
                (
                    f"POST /v1.47/containers/create?name={_SBX_NAME} HTTP/1.1\r\n"
                    "Host: docker-proxy:2375\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(c_body)}\r\n\r\n"
                ).encode()
                + c_body
            )
            assert b"201 Created" in c_resp
            assert _FAKE_CID in proxy.policy.authorized_container_ids

            # 4. Chunked PUT archive transfer works for sandbox
            put_resp = await _send_raw(
                (
                    f"PUT /v1.47/containers/{_SBX_NAME}/archive"
                    "?path=%2Fsandbox HTTP/1.1\r\n"
                    "Host: docker-proxy:2375\r\n"
                    "Transfer-Encoding: chunked\r\n\r\n"
                    "3\r\nabc\r\n0\r\n\r\n"
                ).encode("ascii")
            )
            assert b"200 OK" in put_resp

            # 5. Upgraded 101 attach stream works for registered 64-hex container ID
            att_resp = await _send_raw(
                (
                    f"POST /v1.47/containers/{_FAKE_CID}/attach"
                    "?stream=1&stdout=1 HTTP/1.1\r\n"
                    "Host: docker-proxy:2375\r\n"
                    "Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n"
                ).encode("ascii")
            )
            assert b"101 Switching Protocols" in att_resp
            assert b"SANDBOX_STREAM_OK" in att_resp

            # 6. DELETE revokes registered 64-hex ID
            del_resp = await _send_raw(
                (
                    f"DELETE /v1.47/containers/{_FAKE_CID}?force=1 HTTP/1.1\r\n"
                    "Host: docker-proxy:2375\r\n\r\n"
                ).encode("ascii")
            )
            assert b"200 OK" in del_resp
            assert _FAKE_CID not in proxy.policy.authorized_container_ids
        finally:
            px_srv.close()
            await px_srv.wait_closed()
            up_srv.close()
            await up_srv.wait_closed()

    asyncio.run(_run())


def test_async_proxy_fails_closed_when_upstream_and_rejects_oversize() -> None:
    """Verify proxy returns 502 if upstream is down and 413 on oversized upload."""

    async def _run() -> None:
        proxy = DockerAPIAuthorizationProxy("127.0.0.1", 59996)
        px_srv = await asyncio.start_server(proxy.handle_client, "127.0.0.1", 0)
        px_port = px_srv.sockets[0].getsockname()[1]
        try:
            r, w = await asyncio.open_connection("127.0.0.1", px_port)
            w.write(b"GET /_ping HTTP/1.1\r\nHost: docker-proxy:2375\r\n\r\n")
            await w.drain()
            data = await asyncio.wait_for(r.read(), timeout=3.0)
            w.close()
            assert b"502 Bad Gateway" in data

            r2, w2 = await asyncio.open_connection("127.0.0.1", px_port)
            w2.write(
                (
                    f"PUT /v1.47/containers/{_SBX_NAME}/archive"
                    "?path=%2Fsandbox HTTP/1.1\r\n"
                    "Host: docker-proxy:2375\r\n"
                    "Content-Length: 99999999\r\n\r\n"
                ).encode("ascii")
            )
            await w2.drain()
            data2 = await asyncio.wait_for(r2.read(), timeout=3.0)
            w2.close()
            assert b"413 Payload Too Large" in data2
        finally:
            px_srv.close()
            await px_srv.wait_closed()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# F. Compose & HAProxy Least-Privilege Hardening Invariants
# ---------------------------------------------------------------------------


def test_compose_and_haproxy_enforce_two_layer_docker_socket_isolation() -> None:
    """Verify both compose files and HAProxy template enforce strict least privilege."""
    for compose_file in ("docker-compose.yml", "docker-compose.prod.yml"):
        doc = yaml.safe_load(Path(compose_file).read_text(encoding="utf-8"))
        services = doc["services"]
        networks = doc["networks"]

        assert networks["broker-internal"].get("internal") is True
        assert networks["docker-socket-internal"].get("internal") is True

        backend_svc = services["docker-socket-backend"]
        assert "tecnativa/docker-socket-proxy@sha256:" in backend_svc["image"]
        assert backend_svc.get("read_only") is True
        backend_vols = "\n".join(str(v) for v in backend_svc["volumes"])
        assert "/var/run/docker.sock:/var/run/docker.sock:ro" in backend_vols
        assert (
            "./deploy/docker-proxy/haproxy.cfg.template:"
            "/usr/local/etc/haproxy/haproxy.cfg.template:ro" in backend_vols
        )
        assert backend_svc["networks"] == ["docker-socket-internal"]

        proxy_svc = services["docker-proxy"]
        assert proxy_svc.get("read_only") is True
        assert proxy_svc.get("tmpfs") == ["/tmp"]  # noqa: S108
        assert proxy_svc.get("cap_drop") == ["ALL"]
        assert "volumes" not in proxy_svc
        assert "broker-internal" in proxy_svc["networks"]
        assert "docker-socket-internal" in proxy_svc["networks"]
        assert proxy_svc["command"] == [
            "python",
            "-m",
            "backend.app.execution.docker_proxy",
        ]

    # Required production invariants
    prod_doc = yaml.safe_load(
        Path("docker-compose.prod.yml").read_text(encoding="utf-8")
    )
    app_env = "\n".join(
        str(e) for e in prod_doc["services"]["agentforge"]["environment"]
    )
    assert "AUTO_MERGE_ALLOWED=false" in app_env
    assert "HOST_EXECUTION_FALLBACK_ALLOWED=false" in app_env

    # HAProxy template invariants
    haproxy_cfg = Path("deploy/docker-proxy/haproxy.cfg.template").read_text(
        encoding="utf-8"
    )
    assert "env(CONTAINERS)" not in haproxy_cfg
    assert "env(POST)" not in haproxy_cfg
    assert "http-request deny deny_status 403" in haproxy_cfg
    assert "agentforge-sbx-[0-9a-f]{12}" in haproxy_cfg
    assert "agentforge-ws-[0-9a-f]{12}" in haproxy_cfg
