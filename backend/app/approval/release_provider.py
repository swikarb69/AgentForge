"""Release provider interfaces and implementations for controlled shipping."""

from __future__ import annotations

import base64
import hashlib
import os
import re
from abc import ABC, abstractmethod
from typing import Any

import anyio
import httpx

from backend.app.approval.exceptions import ReleaseProviderError
from backend.app.approval.integrity import compute_patch_sha256
from backend.app.approval.release_models import PullRequestMetadata
from backend.app.core.diff import DiffParseError, apply_file_hunks, parse_unified_diff
from backend.app.planning.models import ChangeType
from backend.app.review.models import redact_secrets

_SAFE_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class ReleaseProvider(ABC):
    """Abstract interface for external code forge release operations."""

    @abstractmethod
    async def create_branch(
        self, repository_id: str, base_branch: str, new_branch: str
    ) -> str:
        """Create release branch from base_branch, returning base ref or commit."""

    @abstractmethod
    async def commit_changes(
        self,
        repository_id: str,
        branch: str,
        patch_content: str,
        commit_message: str,
        author_name: str,
        author_email: str,
    ) -> str:
        """Apply approved changes and commit to branch, returning commit SHA."""

    @abstractmethod
    async def create_pull_request(
        self,
        repository_id: str,
        title: str,
        body: str,
        source_branch: str,
        target_branch: str,
    ) -> PullRequestMetadata:
        """Create a human-reviewable pull request. Never auto-merges."""

    @abstractmethod
    async def get_pull_request_status(
        self, repository_id: str, pr_number: int
    ) -> PullRequestMetadata:
        """Fetch current status and metadata of a pull request."""

    @abstractmethod
    async def find_branch(self, repository_id: str, branch: str) -> str | None:
        """Return branch HEAD commit SHA if branch exists on remote, else None."""

    @abstractmethod
    async def find_pull_request(
        self,
        repository_id: str,
        source_branch: str,
        target_branch: str,
    ) -> PullRequestMetadata | None:
        """Return existing PR matching source_branch -> target_branch, else None."""

    @abstractmethod
    async def verify_branch_matches_patch(
        self,
        repository_id: str,
        branch: str,
        target_branch: str,
        patch_content: str,
    ) -> str | None:
        """Inspect remote branch state for safe idempotent crash recovery.

        Returns:
        - Commit SHA if branch already holds a verified commit matching patch_content.
        - None if branch exists cleanly at base commit (commit has not landed yet).
        Raises ReleaseProviderError if remote branch state is mismatched or ambiguous.
        """


class MockReleaseProvider(ReleaseProvider):
    """Deterministic in-memory release provider for offline testing."""

    def __init__(self, failure_mode: str | None = None) -> None:
        self.failure_mode = failure_mode
        self.branches: dict[str, set[str]] = {}
        self.commits: dict[str, list[dict[str, Any]]] = {}
        self.pull_requests: dict[str, dict[int, PullRequestMetadata]] = {}
        self._branch_heads: dict[tuple[str, str], dict[str, Any]] = {}
        self._next_pr_number: int = 101

    async def create_branch(
        self, repository_id: str, base_branch: str, new_branch: str
    ) -> str:
        """Simulate creating a release branch."""
        if self.failure_mode == "branch_failed":
            raise ReleaseProviderError(
                f"Simulated branch creation failure on '{new_branch}'"
            )

        repo_branches = self.branches.setdefault(repository_id, {"main", "master"})
        repo_branches.add(new_branch)
        mock_sha = hashlib.sha256(f"{base_branch}:{new_branch}".encode()).hexdigest()
        self._branch_heads[(repository_id, new_branch)] = {
            "head_sha": mock_sha,
            "is_base_only": True,
            "patch_hash": None,
        }
        return mock_sha

    async def commit_changes(
        self,
        repository_id: str,
        branch: str,
        patch_content: str,
        commit_message: str,
        author_name: str,
        author_email: str,
    ) -> str:
        """Simulate applying changes and creating a git commit."""
        if self.failure_mode == "commit_failed":
            raise ReleaseProviderError(
                "Simulated commit failure: merge conflict or rejection"
            )

        repo_commits = self.commits.setdefault(repository_id, [])
        commit_sha = hashlib.sha256(
            f"{branch}:{patch_content}:{len(repo_commits)}".encode()
        ).hexdigest()
        repo_commits.append(
            {
                "commit_sha": commit_sha,
                "branch": branch,
                "message": commit_message,
                "author": f"{author_name} <{author_email}>",
                "patch_bytes": len(patch_content.encode()),
            }
        )
        self._branch_heads[(repository_id, branch)] = {
            "head_sha": commit_sha,
            "is_base_only": False,
            "patch_hash": compute_patch_sha256(patch_content),
        }
        return commit_sha

    async def create_pull_request(
        self,
        repository_id: str,
        title: str,
        body: str,
        source_branch: str,
        target_branch: str,
    ) -> PullRequestMetadata:
        """Simulate creating a pull request for human inspection."""
        if self.failure_mode == "pr_failed":
            raise ReleaseProviderError(
                "Simulated pull request creation failure: upstream rejected"
            )

        pr_num = self._next_pr_number
        self._next_pr_number += 1
        clean_repo = repository_id.strip("/").split("/")[-1]
        pr_url = f"https://github.com/mock-org/{clean_repo}/pull/{pr_num}"

        pr_meta = PullRequestMetadata(
            pr_number=pr_num,
            title=title,
            body=body,
            source_branch=source_branch,
            target_branch=target_branch,
            pr_url=pr_url,
            is_merged=False,
            is_closed=False,
        )
        repo_prs = self.pull_requests.setdefault(repository_id, {})
        repo_prs[pr_num] = pr_meta
        return pr_meta

    async def get_pull_request_status(
        self, repository_id: str, pr_number: int
    ) -> PullRequestMetadata:
        """Query status of simulated pull request."""
        repo_prs = self.pull_requests.get(repository_id, {})
        pr = repo_prs.get(pr_number)
        if not pr:
            raise ReleaseProviderError(
                f"Pull request #{pr_number} not found on repository '{repository_id}'"
            )
        return pr

    async def find_branch(self, repository_id: str, branch: str) -> str | None:
        """Return simulated branch head SHA if present, else None."""
        if self.failure_mode == "lookup_failed":
            raise ReleaseProviderError("Simulated remote branch lookup failure.")
        if branch in self.branches.get(repository_id, set()):
            info = self._branch_heads.get((repository_id, branch))
            if info:
                return str(info["head_sha"])
            return hashlib.sha256(f"head:{branch}".encode()).hexdigest()
        return None

    async def find_pull_request(
        self,
        repository_id: str,
        source_branch: str,
        target_branch: str,
    ) -> PullRequestMetadata | None:
        """Return simulated existing PR matching source_branch -> target_branch."""
        if self.failure_mode == "pr_lookup_failed":
            raise ReleaseProviderError("Simulated remote PR lookup failure.")
        matches = [
            pr
            for pr in self.pull_requests.get(repository_id, {}).values()
            if pr.source_branch == source_branch and pr.target_branch == target_branch
        ]
        if not matches:
            return None
        for pr in matches:
            if not pr.is_closed and not pr.is_merged:
                return pr
        return matches[0]

    async def verify_branch_matches_patch(
        self,
        repository_id: str,
        branch: str,
        target_branch: str,
        patch_content: str,
    ) -> str | None:
        """Inspect simulated branch commit state for recovery."""
        del target_branch
        info = self._branch_heads.get((repository_id, branch))
        if info is None or info.get("is_base_only"):
            return None
        expected_hash = compute_patch_sha256(patch_content)
        if info.get("patch_hash") != expected_hash:
            raise ReleaseProviderError(
                f"Existing simulated branch '{branch}' holds a conflicting commit."
            )
        return str(info["head_sha"])


class GitHubReleaseProvider(ReleaseProvider):
    """Production GitHub REST & Git Data API release provider.

    Adheres strictly to safety rules:
    - Never merges automatically.
    - Requires authenticated GITHUB_TOKEN.
    - Creates real blobs, trees, verified commits, branches, and PRs.
    """

    def __init__(
        self,
        token: str | None = None,
        base_api_url: str | None = None,
        *,
        timeout_seconds: float = 15.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if token is not None:
            self.token = token
        else:
            from backend.app.core.config import settings

            gh_token = settings.GITHUB_TOKEN
            if gh_token and gh_token.get_secret_value().strip():
                self.token = gh_token.get_secret_value()
            else:
                self.token = os.environ.get("GITHUB_TOKEN", "")

        if base_api_url is not None:
            self.base_api_url = base_api_url.rstrip("/")
        else:
            from backend.app.core.config import settings

            self.base_api_url = (
                settings.GITHUB_API_URL or "https://api.github.com"
            ).rstrip("/")

        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._transport = transport

    def _ensure_token(self) -> None:
        """Validate token presence before making live API requests."""
        if not self.token or not self.token.strip():
            raise ReleaseProviderError(
                "GitHub release provider requires a valid GITHUB_TOKEN. "
                "Configure GITHUB_TOKEN in your environment or secrets store."
            )

    def _parse_owner_repo(self, repository_id: str) -> tuple[str, str]:
        """Extract and validate GitHub owner and repository name."""
        cleaned = repository_id.strip()
        if cleaned.startswith("https://github.com/"):
            cleaned = cleaned[len("https://github.com/") :]
        cleaned = cleaned.strip("/")
        parts = cleaned.split("/")
        if len(parts) != 2:
            raise ReleaseProviderError(
                f"Invalid GitHub repository identifier '{repository_id}'. "
                "Expected 'owner/repo' or GitHub repository URL."
            )
        owner = parts[0]
        repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
        if (
            not owner
            or not repo
            or ".." in owner
            or ".." in repo
            or not _SAFE_OWNER_REPO_RE.match(owner)
            or not _SAFE_OWNER_REPO_RE.match(repo)
        ):
            raise ReleaseProviderError(
                f"Invalid GitHub repository identifier '{repository_id}'."
            )
        return owner, repo

    def _validate_branch_name(self, branch: str) -> str:
        """Reject empty or unsafe Git branch names."""
        cleaned = branch.strip()
        if (
            not cleaned
            or cleaned.startswith("/")
            or cleaned.endswith("/")
            or ".." in cleaned
            or not _SAFE_BRANCH_RE.match(cleaned)
        ):
            raise ReleaseProviderError(f"Invalid Git branch name '{branch}'.")
        return cleaned

    def _get_headers(self) -> dict[str, str]:
        """Generate GitHub REST API request headers."""
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "AgentForge-ReleaseEngine",
        }

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout_seconds,
            transport=self._transport,
        )

    def _sanitize_error_body(self, text: str) -> str:
        sanitized = redact_secrets(text)
        if self.token and self.token in sanitized:
            sanitized = sanitized.replace(self.token, "[REDACTED]")
        return sanitized[:400]

    async def _request_with_retries(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        expected_statuses: tuple[int, ...],
        json_body: dict[str, Any] | None = None,
        context_label: str,
    ) -> httpx.Response:
        """Execute GitHub API request with bounded retries for 429/5xx/timeouts."""
        attempt = 0
        while True:
            try:
                if method == "GET":
                    resp = await client.get(url, headers=self._get_headers())
                elif method == "POST":
                    resp = await client.post(
                        url, headers=self._get_headers(), json=json_body
                    )
                elif method == "PATCH":
                    resp = await client.patch(
                        url, headers=self._get_headers(), json=json_body
                    )
                else:
                    resp = await client.request(
                        method,
                        url,
                        headers=self._get_headers(),
                        json=json_body,
                    )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt < self.max_retries:
                    attempt += 1
                    await anyio.sleep(self.retry_backoff_seconds * attempt)
                    continue
                raise ReleaseProviderError(
                    f"GitHub API request error during {context_label}: "
                    f"{type(exc).__name__}"
                ) from exc

            if resp.status_code in expected_statuses:
                return resp

            if (
                resp.status_code in _RETRYABLE_STATUS_CODES
                and attempt < self.max_retries
            ):
                attempt += 1
                await anyio.sleep(self.retry_backoff_seconds * attempt)
                continue

            raise ReleaseProviderError(
                f"GitHub API failure during {context_label}: "
                f"HTTP {resp.status_code} {self._sanitize_error_body(resp.text)}"
            )

    async def create_branch(
        self, repository_id: str, base_branch: str, new_branch: str
    ) -> str:
        """Create git branch via GitHub git refs API, failing on branch conflict."""
        self._ensure_token()
        owner, repo = self._parse_owner_repo(repository_id)
        safe_base = self._validate_branch_name(base_branch)
        safe_new = self._validate_branch_name(new_branch)

        async with self._make_client() as client:
            ref_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/ref/heads/{safe_base}"
            )
            resp = await self._request_with_retries(
                client,
                "GET",
                ref_url,
                expected_statuses=(200,),
                context_label=f"fetch base branch '{safe_base}'",
            )
            base_sha = str(resp.json()["object"]["sha"])

            create_url = f"{self.base_api_url}/repos/{owner}/{repo}/git/refs"
            payload = {
                "ref": f"refs/heads/{safe_new}",
                "sha": base_sha,
            }
            await self._request_with_retries(
                client,
                "POST",
                create_url,
                expected_statuses=(201,),
                json_body=payload,
                context_label=f"create branch '{safe_new}'",
            )
            return base_sha

    async def commit_changes(
        self,
        repository_id: str,
        branch: str,
        patch_content: str,
        commit_message: str,
        author_name: str,
        author_email: str,
    ) -> str:
        """Apply unified diff to Git objects via GitHub Git Data API and commit."""
        self._ensure_token()
        owner, repo = self._parse_owner_repo(repository_id)
        safe_branch = self._validate_branch_name(branch)

        try:
            parsed_diff = parse_unified_diff(
                patch_content,
                allow_deletes=True,
                allow_binary=False,
            )
        except DiffParseError as exc:
            raise ReleaseProviderError(
                f"Cannot commit unsafe or malformed patch: {exc}"
            ) from exc

        async with self._make_client() as client:
            # 1. Fetch branch head commit SHA
            head_ref_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/ref/heads/{safe_branch}"
            )
            head_resp = await self._request_with_retries(
                client,
                "GET",
                head_ref_url,
                expected_statuses=(200,),
                context_label=f"fetch branch ref '{safe_branch}'",
            )
            head_commit_sha = str(head_resp.json()["object"]["sha"])

            # 2. Fetch head commit metadata to obtain base tree SHA
            commit_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/commits/"
                f"{head_commit_sha}"
            )
            commit_resp = await self._request_with_retries(
                client,
                "GET",
                commit_url,
                expected_statuses=(200,),
                context_label=f"fetch head commit '{head_commit_sha}'",
            )
            base_tree_sha = str(commit_resp.json()["tree"]["sha"])

            # 3. Create Git blobs for each non-deleted changed file & build tree entries
            tree_entries: list[dict[str, Any]] = []
            expected_blob_by_path: dict[str, str] = {}
            deleted_paths: set[str] = set()

            for file_change in parsed_diff.files:
                base_text: str | None = None
                if file_change.change_type != ChangeType.CREATE:
                    source_path = file_change.old_path or file_change.path
                    content_url = (
                        f"{self.base_api_url}/repos/{owner}/{repo}/contents/{source_path}"
                        f"?ref={head_commit_sha}"
                    )
                    file_resp = await self._request_with_retries(
                        client,
                        "GET",
                        content_url,
                        expected_statuses=(200,),
                        context_label=f"fetch base file '{source_path}'",
                    )
                    file_json = file_resp.json()
                    raw_b64 = str(file_json.get("content", ""))
                    if file_json.get("encoding") != "base64":
                        raise ReleaseProviderError(
                            f"Unsupported encoding for '{source_path}' on GitHub."
                        )
                    base_text = base64.b64decode(raw_b64).decode("utf-8")

                new_text = apply_file_hunks(base_text, file_change)

                if file_change.change_type == ChangeType.DELETE or new_text is None:
                    deleted_paths.add(file_change.path)
                    tree_entries.append(
                        {
                            "path": file_change.path,
                            "mode": "100644",
                            "type": "blob",
                            "sha": None,
                        }
                    )
                    continue

                if (
                    file_change.is_rename
                    and file_change.old_path is not None
                    and file_change.old_path != file_change.path
                ):
                    deleted_paths.add(file_change.old_path)
                    tree_entries.append(
                        {
                            "path": file_change.old_path,
                            "mode": "100644",
                            "type": "blob",
                            "sha": None,
                        }
                    )

                blob_b64 = base64.b64encode(new_text.encode("utf-8")).decode("ascii")
                blobs_url = f"{self.base_api_url}/repos/{owner}/{repo}/git/blobs"
                blob_resp = await self._request_with_retries(
                    client,
                    "POST",
                    blobs_url,
                    expected_statuses=(201,),
                    json_body={"content": blob_b64, "encoding": "base64"},
                    context_label=f"create blob for '{file_change.path}'",
                )
                blob_sha = str(blob_resp.json()["sha"])
                expected_blob_by_path[file_change.path] = blob_sha
                tree_entries.append(
                    {
                        "path": file_change.path,
                        "mode": "100644",
                        "type": "blob",
                        "sha": blob_sha,
                    }
                )

            # 4. Create new Git tree anchored to base_tree_sha
            trees_url = f"{self.base_api_url}/repos/{owner}/{repo}/git/trees"
            tree_resp = await self._request_with_retries(
                client,
                "POST",
                trees_url,
                expected_statuses=(201,),
                json_body={"base_tree": base_tree_sha, "tree": tree_entries},
                context_label="create release git tree",
            )
            new_tree_sha = str(tree_resp.json()["sha"])

            # 5. Verify resulting Git tree matches the exact approved patch objects
            verify_tree_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/trees/"
                f"{new_tree_sha}?recursive=1"
            )
            verify_resp = await self._request_with_retries(
                client,
                "GET",
                verify_tree_url,
                expected_statuses=(200,),
                context_label="verify release git tree",
            )
            tree_items = {
                str(entry["path"]): str(entry.get("sha", ""))
                for entry in verify_resp.json().get("tree", [])
                if entry.get("type") == "blob"
            }
            for expected_path, expected_sha in expected_blob_by_path.items():
                if tree_items.get(expected_path) != expected_sha:
                    raise ReleaseProviderError(
                        f"Resulting Git tree verification failed for '{expected_path}'."
                    )
            for deleted_path in deleted_paths:
                if deleted_path in tree_items:
                    raise ReleaseProviderError(
                        f"Deleted path '{deleted_path}' remains in Git tree."
                    )

            # 6. Create Git commit
            commits_url = f"{self.base_api_url}/repos/{owner}/{repo}/git/commits"
            new_commit_resp = await self._request_with_retries(
                client,
                "POST",
                commits_url,
                expected_statuses=(201,),
                json_body={
                    "message": commit_message,
                    "tree": new_tree_sha,
                    "parents": [head_commit_sha],
                    "author": {"name": author_name, "email": author_email},
                },
                context_label="create release git commit",
            )
            new_commit_sha = str(new_commit_resp.json()["sha"])

            # 7. Fast-forward branch ref safely (never force push)
            patch_ref_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/refs/heads/{safe_branch}"
            )
            await self._request_with_retries(
                client,
                "PATCH",
                patch_ref_url,
                expected_statuses=(200,),
                json_body={"sha": new_commit_sha, "force": False},
                context_label=f"update branch ref '{safe_branch}'",
            )

            return new_commit_sha

    async def create_pull_request(
        self,
        repository_id: str,
        title: str,
        body: str,
        source_branch: str,
        target_branch: str,
    ) -> PullRequestMetadata:
        """Create human-reviewable pull request via GitHub REST API (never merges)."""
        self._ensure_token()
        owner, repo = self._parse_owner_repo(repository_id)
        safe_source = self._validate_branch_name(source_branch)
        safe_target = self._validate_branch_name(target_branch)

        async with self._make_client() as client:
            url = f"{self.base_api_url}/repos/{owner}/{repo}/pulls"
            payload = {
                "title": title,
                "body": body,
                "head": safe_source,
                "base": safe_target,
            }
            resp = await self._request_with_retries(
                client,
                "POST",
                url,
                expected_statuses=(201,),
                json_body=payload,
                context_label="create pull request",
            )
            data = resp.json()
            if data.get("merged", False):
                raise ReleaseProviderError(
                    "Pull request unexpectedly reported merged=True."
                )
            return PullRequestMetadata(
                pr_number=data["number"],
                title=data["title"],
                body=data["body"] or "",
                source_branch=source_branch,
                target_branch=target_branch,
                pr_url=data["html_url"],
                is_merged=bool(data.get("merged", False)),
                is_closed=data.get("state") == "closed",
            )

    async def get_pull_request_status(
        self, repository_id: str, pr_number: int
    ) -> PullRequestMetadata:
        """Fetch status of live GitHub pull request."""
        self._ensure_token()
        owner, repo = self._parse_owner_repo(repository_id)

        async with self._make_client() as client:
            url = f"{self.base_api_url}/repos/{owner}/{repo}/pulls/{pr_number}"
            resp = await self._request_with_retries(
                client,
                "GET",
                url,
                expected_statuses=(200,),
                context_label=f"fetch PR #{pr_number}",
            )
            data = resp.json()
            return PullRequestMetadata(
                pr_number=data["number"],
                title=data["title"],
                body=data["body"] or "",
                source_branch=data["head"]["ref"],
                target_branch=data["base"]["ref"],
                pr_url=data["html_url"],
                is_merged=bool(data.get("merged", False)),
                is_closed=data.get("state") == "closed",
            )

    async def find_branch(self, repository_id: str, branch: str) -> str | None:
        """Return remote branch HEAD commit SHA if it exists, or None on 404."""
        self._ensure_token()
        owner, repo = self._parse_owner_repo(repository_id)
        safe_branch = self._validate_branch_name(branch)
        url = f"{self.base_api_url}/repos/{owner}/{repo}/git/ref/heads/{safe_branch}"
        async with self._make_client() as client:
            resp = await self._request_with_retries(
                client,
                "GET",
                url,
                expected_statuses=(200, 404),
                context_label=f"inspect release branch '{safe_branch}'",
            )
            if resp.status_code == 404:
                return None
            return str(resp.json()["object"]["sha"])

    async def find_pull_request(
        self,
        repository_id: str,
        source_branch: str,
        target_branch: str,
    ) -> PullRequestMetadata | None:
        """Return existing PR (open, closed, or merged) matching branches."""
        self._ensure_token()
        owner, repo = self._parse_owner_repo(repository_id)
        safe_source = self._validate_branch_name(source_branch)
        safe_target = self._validate_branch_name(target_branch)
        url = (
            f"{self.base_api_url}/repos/{owner}/{repo}/pulls"
            f"?head={owner}:{safe_source}&base={safe_target}&state=all"
        )
        async with self._make_client() as client:
            resp = await self._request_with_retries(
                client,
                "GET",
                url,
                expected_statuses=(200,),
                context_label=f"find existing PR for '{safe_source}'",
            )
            items = resp.json()
            if not isinstance(items, list):
                raise ReleaseProviderError(
                    f"Malformed GitHub pull requests response for '{safe_source}'."
                )
            matching: list[PullRequestMetadata] = []
            for data in items:
                if not isinstance(data, dict):
                    raise ReleaseProviderError(
                        "Malformed pull request entry returned by GitHub API."
                    )
                head_info = data.get("head")
                base_info = data.get("base")
                if not isinstance(head_info, dict) or not isinstance(base_info, dict):
                    raise ReleaseProviderError(
                        "Malformed pull request branch metadata in GitHub API response."
                    )
                head_ref = str(head_info.get("ref", ""))
                base_ref = str(base_info.get("ref", ""))
                if head_ref != safe_source or base_ref != safe_target:
                    continue
                is_merged = bool(data.get("merged", False) or data.get("merged_at"))
                is_closed = str(data.get("state", "")).lower() == "closed" or is_merged
                matching.append(
                    PullRequestMetadata(
                        pr_number=data["number"],
                        title=data["title"],
                        body=data.get("body") or "",
                        source_branch=head_ref,
                        target_branch=base_ref,
                        pr_url=data["html_url"],
                        is_merged=is_merged,
                        is_closed=is_closed,
                    )
                )
            if not matching:
                return None
            for pr in matching:
                if not pr.is_closed and not pr.is_merged:
                    return pr
            for pr in matching:
                if pr.is_merged:
                    return pr
            return matching[0]

    async def verify_branch_matches_patch(
        self,
        repository_id: str,
        branch: str,
        target_branch: str,
        patch_content: str,
    ) -> str | None:
        """Verify recovery branch parent and complete tree match approved patch."""
        self._ensure_token()
        owner, repo = self._parse_owner_repo(repository_id)
        safe_branch = self._validate_branch_name(branch)
        safe_target = self._validate_branch_name(target_branch)

        try:
            parsed_diff = parse_unified_diff(
                patch_content,
                allow_deletes=True,
                allow_binary=False,
            )
        except DiffParseError as exc:
            raise ReleaseProviderError(
                f"Cannot verify malformed patch against remote branch: {exc}"
            ) from exc

        async with self._make_client() as client:
            base_ref_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/ref/heads/{safe_target}"
            )
            base_resp = await self._request_with_retries(
                client,
                "GET",
                base_ref_url,
                expected_statuses=(200,),
                context_label=f"fetch base branch '{safe_target}'",
            )
            base_obj = base_resp.json().get("object")
            if not isinstance(base_obj, dict) or not base_obj.get("sha"):
                raise ReleaseProviderError(
                    f"Malformed base ref payload for '{safe_target}'."
                )
            base_sha = str(base_obj["sha"])

            head_ref_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/ref/heads/{safe_branch}"
            )
            head_resp = await self._request_with_retries(
                client,
                "GET",
                head_ref_url,
                expected_statuses=(200,),
                context_label=f"fetch release branch '{safe_branch}'",
            )
            head_obj = head_resp.json().get("object")
            if not isinstance(head_obj, dict) or not head_obj.get("sha"):
                raise ReleaseProviderError(
                    f"Malformed release ref payload for '{safe_branch}'."
                )
            head_sha = str(head_obj["sha"])

            if head_sha == base_sha:
                # Branch was created at base commit; commit_changes not yet applied
                return None

            # 1. Validate release commit has a single parent equal to base_sha
            commit_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/commits/{head_sha}"
            )
            commit_resp = await self._request_with_retries(
                client,
                "GET",
                commit_url,
                expected_statuses=(200,),
                context_label=f"fetch release commit '{head_sha}'",
            )
            commit_data = commit_resp.json()
            if (
                not isinstance(commit_data, dict)
                or not isinstance(commit_data.get("tree"), dict)
                or not commit_data["tree"].get("sha")
            ):
                raise ReleaseProviderError(
                    f"Malformed commit metadata for recovery commit '{head_sha}'."
                )
            tree_sha = str(commit_data["tree"]["sha"])
            parents = commit_data.get("parents")
            if not isinstance(parents, list) or len(parents) != 1:
                raise ReleaseProviderError(
                    f"Recovery commit '{head_sha}' must have exactly one parent commit."
                )
            parent_entry = parents[0]
            parent_sha = (
                str(parent_entry.get("sha", ""))
                if isinstance(parent_entry, dict)
                else ""
            )
            if not parent_sha or parent_sha != base_sha:
                raise ReleaseProviderError(
                    f"Recovery commit '{head_sha}' has unexpected parent "
                    f"'{parent_sha}' (expected base commit '{base_sha}')."
                )

            # 2. Fetch full base tree for complete-tree comparison
            base_commit_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/commits/{base_sha}"
            )
            base_commit_resp = await self._request_with_retries(
                client,
                "GET",
                base_commit_url,
                expected_statuses=(200,),
                context_label=f"fetch base commit '{base_sha}'",
            )
            base_commit_data = base_commit_resp.json()
            if (
                not isinstance(base_commit_data, dict)
                or not isinstance(base_commit_data.get("tree"), dict)
                or not base_commit_data["tree"].get("sha")
            ):
                raise ReleaseProviderError(
                    f"Malformed commit metadata for base commit '{base_sha}'."
                )
            base_tree_sha = str(base_commit_data["tree"]["sha"])

            base_tree_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/trees/"
                f"{base_tree_sha}?recursive=1"
            )
            base_tree_resp = await self._request_with_retries(
                client,
                "GET",
                base_tree_url,
                expected_statuses=(200,),
                context_label="fetch base git tree for recovery verification",
            )
            base_tree_json = base_tree_resp.json()
            if (
                not isinstance(base_tree_json, dict)
                or base_tree_json.get("truncated") is True
                or not isinstance(base_tree_json.get("tree"), list)
            ):
                raise ReleaseProviderError(
                    "Base git tree response is incomplete or malformed; failing closed."
                )
            base_tree_items = {
                str(entry["path"]): str(entry.get("sha", ""))
                for entry in base_tree_json["tree"]
                if isinstance(entry, dict) and entry.get("type") == "blob"
            }

            # 3. Compute expected complete tree after applying approved patch onto base
            expected_tree_items: dict[str, str] = dict(base_tree_items)
            for file_change in parsed_diff.files:
                base_text: str | None = None
                if file_change.change_type != ChangeType.CREATE:
                    source_path = file_change.old_path or file_change.path
                    if source_path not in base_tree_items:
                        raise ReleaseProviderError(
                            f"Approved source file '{source_path}' "
                            "missing in base tree."
                        )
                    content_url = (
                        f"{self.base_api_url}/repos/{owner}/{repo}/contents/{source_path}"
                        f"?ref={parent_sha}"
                    )
                    file_resp = await self._request_with_retries(
                        client,
                        "GET",
                        content_url,
                        expected_statuses=(200,),
                        context_label=f"fetch parent file '{source_path}'",
                    )
                    file_json = file_resp.json()
                    if (
                        not isinstance(file_json, dict)
                        or file_json.get("encoding") != "base64"
                    ):
                        raise ReleaseProviderError(
                            f"Unsupported encoding for '{source_path}' on GitHub."
                        )
                    base_text = base64.b64decode(
                        str(file_json.get("content", ""))
                    ).decode("utf-8")

                new_text = apply_file_hunks(base_text, file_change)
                if file_change.change_type == ChangeType.DELETE or new_text is None:
                    expected_tree_items.pop(file_change.path, None)
                    continue
                if (
                    file_change.is_rename
                    and file_change.old_path is not None
                    and file_change.old_path != file_change.path
                ):
                    expected_tree_items.pop(file_change.old_path, None)

                blob_bytes = new_text.encode("utf-8")
                git_header = f"blob {len(blob_bytes)}\x00".encode("ascii")
                expected_blob_sha = hashlib.sha1(
                    git_header + blob_bytes, usedforsecurity=False
                ).hexdigest()
                expected_tree_items[file_change.path] = expected_blob_sha

            # 4. Fetch full recovery tree and require exact 1-to-1 equality
            tree_url = (
                f"{self.base_api_url}/repos/{owner}/{repo}/git/trees/"
                f"{tree_sha}?recursive=1"
            )
            tree_resp = await self._request_with_retries(
                client,
                "GET",
                tree_url,
                expected_statuses=(200,),
                context_label="verify recovery release git tree",
            )
            tree_json = tree_resp.json()
            if (
                not isinstance(tree_json, dict)
                or tree_json.get("truncated") is True
                or not isinstance(tree_json.get("tree"), list)
            ):
                raise ReleaseProviderError(
                    "Recovery git tree response is incomplete or malformed; "
                    "failing closed."
                )
            head_tree_items = {
                str(entry["path"]): str(entry.get("sha", ""))
                for entry in tree_json["tree"]
                if isinstance(entry, dict) and entry.get("type") == "blob"
            }

            extra_paths = sorted(set(head_tree_items) - set(expected_tree_items))
            if extra_paths:
                raise ReleaseProviderError(
                    f"Unapproved extra file(s) present on recovery branch: "
                    f"{', '.join(extra_paths)}"
                )
            missing_paths = sorted(set(expected_tree_items) - set(head_tree_items))
            if missing_paths:
                raise ReleaseProviderError(
                    f"Expected file(s) missing from recovery branch: "
                    f"{', '.join(missing_paths)}"
                )
            for path, expected_sha in expected_tree_items.items():
                if head_tree_items[path] != expected_sha:
                    raise ReleaseProviderError(
                        f"Recovery branch tree mismatch for '{path}'."
                    )
            return head_sha
