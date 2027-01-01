"""Least-privilege Docker Engine API authorization proxy.

Sits on the internal broker network between ``execution-broker`` and the
Docker socket proxy backend, enforcing strict fail-closed HTTP method, path,
identifier, query-parameter, and JSON container/volume payload validation
before forwarding any request to the upstream Docker API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import re
from collections import OrderedDict
from urllib.parse import parse_qs, unquote

from backend.app.execution.exceptions import ContainerSecurityError
from backend.app.execution.gatekeeper import (
    PROHIBITED_ENV_VARS,
    SandboxContainerPayloadValidator,
)
from backend.app.execution.models import ExecutionPolicy
from backend.app.execution.policy import (
    BrokerServerSecurityPolicy,
    ExecutionPolicyEnforcer,
)

logger = logging.getLogger(__name__)

SANDBOX_CONTAINER_NAME_RE = re.compile(r"^agentforge-sbx-[0-9a-f]{12}$")
SANDBOX_CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{64}$")
SANDBOX_VOLUME_NAME_RE = re.compile(r"^agentforge-ws-[0-9a-f]{12}$")
API_VERSION_SEGMENT_RE = re.compile(r"^v[1-9]\d*\.\d+$")
SAFE_IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
SANDBOX_BIND_RE = re.compile(r"^agentforge-ws-[0-9a-f]{12}:/sandbox/workspace(?::rw)?$")

MAX_REQUEST_TARGET_LEN = 2048
MAX_HEADER_BYTES = 16_384
MAX_CONTROL_BODY_BYTES = 1_048_576
MAX_VOLUME_BODY_BYTES = 65_536
MAX_ARCHIVE_UPLOAD_BYTES = 16_777_216
MAX_TRACKED_CONTAINER_IDS = 1024

_BOOL_STRINGS = frozenset({"0", "1", "true", "false"})
_WAIT_CONDITIONS = frozenset({"not-running", "next-exit", "removed"})
_ALLOWED_ENV_KEYS = frozenset(
    k.upper() for k in BrokerServerSecurityPolicy.ALLOWED_ENV_VARS
)
_ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE"})
_VOLUME_CREATE_KEYS = frozenset({"Name", "Driver", "DriverOpts", "Labels"})
_HOST_CONFIG_DENIED_MODES = frozenset({"host"})


class DockerProxyDeniedError(Exception):
    """Raised when an incoming Docker API request violates proxy policy."""

    def __init__(self, reason: str, status_code: int = 403) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


class AuthorizedDockerProxyPolicy:
    """Stateless + bounded container-ID policy evaluator for Docker Engine API calls."""

    def __init__(self, *, max_tracked_ids: int = MAX_TRACKED_CONTAINER_IDS) -> None:
        self._max_tracked_ids = max_tracked_ids
        self._authorized_container_ids: OrderedDict[str, str] = OrderedDict()

    @property
    def authorized_container_ids(self) -> set[str]:
        """Return snapshot of currently tracked 64-hex sandbox container IDs."""
        return set(self._authorized_container_ids.keys())

    def register_created_container(
        self, container_id: str, container_name: str
    ) -> None:
        """Record an upstream-created sandbox 64-hex container ID."""
        cid = container_id.strip().lower()
        if not SANDBOX_CONTAINER_ID_RE.match(cid):
            return
        if not SANDBOX_CONTAINER_NAME_RE.match(container_name):
            return
        if cid in self._authorized_container_ids:
            self._authorized_container_ids.move_to_end(cid)
        self._authorized_container_ids[cid] = container_name
        while len(self._authorized_container_ids) > self._max_tracked_ids:
            self._authorized_container_ids.popitem(last=False)

    def revoke_container(self, container_ref: str) -> None:
        """Forget a deleted sandbox container reference."""
        ref = container_ref.strip().lower()
        if ref in self._authorized_container_ids:
            self._authorized_container_ids.pop(ref, None)
            return
        for cid, name in list(self._authorized_container_ids.items()):
            if name == ref:
                self._authorized_container_ids.pop(cid, None)

    def _is_authorized_container_ref(self, ref: str) -> bool:
        """True only for sandbox naming pattern or tracked proxy-created IDs."""
        if SANDBOX_CONTAINER_NAME_RE.match(ref):
            return True
        if SANDBOX_CONTAINER_ID_RE.match(ref):
            return ref in self._authorized_container_ids
        return False

    @staticmethod
    def parse_and_normalize_target(
        raw_target: str,
    ) -> tuple[str, dict[str, str]]:
        """Validate raw HTTP request-target and return canonical path and query dict."""
        if not raw_target or len(raw_target) > MAX_REQUEST_TARGET_LEN:
            raise DockerProxyDeniedError(
                "Malformed or oversized Docker API request target.", 400
            )
        if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw_target):
            raise DockerProxyDeniedError(
                "Control or whitespace characters prohibited in request target.", 400
            )
        if "#" in raw_target or "\\" in raw_target:
            raise DockerProxyDeniedError(
                "Fragments or backslashes prohibited in request target.", 400
            )
        if not raw_target.startswith("/"):
            raise DockerProxyDeniedError(
                "Absolute-form or non-root request targets are prohibited.", 400
            )

        if "?" in raw_target:
            path_part, query_part = raw_target.split("?", 1)
            if "?" in query_part:
                raise DockerProxyDeniedError(
                    "Ambiguous multiple query delimiters in request target.", 400
                )
        else:
            path_part, query_part = raw_target, ""

        # Reject percent-encoded bytes in path segments (defeats %2f / %2e / %25 / %00)
        if "%" in path_part:
            raise DockerProxyDeniedError(
                "Percent-encoded bytes are prohibited in Docker API path segments.",
                403,
            )
        if "//" in path_part:
            raise DockerProxyDeniedError(
                "Repeated path separators ('//') are prohibited.", 403
            )
        if path_part != "/" and path_part.endswith("/"):
            raise DockerProxyDeniedError(
                "Trailing slashes are prohibited on Docker API endpoints.", 403
            )

        segments = [seg for seg in path_part.split("/") if seg]
        raw_split = path_part.split("/")[1:]
        if any(seg in ("", ".", "..") for seg in raw_split):
            raise DockerProxyDeniedError(
                "Empty, dot, or traversal path segments are prohibited.", 403
            )

        # Strip optional Docker API version prefix (/v1.45/...)
        if segments and re.match(r"^v[0-9]", segments[0], re.IGNORECASE):
            if not API_VERSION_SEGMENT_RE.match(segments[0]):
                raise DockerProxyDeniedError(
                    f"Malformed Docker API version prefix: '{segments[0]}'.", 403
                )
            segments = segments[1:]

        if not segments:
            raise DockerProxyDeniedError(
                "Docker API endpoint path missing after version prefix.", 403
            )

        canonical_path = "/" + "/".join(segments)

        # Strictly parse query string without allowing traversal or double-encoding
        query_dict: dict[str, str] = {}
        if query_part:
            if "%25" in query_part.lower() or "%00" in query_part.lower():
                raise DockerProxyDeniedError(
                    "Double-encoded or null bytes in query string are prohibited.", 403
                )
            parsed = parse_qs(query_part, keep_blank_values=True, strict_parsing=False)
            for key, values in parsed.items():
                if len(values) != 1:
                    raise DockerProxyDeniedError(
                        f"Duplicate query parameter '{key}' is prohibited.", 400
                    )
                val = values[0]
                if (
                    "\x00" in key
                    or "\x00" in val
                    or ".." in unquote(val).split("/")
                    or "\\" in val
                ):
                    raise DockerProxyDeniedError(
                        f"Unsafe query parameter value for '{key}'.", 403
                    )
                query_dict[key] = val

        return canonical_path, query_dict

    @staticmethod
    def _validate_volume_create_body(raw_body: bytes) -> None:
        """Validate POST /volumes/create JSON payload for per-execution volumes."""
        if not raw_body:
            raise DockerProxyDeniedError(
                "POST /volumes/create requires a JSON payload.", 400
            )
        if len(raw_body) > MAX_VOLUME_BODY_BYTES:
            raise DockerProxyDeniedError(
                "Volume creation payload exceeds maximum allowed size.", 413
            )
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DockerProxyDeniedError(
                f"Invalid JSON in volume creation payload: {exc}", 400
            ) from exc

        if not isinstance(payload, dict):
            raise DockerProxyDeniedError("Volume payload must be a JSON object.", 400)

        extra_keys = set(payload.keys()) - _VOLUME_CREATE_KEYS
        if extra_keys:
            raise DockerProxyDeniedError(
                f"Unsupported fields in volume creation payload: {sorted(extra_keys)}",
                403,
            )

        name = str(payload.get("Name", "")).strip()
        if not SANDBOX_VOLUME_NAME_RE.match(name):
            raise DockerProxyDeniedError(
                f"Volume name '{name}' violates sandbox pattern "
                "'agentforge-ws-<12hex>'.",
                403,
            )

        driver = payload.get("Driver")
        if driver not in (None, "", "local"):
            raise DockerProxyDeniedError(
                f"Unsupported volume driver '{driver}'. Only 'local' is permitted.",
                403,
            )

        driver_opts = payload.get("DriverOpts")
        if driver_opts:
            raise DockerProxyDeniedError(
                "Custom volume DriverOpts are prohibited on sandbox volumes.", 403
            )

    @staticmethod
    def _validate_container_create_payload(
        raw_body: bytes, *, container_name: str
    ) -> None:
        """Validate POST /containers/create JSON payload against strict policy."""
        if not SANDBOX_CONTAINER_NAME_RE.match(container_name):
            raise DockerProxyDeniedError(
                f"Container name '{container_name}' violates sandbox pattern "
                "'agentforge-sbx-<12hex>'.",
                403,
            )
        if not raw_body:
            raise DockerProxyDeniedError(
                "POST /containers/create requires a JSON payload.", 400
            )
        if len(raw_body) > MAX_CONTROL_BODY_BYTES:
            raise DockerProxyDeniedError(
                "Container creation payload exceeds maximum allowed size.", 413
            )

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DockerProxyDeniedError(
                f"Invalid JSON in container creation payload: {exc}", 400
            ) from exc

        if not isinstance(payload, dict):
            raise DockerProxyDeniedError(
                "Container creation payload must be a JSON object.", 400
            )

        # 1. Core gatekeeper validation
        try:
            SandboxContainerPayloadValidator.validate_docker_api_payload(
                payload,
                allowed_images=BrokerServerSecurityPolicy.ALLOWED_IMAGES,
            )
        except ContainerSecurityError as exc:
            raise DockerProxyDeniedError(str(exc), 403) from exc

        # 2. Enforce stricter proxy-level container invariants
        if str(payload.get("User", "")) != "10001:10001":
            raise DockerProxyDeniedError(
                "Sandbox containers must run strictly as User '10001:10001'.", 403
            )

        entrypoint = payload.get("Entrypoint")
        if entrypoint not in (None, []):
            raise DockerProxyDeniedError(
                "Overriding container Entrypoint is prohibited by proxy policy.", 403
            )

        cmd = payload.get("Cmd")
        if (
            not isinstance(cmd, list)
            or not cmd
            or not all(isinstance(c, str) for c in cmd)
        ):
            raise DockerProxyDeniedError(
                "Container Cmd must be a non-empty list of strings.", 403
            )
        base_exe = cmd[0].strip().split("/")[-1].split("\\")[-1]
        if base_exe not in BrokerServerSecurityPolicy.ALLOWED_COMMANDS:
            raise DockerProxyDeniedError(
                f"Container command '{base_exe}' is not permitted by proxy policy.",
                403,
            )
        try:
            ExecutionPolicyEnforcer.validate_command(
                cmd,
                ExecutionPolicy(
                    allowed_commands=list(BrokerServerSecurityPolicy.ALLOWED_COMMANDS)
                ),
            )
        except ValueError as exc:
            raise DockerProxyDeniedError(str(exc), 403) from exc

        env_list = payload.get("Env") or []
        if not isinstance(env_list, list):
            raise DockerProxyDeniedError("Container Env must be a list.", 400)
        for item in env_list:
            if not isinstance(item, str) or "=" not in item:
                raise DockerProxyDeniedError(
                    "Invalid environment entry in container payload.", 400
                )
            env_key = item.split("=", 1)[0].strip().upper()
            if env_key in PROHIBITED_ENV_VARS or env_key not in _ALLOWED_ENV_KEYS:
                raise DockerProxyDeniedError(
                    f"Environment variable '{env_key}' is denied by proxy policy.",
                    403,
                )

        host_config = payload.get("HostConfig")
        if not isinstance(host_config, dict):
            raise DockerProxyDeniedError("HostConfig must be a JSON object.", 403)

        if str(host_config.get("NetworkMode", "")).lower() != "none":
            raise DockerProxyDeniedError(
                "Proxy policy strictly requires HostConfig.NetworkMode == 'none'.", 403
            )

        for ns_field in ("PidMode", "IpcMode", "UsernsMode", "UTSMode"):
            val = str(host_config.get(ns_field) or "").lower()
            if val in _HOST_CONFIG_DENIED_MODES or val.startswith("container:"):
                raise DockerProxyDeniedError(
                    f"Host or cross-container {ns_field} '{val}' is prohibited.", 403
                )
        cgroup_mode = str(host_config.get("CgroupnsMode") or "").lower()
        if cgroup_mode not in ("", "private"):
            raise DockerProxyDeniedError(
                f"Prohibited CgroupnsMode '{cgroup_mode}'.", 403
            )

        for forbidden_hc in ("ExtraHosts", "GroupAdd", "PortBindings"):
            if host_config.get(forbidden_hc):
                raise DockerProxyDeniedError(
                    f"HostConfig.{forbidden_hc} is prohibited on sandbox containers.",
                    403,
                )
        if host_config.get("PublishAllPorts") is True:
            raise DockerProxyDeniedError(
                "HostConfig.PublishAllPorts is prohibited.", 403
            )

        binds = host_config.get("Binds") or []
        mounts = host_config.get("Mounts") or []
        if not isinstance(binds, list) or not isinstance(mounts, list):
            raise DockerProxyDeniedError("Binds and Mounts must be lists.", 400)
        if not binds and not mounts:
            raise DockerProxyDeniedError(
                "Sandbox container must mount its isolated workspace volume.", 403
            )
        for bind in binds:
            if not isinstance(bind, str) or not SANDBOX_BIND_RE.match(bind):
                raise DockerProxyDeniedError(
                    f"Prohibited Binds entry '{bind}'; only isolated "
                    "'agentforge-ws-<12hex>:/sandbox/workspace:rw' is permitted.",
                    403,
                )
        for mount in mounts:
            m_type = str(mount.get("Type", "")).lower()
            if m_type == "volume":
                src = str(mount.get("Source", ""))
                tgt = str(mount.get("Target", ""))
                if not SANDBOX_VOLUME_NAME_RE.match(src) or tgt != "/sandbox/workspace":
                    raise DockerProxyDeniedError(
                        "Volume mounts are restricted to isolated sandbox workspaces.",
                        403,
                    )
            elif m_type == "tmpfs":
                if str(mount.get("Target", "")) != "/tmp":  # noqa: S108  # nosec B108
                    raise DockerProxyDeniedError(
                        "Tmpfs mounts are restricted strictly to '/tmp'.", 403
                    )
            else:
                raise DockerProxyDeniedError(
                    f"Host bind mount type '{m_type}' is prohibited.", 403
                )

        tmpfs_cfg = host_config.get("Tmpfs") or {}
        if not isinstance(tmpfs_cfg, dict) or not set(tmpfs_cfg.keys()).issubset(
            {"/tmp"}  # noqa: S108  # nosec B108
        ):
            raise DockerProxyDeniedError(
                "HostConfig.Tmpfs targets other than '/tmp' are prohibited.", 403
            )

        mem = host_config.get("Memory")
        if (
            not isinstance(mem, int)
            or mem <= 0
            or mem > BrokerServerSecurityPolicy.MAX_MEMORY_BYTES
        ):
            raise DockerProxyDeniedError(
                f"Container Memory ({mem}) exceeds proxy limit "
                f"({BrokerServerSecurityPolicy.MAX_MEMORY_BYTES}).",
                403,
            )

        pids = host_config.get("PidsLimit")
        if (
            not isinstance(pids, int)
            or pids <= 0
            or pids > BrokerServerSecurityPolicy.MAX_PIDS_LIMIT
        ):
            raise DockerProxyDeniedError(
                f"Container PidsLimit ({pids}) exceeds proxy limit "
                f"({BrokerServerSecurityPolicy.MAX_PIDS_LIMIT}).",
                403,
            )

        nano_cpus = host_config.get("NanoCpus") or 0
        cpu_quota = host_config.get("CpuQuota") or 0
        max_nano = int(BrokerServerSecurityPolicy.MAX_CPU_QUOTA * 1_000_000_000)
        if nano_cpus and (
            not isinstance(nano_cpus, int) or nano_cpus <= 0 or nano_cpus > max_nano
        ):
            raise DockerProxyDeniedError(
                f"Container NanoCpus ({nano_cpus}) exceeds proxy limit ({max_nano}).",
                403,
            )
        if cpu_quota:
            period = host_config.get("CpuPeriod") or 100_000
            if (
                not isinstance(cpu_quota, int)
                or not isinstance(period, int)
                or period <= 0
            ):
                raise DockerProxyDeniedError("Invalid CpuQuota/CpuPeriod.", 400)
            if (cpu_quota / period) > BrokerServerSecurityPolicy.MAX_CPU_QUOTA:
                raise DockerProxyDeniedError(
                    "Container CpuQuota exceeds proxy CPU limit.", 403
                )

    @staticmethod
    def _validate_archive_query(query: dict[str, str]) -> None:
        """Validate /containers/<cid>/archive query parameters cleanly."""
        allowed_keys = {"path", "noOverwriteDirNonDir"}
        extra = set(query.keys()) - allowed_keys
        if extra:
            raise DockerProxyDeniedError(
                f"Unexpected archive query parameter(s): {sorted(extra)}", 403
            )
        raw_path = query.get("path", "")
        if not raw_path:
            raise DockerProxyDeniedError(
                "Archive operation requires explicit 'path' query parameter.", 403
            )
        norm = posixpath.normpath(raw_path)
        if norm != "/sandbox" and not norm.startswith("/sandbox/"):
            raise DockerProxyDeniedError(
                f"Archive path '{raw_path}' escapes permitted '/sandbox' boundary.",
                403,
            )
        if "noOverwriteDirNonDir" in query and (
            query["noOverwriteDirNonDir"].lower() not in _BOOL_STRINGS
        ):
            raise DockerProxyDeniedError(
                "Invalid 'noOverwriteDirNonDir' archive query value.", 400
            )

    def authorize_request(
        self,
        method: str,
        raw_target: str,
        *,
        body: bytes = b"",
        is_chunked: bool = False,
    ) -> tuple[str, dict[str, str], str | None]:
        """Authorize a Docker API request and return canonical path/query/name.

        Raises ``DockerProxyDeniedError`` (HTTP 403/400/413) for any disallowed route,
        method, query, container/volume identifier, or JSON payload.
        """
        upper_method = method.upper()
        if upper_method not in _ALLOWED_METHODS:
            raise DockerProxyDeniedError(
                f"HTTP method '{upper_method}' is not permitted.", 403
            )

        canonical_path, query = self.parse_and_normalize_target(raw_target)
        parts = canonical_path.lstrip("/").split("/")

        # 1. Health / daemon ping & metadata
        if canonical_path == "/_ping" and upper_method in ("GET", "HEAD"):
            if query:
                raise DockerProxyDeniedError("Unexpected query on /_ping.", 403)
            return canonical_path, query, None

        if canonical_path in ("/version", "/info") and upper_method == "GET":
            if query:
                raise DockerProxyDeniedError(
                    f"Unexpected query on {canonical_path}.", 403
                )
            return canonical_path, query, None

        # 2. Read-only image inspection for allowlisted sandbox images only
        if (
            upper_method == "GET"
            and len(parts) == 3
            and parts[0] == "images"
            and parts[2] == "json"
        ):
            img_ref = parts[1].lower()
            allowed_imgs = {
                i.strip().lower() for i in BrokerServerSecurityPolicy.ALLOWED_IMAGES
            }
            if img_ref not in allowed_imgs or not SAFE_IMAGE_REF_RE.match(img_ref):
                raise DockerProxyDeniedError(
                    f"Image inspection denied for '{parts[1]}'.", 403
                )
            if query:
                raise DockerProxyDeniedError(
                    "Unexpected query on image inspection.", 403
                )
            return canonical_path, query, None

        # 3. Per-execution sandbox volume lifecycle
        if upper_method == "POST" and canonical_path == "/volumes/create":
            if query:
                raise DockerProxyDeniedError(
                    "Unexpected query on /volumes/create.", 403
                )
            if is_chunked:
                raise DockerProxyDeniedError(
                    "Chunked transfer encoding rejected on /volumes/create.", 400
                )
            self._validate_volume_create_body(body)
            return canonical_path, query, None

        if upper_method == "DELETE" and len(parts) == 2 and parts[0] == "volumes":
            vol_id = parts[1]
            if not SANDBOX_VOLUME_NAME_RE.match(vol_id):
                raise DockerProxyDeniedError(
                    f"Volume deletion denied for non-sandbox volume '{vol_id}'.", 403
                )
            extra = set(query.keys()) - {"force"}
            if extra or (
                "force" in query and query["force"].lower() not in _BOOL_STRINGS
            ):
                raise DockerProxyDeniedError(
                    "Unexpected or invalid query on volume deletion.", 403
                )
            return canonical_path, query, None

        # 4. Sandbox container creation (strict payload + naming gatekeeper)
        if upper_method == "POST" and canonical_path == "/containers/create":
            if set(query.keys()) != {"name"}:
                raise DockerProxyDeniedError(
                    "POST /containers/create requires '?name=agentforge-sbx-<12hex>' "
                    "only.",
                    403,
                )
            if is_chunked:
                raise DockerProxyDeniedError(
                    "Chunked transfer encoding rejected on /containers/create.", 400
                )
            c_name = query["name"]
            self._validate_container_create_payload(body, container_name=c_name)
            return canonical_path, query, c_name

        # 5. Container-scoped lifecycle (STRICTLY scoped to sandbox IDs / names)
        if parts[0] == "containers" and len(parts) in (2, 3):
            cid = parts[1]
            if not self._is_authorized_container_ref(cid):
                raise DockerProxyDeniedError(
                    f"Access denied to non-sandbox or untracked container '{cid}'.",
                    403,
                )

            if len(parts) == 2 and upper_method == "DELETE":
                extra = set(query.keys()) - {"force", "v"}
                if extra or any(query[k].lower() not in _BOOL_STRINGS for k in query):
                    raise DockerProxyDeniedError(
                        "Unexpected query on container deletion.", 403
                    )
                return canonical_path, query, None

            if len(parts) == 3:
                action = parts[2]
                if action == "json" and upper_method == "GET":
                    extra = set(query.keys()) - {"size"}
                    if extra or (
                        "size" in query and query["size"].lower() not in _BOOL_STRINGS
                    ):
                        raise DockerProxyDeniedError(
                            "Unexpected query on container inspect.", 403
                        )
                    return canonical_path, query, None

                if action == "archive" and upper_method in ("HEAD", "PUT"):
                    self._validate_archive_query(query)
                    return canonical_path, query, None

                if action == "attach" and upper_method == "POST":
                    allowed_q = {"stream", "stdout", "stderr", "stdin", "logs"}
                    extra = set(query.keys()) - allowed_q
                    if extra or any(
                        query[k].lower() not in _BOOL_STRINGS for k in query
                    ):
                        raise DockerProxyDeniedError(
                            "Unexpected query on container attach.", 403
                        )
                    return canonical_path, query, None

                if action == "wait" and upper_method == "POST":
                    extra = set(query.keys()) - {"condition"}
                    if extra or (
                        "condition" in query
                        and query["condition"] not in _WAIT_CONDITIONS
                    ):
                        raise DockerProxyDeniedError(
                            "Unexpected query on container wait.", 403
                        )
                    return canonical_path, query, None

                if action == "start" and upper_method == "POST":
                    extra = set(query.keys()) - {"detachKeys"}
                    if extra:
                        raise DockerProxyDeniedError(
                            "Unexpected query on container start.", 403
                        )
                    return canonical_path, query, None

                if action == "stop" and upper_method == "POST":
                    extra = set(query.keys()) - {"t", "signal"}
                    if extra or ("t" in query and not query["t"].isdigit()):
                        raise DockerProxyDeniedError(
                            "Unexpected query on container stop.", 403
                        )
                    return canonical_path, query, None

        raise DockerProxyDeniedError(
            f"Docker API route denied by least-privilege policy: "
            f"{upper_method} {canonical_path}",
            403,
        )


def _format_error_response(status_code: int, message: str) -> bytes:
    """Serialize a clean HTTP/1.1 JSON error response."""
    reason = {
        400: "Bad Request",
        403: "Forbidden",
        413: "Payload Too Large",
        502: "Bad Gateway",
    }.get(status_code, "Error")
    body = json.dumps({"message": message}).encode("utf-8")
    head = (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    return head + body


def _parse_http_head(
    raw_head: bytes,
) -> tuple[str, str, str, list[tuple[str, str]], int | None, bool]:
    """Parse HTTP/1.x request line and headers with smuggling guards."""
    text = raw_head.decode("latin-1")
    lines = text.split("\r\n")
    req_line = lines[0]
    parts = req_line.split(" ")
    if len(parts) != 3:
        raise DockerProxyDeniedError("Malformed HTTP request line.", 400)
    method, target, version = parts
    if version not in ("HTTP/1.1", "HTTP/1.0"):
        raise DockerProxyDeniedError("Unsupported HTTP version.", 400)

    headers: list[tuple[str, str]] = []
    content_length: int | None = None
    is_chunked = False
    for line in lines[1:]:
        if not line:
            continue
        if ":" not in line:
            raise DockerProxyDeniedError("Malformed HTTP header line.", 400)
        name, val = line.split(":", 1)
        clean_name = name.strip()
        clean_val = val.strip()
        low = clean_name.lower()
        if low == "content-length":
            if content_length is not None:
                raise DockerProxyDeniedError(
                    "Duplicate Content-Length header prohibited.", 400
                )
            if not clean_val.isdigit():
                raise DockerProxyDeniedError("Invalid Content-Length header.", 400)
            content_length = int(clean_val)
        elif low == "transfer-encoding":
            if "chunked" in clean_val.lower():
                is_chunked = True
            else:
                raise DockerProxyDeniedError(
                    f"Unsupported Transfer-Encoding '{clean_val}'.", 400
                )
        headers.append((clean_name, clean_val))

    if is_chunked and content_length is not None:
        raise DockerProxyDeniedError(
            "Ambiguous Content-Length and Transfer-Encoding headers.", 400
        )

    return method.upper(), target, version, headers, content_length, is_chunked


async def _read_chunked_body_bounded(
    reader: asyncio.StreamReader, *, max_bytes: int
) -> bytes:
    """Read HTTP/1.1 chunked body up to max_bytes, preserving exact framing."""
    chunks: list[bytes] = []
    total_data = 0
    while True:
        size_line = await reader.readuntil(b"\r\n")
        chunks.append(size_line)
        size_hex = size_line[:-2].split(b";", 1)[0].strip()
        try:
            chunk_len = int(size_hex, 16)
        except ValueError as exc:
            raise DockerProxyDeniedError("Malformed chunk size.", 400) from exc
        if chunk_len < 0:
            raise DockerProxyDeniedError("Negative chunk size.", 400)
        if chunk_len == 0:
            while True:
                trailer = await reader.readuntil(b"\r\n")
                chunks.append(trailer)
                if trailer == b"\r\n":
                    break
            break
        total_data += chunk_len
        if total_data > max_bytes:
            raise DockerProxyDeniedError(
                f"Upload exceeds maximum permitted archive size ({max_bytes} bytes).",
                413,
            )
        data = await reader.readexactly(chunk_len + 2)
        if not data.endswith(b"\r\n"):
            raise DockerProxyDeniedError("Malformed chunk terminator.", 400)
        chunks.append(data)
    return b"".join(chunks)


async def _pipe_raw(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    """Pipe raw TCP bytes after HTTP 101 Switching Protocols upgrade."""
    try:
        while True:
            chunk = await src.read(65536)
            if not chunk:
                break
            dst.write(chunk)
            await dst.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            if dst.can_write_eof():
                dst.write_eof()
        except Exception:  # noqa: S110  # nosec B110
            pass


class DockerAPIAuthorizationProxy:
    """Async HTTP/1.1 + TCP-upgrade proxy enforcing least-privilege Docker access."""

    def __init__(
        self,
        upstream_host: str,
        upstream_port: int,
        policy: AuthorizedDockerProxyPolicy | None = None,
    ) -> None:
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.policy = policy or AuthorizedDockerProxyPolicy()

    async def handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        """Process one client HTTP/1.1 request and relay authorized traffic upstream."""
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            raw_head = await client_reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            client_writer.close()
            return

        if len(raw_head) > MAX_HEADER_BYTES:
            client_writer.write(
                _format_error_response(400, "HTTP headers exceed size limit.")
            )
            await client_writer.drain()
            client_writer.close()
            return

        try:
            (
                method,
                raw_target,
                version,
                headers,
                content_length,
                is_chunked,
            ) = _parse_http_head(raw_head[:-4])

            canonical_path, _q = self.policy.parse_and_normalize_target(raw_target)
            is_archive_put = method == "PUT" and canonical_path.endswith("/archive")

            body_raw = b""
            forward_body = b""
            if is_chunked:
                limit = (
                    MAX_ARCHIVE_UPLOAD_BYTES
                    if is_archive_put
                    else MAX_CONTROL_BODY_BYTES
                )
                forward_body = await _read_chunked_body_bounded(
                    client_reader, max_bytes=limit
                )
            elif content_length is not None and content_length > 0:
                limit = (
                    MAX_ARCHIVE_UPLOAD_BYTES
                    if is_archive_put
                    else MAX_CONTROL_BODY_BYTES
                )
                if content_length > limit:
                    raise DockerProxyDeniedError(
                        f"Request body ({content_length} B) exceeds limit ({limit} B).",
                        413,
                    )
                body_raw = await client_reader.readexactly(content_length)
                forward_body = body_raw

            norm_path, _query, created_name = self.policy.authorize_request(
                method,
                raw_target,
                body=body_raw,
                is_chunked=is_chunked,
            )

            # Force Connection: close on non-upgrade requests for deterministic framing
            is_upgrade = any(
                k.lower() == "connection" and "upgrade" in v.lower() for k, v in headers
            )
            out_headers: list[str] = []
            for k, v in headers:
                if not is_upgrade and k.lower() == "connection":
                    continue
                out_headers.append(f"{k}: {v}")
            if not is_upgrade:
                out_headers.append("Connection: close")

            forward_head = (
                f"{method} {raw_target} {version}\r\n"
                + "\r\n".join(out_headers)
                + "\r\n\r\n"
            ).encode("latin-1")

            up_reader, upstream_writer = await asyncio.open_connection(
                self.upstream_host, self.upstream_port
            )
            upstream_writer.write(forward_head)
            if forward_body:
                upstream_writer.write(forward_body)
            await upstream_writer.drain()

            # Read upstream response head
            try:
                up_head = await up_reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
                raise DockerProxyDeniedError(
                    f"Malformed response from upstream Docker proxy: {exc}", 502
                ) from exc

            up_lines = up_head[:-4].decode("latin-1").split("\r\n")
            status_parts = up_lines[0].split(" ", 2)
            up_status = int(status_parts[1]) if len(status_parts) >= 2 else 502

            up_cl: int | None = None
            up_chunked = False
            for hline in up_lines[1:]:
                if ":" in hline:
                    hk, hv = hline.split(":", 1)
                    hkl = hk.strip().lower()
                    if hkl == "content-length" and hv.strip().isdigit():
                        up_cl = int(hv.strip())
                    elif hkl == "transfer-encoding" and "chunked" in hv.lower():
                        up_chunked = True

            client_writer.write(up_head)
            await client_writer.drain()

            # 101 Switching Protocols (docker attach bidirectional TCP stream)
            if up_status == 101:
                await asyncio.gather(
                    _pipe_raw(client_reader, upstream_writer),
                    _pipe_raw(up_reader, client_writer),
                    return_exceptions=True,
                )
                return

            if method == "HEAD":
                return

            is_sbx_inspect = (
                method == "GET"
                and norm_path.startswith("/containers/agentforge-sbx-")
                and norm_path.endswith("/json")
            )
            should_capture = bool(
                (created_name or is_sbx_inspect) and up_status in (200, 201)
            )
            resp_chunks: list[bytes] = []
            captured_bytes = 0
            capture_limit = 65_536

            if up_chunked:
                while True:
                    chunk_hdr = await up_reader.readuntil(b"\r\n")
                    client_writer.write(chunk_hdr)
                    size_hex = chunk_hdr[:-2].split(b";", 1)[0].strip()
                    sz = int(size_hex, 16)
                    if sz == 0:
                        while True:
                            tr = await up_reader.readuntil(b"\r\n")
                            client_writer.write(tr)
                            if tr == b"\r\n":
                                break
                        break
                    chunk_data = await up_reader.readexactly(sz + 2)
                    client_writer.write(chunk_data)
                    if should_capture and captured_bytes < capture_limit:
                        payload_part = chunk_data[:-2][: capture_limit - captured_bytes]
                        resp_chunks.append(payload_part)
                        captured_bytes += len(payload_part)
                await client_writer.drain()
            elif up_cl is not None:
                remaining = up_cl
                while remaining > 0:
                    data = await up_reader.read(min(remaining, 65536))
                    if not data:
                        break
                    client_writer.write(data)
                    if should_capture and captured_bytes < capture_limit:
                        part = data[: capture_limit - captured_bytes]
                        resp_chunks.append(part)
                        captured_bytes += len(part)
                    remaining -= len(data)
                await client_writer.drain()
            else:
                # Read until EOF
                while True:
                    data = await up_reader.read(65536)
                    if not data:
                        break
                    client_writer.write(data)
                    if should_capture and captured_bytes < capture_limit:
                        part = data[: capture_limit - captured_bytes]
                        resp_chunks.append(part)
                        captured_bytes += len(part)
                await client_writer.drain()

            resp_body = b"".join(resp_chunks)

            # Track/untrack 64-hex container IDs cleanly
            if should_capture and resp_body:
                try:
                    obj = json.loads(resp_body.decode("utf-8"))
                    if isinstance(obj, dict) and isinstance(obj.get("Id"), str):
                        if created_name:
                            self.policy.register_created_container(
                                obj["Id"], created_name
                            )
                        elif is_sbx_inspect and isinstance(obj.get("Name"), str):
                            inspected_name = obj["Name"].lstrip("/")
                            expected_name = norm_path.split("/")[2]
                            if inspected_name == expected_name:
                                self.policy.register_created_container(
                                    obj["Id"], expected_name
                                )
                except Exception:  # noqa: S110  # nosec B110
                    pass
            elif method == "DELETE" and norm_path.startswith("/containers/"):
                deleted_ref = norm_path.split("/")[2]
                self.policy.revoke_container(deleted_ref)

        except DockerProxyDeniedError as denied:
            logger.warning(
                "Docker proxy denied (%d): %s", denied.status_code, denied.reason
            )
            client_writer.write(
                _format_error_response(denied.status_code, denied.reason)
            )
            await client_writer.drain()
        except (OSError, asyncio.IncompleteReadError) as exc:
            logger.error("Docker proxy upstream error: %s", exc)
            client_writer.write(
                _format_error_response(
                    502, "Upstream Docker proxy communication error."
                )
            )
            await client_writer.drain()
        except Exception as exc:
            logger.exception("Docker proxy internal error: %s", exc)
            client_writer.write(
                _format_error_response(
                    502, "Docker authorization proxy internal error."
                )
            )
            await client_writer.drain()
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
            client_writer.close()


async def serve_proxy() -> None:
    """Start the least-privilege Docker API authorization proxy server."""
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper())
    listen_host = os.environ.get("DOCKER_PROXY_LISTEN_HOST", "0.0.0.0")  # noqa: S104  # nosec B104
    listen_port = int(os.environ.get("DOCKER_PROXY_LISTEN_PORT", "2375"))
    upstream_host = os.environ.get(
        "DOCKER_PROXY_UPSTREAM_HOST", "docker-socket-backend"
    )
    upstream_port = int(os.environ.get("DOCKER_PROXY_UPSTREAM_PORT", "2375"))

    proxy = DockerAPIAuthorizationProxy(
        upstream_host=upstream_host,
        upstream_port=upstream_port,
    )
    server = await asyncio.start_server(proxy.handle_client, listen_host, listen_port)
    logger.info(
        "Docker API authorization proxy listening on %s:%d -> %s:%d",
        listen_host,
        listen_port,
        upstream_host,
        upstream_port,
    )
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve_proxy())
