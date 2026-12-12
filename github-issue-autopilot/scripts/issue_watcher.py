#!/usr/bin/env python3
"""Poll GitHub Issues and dispatch visible, supervised Orca worktrees."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
    try:
        import msvcrt  # type: ignore[import-not-found]
    except ImportError:
        msvcrt = None  # type: ignore[assignment]

CONFIG_VERSIONS = {2, 3}
LEDGER_VERSION = 6
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
RECEIPT = re.compile(r"(?m)^[ \t]*AUTOPILOT_RESULT: (\{[^\r\n]+\})[ \t]*$")
RECEIPT_START = re.compile(r"^[ \t]*AUTOPILOT_RESULT: (\{.*)$")
BRANCH_SYNC_RECEIPT_START = re.compile(r"^[ \t]*AUTOPILOT_BRANCH_SYNC_RESULT: (\{.*)$")
BRANCH_SYNC_STATES = {"resolved", "needs-human", "failed", "blocked"}
BRANCH_SYNC_META_PREFIX = "branch_sync:"
DEPENDENCY_LINE = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?(?:blocked[\s_-]*by|depends[\s_-]*on|前置依赖|依赖|阻塞于)(?:\*\*)?\s*[:：]\s*(.+)$"
)
CONFLICT_GROUP_LINE = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?(?:conflict[\s_-]*groups?|scopes?|冲突分组|冲突组|作用域|串行分组|串行组)(?:\*\*)?\s*[:：]\s*(.+)$"
)
CONFLICT_GROUP_LABEL = re.compile(
    r"(?i)^(?:conflict[-_]?groups?|conflict|scopes?|group)\s*:\s*(.+)$"
)
CONFLICT_GROUP_SPLIT = re.compile(r"[,，、]+")
CONFLICT_GROUP_TRAILING_NOTE = re.compile(r"\s*(?:\([^()]*\)|（[^（）]*）)\s*$")
CONFLICT_GROUP_TOKEN = re.compile(
    r"^[a-z0-9\u4e00-\u9fff](?:[a-z0-9\u4e00-\u9fff._/-]{0,62}[a-z0-9\u4e00-\u9fff])?$"
)
CONFLICT_GROUP_PLACEHOLDERS = {"none", "null", "n/a", "na", "nil", "tbd", "无", "暂无", "待确认"}
FENCED_CODE_BLOCK = re.compile(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$")
ISSUE_REF = re.compile(r"(?:#|https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/)(\d+)\b")
CHILD_STATES = {"succeeded", "ready-for-review", "needs-human", "blocked", "failed"}
STOPPED_STATES = {
    "ready-for-review", "publish-pending", "pr-open", "merged",
    "needs-human", "blocked", "failed", "discarded",
}
RESOLVED_DEPENDENCY_STATES = {"accepted", "merged"}
CONFLICT_GROUP_ACTIVE_STATES = {"claimed", "running", "ready-for-review", "publish-pending", "pr-open"}
PRUNABLE_ATTEMPT_STATES = {"failed", "discarded", "rejected"}
PROTECTED_ISSUE_STATES = {
    "claimed", "running", "ready-for-review", "publish-pending", "pr-open", "needs-human",
}
PUBLICATION_MODES = {"auto-merge", "pr-only", "never"}
MERGE_METHODS = {"squash", "merge", "rebase"}
WORKER_MODES = {"standard", "lite"}
LOCAL_DEV_LOCK_FILENAME = "autopilot-local-dev.lock.json"
LOCAL_DEV_LOCK_TTL_SECONDS = 7200
AUTO_STASH_META_PREFIX = "auto_stash:"
THRASH_META_PREFIX = "thrash:"
WAIT_NUDGE_META_PREFIX = "wait_nudge:"
BATCH_CIRCUIT_BREAKER_KEY = "batch_circuit_breaker"
BATCH_CONSECUTIVE_FAILURES_KEY = "batch_consecutive_failures"
COORDINATOR_HEARTBEAT_KEY = "coordinator_heartbeat"
COORDINATOR_PID_KEY = "coordinator_pid"
DEFAULT_SUBPROCESS_TIMEOUT_SECONDS = 120.0
DEFAULT_WORKER_START_TIMEOUT_MS = 300000
REPO_PATH_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)(?![A-Za-z0-9_./-])"
)
SENSITIVE_WORKTREE_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:\.env(?:\.(?!example$|sample$|template$)[^/]+)?|.*\.(?:pem|key|p12|pfx)|id_(?:rsa|ed25519|ecdsa).*|.*(?:credentials|secret|token)s?\.(?:json|ya?ml|toml|ini))$"
)
TRANSIENT_NETWORK_PATTERNS = (
    "request: eof",
    "early eof",
    "unexpected eof",
    "could not resolve host",
    "temporary failure in name resolution",
    "no such host",
    "nodename nor servname provided",
    "network is unreachable",
    "no route to host",
    "connection refused",
    "connection reset",
    "software caused connection abort",
    "broken pipe",
    "tls handshake timeout",
    "i/o timeout",
    "operation timed out",
    "connection timed out",
    "command timed out",
    "unable to access 'https://",
    "failed to connect to github.com",
    "rpc failed",
    "the remote end hung up unexpectedly",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "secondary rate limit",
    "api rate limit exceeded",
)
TRANSIENT_MERGE_PATTERNS = (
    "base branch was modified",
    "head branch was modified",
    "mergeability",
    "was not mergeable",
    "try again",
)
PROTECTED_BRANCH_PUSH_PATTERNS = (
    "gh006",
    "protected branch update failed",
    "protected branch hook declined",
    "changes must be made through a pull request",
)
GITHUB_ACTIONS_RUN_URL_RE = re.compile(r"/actions/runs/(\d+)")
CI_FAILURE_CONCLUSIONS = {
    "FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE",
}
CI_PENDING_STATES = {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "EXPECTED", "REQUESTED"}


class WatcherError(RuntimeError):
    pass


class OrcaIdentityError(WatcherError):
    pass


class OrcaEvidenceError(WatcherError):
    pass


class OrcaCommandError(WatcherError):
    def __init__(self, message: str, response: dict[str, Any]) -> None:
        super().__init__(message)
        self.response = response


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(value: dt.datetime | None = None) -> str:
    return (value or now()).replace(microsecond=0).isoformat()


def parse_time(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise WatcherError(f"timestamp must include a timezone: {value}")
    return parsed.astimezone(dt.timezone.utc)


def load_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WatcherError(f"file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise WatcherError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise WatcherError(f"expected a JSON object: {path}")
    return value


def expand_path(value: str, base: Path) -> Path:
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    return (path if path.is_absolute() else base / path).resolve()


def load_config(path: Path) -> dict[str, Any]:
    config = load_object(path)
    if config.get("schema_version") not in CONFIG_VERSIONS:
        raise WatcherError("config schema_version must be 2 or 3")
    base = path.resolve().parent
    config["state_db"] = expand_path(str(config.get("state_db", "autopilot.sqlite3")), base)
    repositories = config.get("repositories")
    if not isinstance(repositories, list) or not repositories:
        raise WatcherError("repositories must be a non-empty array")
    for item in repositories:
        if not isinstance(item, dict) or not REPOSITORY.fullmatch(str(item.get("repository", ""))):
            raise WatcherError("every repository must use owner/name")
        if not isinstance(item.get("author"), str) or not item["author"].strip():
            raise WatcherError(f"{item.get('repository')}: author is required")
        if "activate_after" in item:
            item["activate_after"] = parse_time(str(item["activate_after"]))
        item["repo_path"] = expand_path(str(item.get("repo_path", "")), base)
        if not item["repo_path"].is_dir():
            raise WatcherError(f"repo_path is not a directory: {item['repo_path']}")
        labels = item.get("labels", [])
        if not isinstance(labels, list) or any(not isinstance(label, str) or not label for label in labels):
            raise WatcherError(f"{item['repository']}: labels must be strings")
        try:
            config["state_db"].relative_to(item["repo_path"])
        except ValueError:
            pass
        else:
            raise WatcherError("state_db must be outside every managed repository")
    orca = config.get("orca")
    if not isinstance(orca, dict) or not isinstance(orca.get("cli"), str) or not orca["cli"]:
        raise WatcherError("orca.cli is required")
    default_agent = orca.get("default_agent")
    allowed_agents = orca.get("allowed_agents")
    if not isinstance(default_agent, str) or not default_agent:
        raise WatcherError("orca.default_agent is required")
    if (not isinstance(allowed_agents, list) or not allowed_agents
            or any(not isinstance(agent, str) or not agent for agent in allowed_agents)):
        raise WatcherError("orca.allowed_agents must be a non-empty string array")
    if default_agent not in allowed_agents:
        raise WatcherError("orca.default_agent must be included in orca.allowed_agents")
    handoff_agent = orca.get("handoff_agent")
    if handoff_agent is not None:
        if not isinstance(handoff_agent, str):
            raise WatcherError("orca.handoff_agent must be a string or null")
        handoff_agent = handoff_agent.strip() or None
    orca["handoff_agent"] = handoff_agent
    orca["setup"] = orca.get("setup", "run")
    if orca["setup"] not in {"run", "skip", "inherit"}:
        raise WatcherError("orca.setup must be run, skip, or inherit")
    lease = int(config.get("lease_timeout_seconds", 3000))
    if lease < 1:
        raise WatcherError("lease_timeout_seconds must be positive")
    config["lease_timeout_seconds"] = lease
    worker_timeout = int(config.get("worker_timeout_seconds", 2700))
    if worker_timeout < 1:
        raise WatcherError("worker_timeout_seconds must be positive")
    config["worker_timeout_seconds"] = worker_timeout
    heartbeat_timeout = int(config.get("heartbeat_timeout_seconds", 900))
    if heartbeat_timeout < 0:
        raise WatcherError("heartbeat_timeout_seconds must be non-negative")
    config["heartbeat_timeout_seconds"] = heartbeat_timeout
    config["poll_interval_seconds"] = max(1, int(config.get("poll_interval_seconds", 180)))
    config["worker_start_timeout_ms"] = max(
        10000, int(config.get("worker_start_timeout_ms", DEFAULT_WORKER_START_TIMEOUT_MS))
    )
    config["max_attempts"] = int(config.get("max_attempts", 2))
    if config["max_attempts"] < 1:
        raise WatcherError("max_attempts must be positive")
    config["max_concurrent_workers"] = max(1, min(3, int(config.get("max_concurrent_workers", 3))))
    policy = config.get("policy", {})
    if policy.get("scope_approval") != "eligible-issue":
        raise WatcherError("policy.scope_approval must be eligible-issue")
    publication = policy.get("publication", "auto-merge")
    if publication not in PUBLICATION_MODES:
        raise WatcherError("policy.publication must be auto-merge, pr-only, or never")
    policy["publication"] = publication
    merge_method = policy.get("merge_method", "squash")
    if merge_method not in MERGE_METHODS:
        raise WatcherError("policy.merge_method must be squash, merge, or rebase")
    policy["merge_method"] = merge_method
    pre_merge_commands = policy.get("pre_merge_commands", [])
    if (not isinstance(pre_merge_commands, list)
            or any(not isinstance(cmd, str) or not cmd.strip() for cmd in pre_merge_commands)):
        raise WatcherError("policy.pre_merge_commands must be an array of non-empty command strings")
    policy["pre_merge_commands"] = pre_merge_commands
    policy["require_ci"] = bool(policy.get("require_ci", True))
    policy["sync_local_branch"] = bool(policy.get("sync_local_branch", True))
    policy["auto_push_local_branch"] = bool(
        policy.get("auto_push_local_branch", publication == "auto-merge")
    )
    policy["auto_clean_local_worktree"] = bool(
        policy.get("auto_clean_local_worktree", publication == "auto-merge")
    )
    policy["transient_network_retry"] = bool(
        policy.get("transient_network_retry", publication == "auto-merge")
    )
    policy["unattended_decisions"] = bool(
        policy.get("unattended_decisions", publication == "auto-merge")
    )
    policy["auto_sync_pr_on_protected_branch"] = bool(
        policy.get("auto_sync_pr_on_protected_branch", publication == "auto-merge")
    )
    ci_grace = int(policy.get("ci_registration_grace_seconds", 90))
    if ci_grace < 0:
        raise WatcherError("policy.ci_registration_grace_seconds must be non-negative")
    policy["ci_registration_grace_seconds"] = ci_grace
    ci_pending_timeout = int(policy.get("ci_pending_timeout_seconds", 2700))
    if ci_pending_timeout < 0:
        raise WatcherError("policy.ci_pending_timeout_seconds must be non-negative")
    policy["ci_pending_timeout_seconds"] = ci_pending_timeout
    max_ci_reruns = int(policy.get("max_ci_reruns", 1 if publication == "auto-merge" else 0))
    if max_ci_reruns < 0:
        raise WatcherError("policy.max_ci_reruns must be non-negative")
    policy["max_ci_reruns"] = max_ci_reruns
    max_consecutive_batch_failures = int(
        policy.get("max_consecutive_batch_failures", 3 if publication == "auto-merge" else 0)
    )
    if max_consecutive_batch_failures < 0:
        raise WatcherError("policy.max_consecutive_batch_failures must be non-negative")
    policy["max_consecutive_batch_failures"] = max_consecutive_batch_failures
    max_conflict_resolutions = int(policy.get("max_conflict_resolutions", 2))
    if max_conflict_resolutions < 0:
        raise WatcherError("policy.max_conflict_resolutions must be non-negative")
    policy["max_conflict_resolutions"] = max_conflict_resolutions
    max_branch_sync_resolutions = int(policy.get("max_branch_sync_resolutions", 2))
    if max_branch_sync_resolutions < 0:
        raise WatcherError("policy.max_branch_sync_resolutions must be non-negative")
    policy["max_branch_sync_resolutions"] = max_branch_sync_resolutions
    worker_mode = str(policy.get("worker_mode", "standard")).strip() or "standard"
    if worker_mode not in WORKER_MODES:
        raise WatcherError("policy.worker_mode must be standard or lite")
    policy["worker_mode"] = worker_mode
    if policy.get("max_risk", "medium") not in {"low", "medium"}:
        raise WatcherError("policy.max_risk must be low or medium")
    config["policy"] = policy
    if config.get("schema_version") == 3:
        scheduler = config.get("scheduler")
        if (not isinstance(scheduler, dict)
                or scheduler.get("backend") != "orca-automation"
                or not isinstance(scheduler.get("automation_id"), str)
                or not scheduler["automation_id"]):
            raise WatcherError("schema v3 requires an Orca Automation scheduler ID")
    return config


def parse_issue_dependencies(body: str, repository: str | None = None) -> list[int]:
    if not isinstance(body, str) or not body:
        return []
    found: set[int] = set()
    for match in DEPENDENCY_LINE.finditer(body):
        segment = match.group(1)
        for ref in ISSUE_REF.finditer(segment):
            raw = ref.group(0)
            if repository and raw.startswith("https://github.com/"):
                expected_prefix = f"https://github.com/{repository.lower()}/issues/"
                if not raw.lower().startswith(expected_prefix):
                    continue
            number = int(ref.group(1))
            if number > 0:
                found.add(number)
    return sorted(found)


def normalize_depends_on(value: Any) -> list[int]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    result: set[int] = set()
    for item in value:
        if isinstance(item, int) and not isinstance(item, bool) and item > 0:
            result.add(item)
    return sorted(result)


def _strip_fenced_code_blocks(text: str) -> str:
    return FENCED_CODE_BLOCK.sub("", text)


def _normalize_conflict_group_token(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    token = raw.strip()
    if not token:
        return None
    while True:
        updated = CONFLICT_GROUP_TRAILING_NOTE.sub("", token).strip()
        updated = updated.strip("`'\"“”‘’[]<>")
        updated = updated.strip()
        if updated == token:
            break
        token = updated
    token = token.lower()
    if not token or token in CONFLICT_GROUP_PLACEHOLDERS:
        return None
    if ".." in token or "//" in token:
        return None
    if not CONFLICT_GROUP_TOKEN.fullmatch(token):
        return None
    return token


def parse_issue_conflict_groups(body: str, labels: list[Any] | None = None) -> list[str]:
    found: set[str] = set()
    if isinstance(body, str) and body:
        cleaned_body = _strip_fenced_code_blocks(body)
        for match in CONFLICT_GROUP_LINE.finditer(cleaned_body):
            segment = match.group(1)
            for part in CONFLICT_GROUP_SPLIT.split(segment):
                token = _normalize_conflict_group_token(part)
                if token:
                    found.add(token)
    if isinstance(labels, list):
        for item in labels:
            name = item.get("name", "") if isinstance(item, dict) else item
            if not isinstance(name, str) or not name:
                continue
            match = CONFLICT_GROUP_LABEL.fullmatch(name.strip())
            if not match:
                continue
            for part in CONFLICT_GROUP_SPLIT.split(match.group(1)):
                token = _normalize_conflict_group_token(part)
                if token:
                    found.add(token)
    return sorted(found)


def normalize_conflict_groups(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    result: set[str] = set()
    for item in value:
        if isinstance(item, str):
            token = _normalize_conflict_group_token(item)
            if token:
                result.add(token)
    return sorted(result)


def infer_repo_path_conflict_groups(
    repo_path: Path | None,
    title: str,
    body: str,
) -> list[str]:
    """Infer conflict groups from existing repository file/directory paths mentioned in prose
    when an Issue (such as a `/direct` one-liner) omits an explicit `冲突分组:` declaration.
    Uses only local filesystem lookups (zero subprocess calls).
    """
    if repo_path is None or not repo_path.is_dir():
        return []
    combined = _strip_fenced_code_blocks(f"{title or ''}\n{body or ''}")
    if "/" not in combined:
        return []
    resolved_root = repo_path.resolve()
    found: set[str] = set()
    for match in REPO_PATH_CANDIDATE_RE.finditer(combined):
        raw = match.group(1).strip().strip("`'\".,;:()[]<>").lstrip("./")
        if not raw or ".." in raw or raw.startswith(("http/", "https/", "github.com/")):
            continue
        candidate = (resolved_root / raw).resolve()
        try:
            rel = candidate.relative_to(resolved_root)
        except ValueError:
            continue
        if not candidate.exists() or (rel.parts and rel.parts[0] == ".git"):
            continue
        rel_posix = rel.as_posix()
        token = _normalize_conflict_group_token(rel_posix)
        if token:
            found.add(token)
    return sorted(found)[:6]


def is_transient_network_error(message: str) -> bool:
    lowered = (message or "").lower()
    return any(pattern in lowered for pattern in TRANSIENT_NETWORK_PATTERNS)


def is_transient_merge_error(message: str) -> bool:
    lowered = (message or "").lower()
    return is_transient_network_error(lowered) or any(
        pattern in lowered for pattern in TRANSIENT_MERGE_PATTERNS
    )


def is_protected_branch_push_error(message: str) -> bool:
    lowered = (message or "").lower()
    return any(pattern in lowered for pattern in PROTECTED_BRANCH_PUSH_PATTERNS)


def receipt_file_path(state_db: Path, run_id: str) -> Path:
    return state_db.parent / "receipts" / f"{run_id}.json"


def load_file_receipt(
    state_db: Path,
    run_id: str | None,
    *,
    branch_sync: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(run_id, str) or not run_id.strip():
        return None
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", run_id.strip())
    path = state_db.parent / "receipts" / f"{safe_name}.json"
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    if raw.startswith("AUTOPILOT_RESULT:"):
        raw = raw.removeprefix("AUTOPILOT_RESULT:").strip()
    elif raw.startswith("AUTOPILOT_BRANCH_SYNC_RESULT:"):
        raw = raw.removeprefix("AUTOPILOT_BRANCH_SYNC_RESULT:").strip()
    if branch_sync:
        return _valid_branch_sync_receipt_dict(raw)
    parsed = _valid_receipt_dict(raw)
    if parsed is not None and is_placeholder_receipt(parsed):
        return None
    return parsed


@contextmanager
def coordinator_singleton_lock(state_db: Path) -> Iterator[bool]:
    """Acquire a non-blocking OS file lock so two coordinator daemons never split-brain."""
    lock_path = state_db.parent / f"{state_db.name}.coordinator.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                acquired = False
        elif msvcrt is not None:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            acquired = True
        if acquired:
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps({"pid": os.getpid(), "started_at": iso()}) + "\n")
            handle.flush()
        yield acquired
    finally:
        if acquired:
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        handle.close()


class SleepInhibitor:
    """Keep the host awake (display allowed to sleep) while unattended tasks are active."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[str] | None = None

    def sync(self, active: bool) -> None:
        if active:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._proc = None
            if sys.platform == "darwin" and shutil.which("caffeinate"):
                try:
                    self._proc = subprocess.Popen(
                        ["caffeinate", "-i", "-s", "-w", str(os.getpid())],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        text=True,
                    )
                except OSError:
                    self._proc = None
        else:
            self.stop()

    def stop(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self._proc.kill()
                except OSError:
                    pass
            finally:
                self._proc = None


def find_dependency_cycle(start: int, graph: dict[int, list[int]]) -> list[int] | None:
    path: list[int] = []
    index: dict[int, int] = {}
    visited: set[int] = set()

    def dfs(node: int) -> list[int] | None:
        if node in index:
            return [*path[index[node]:], node]
        if node in visited:
            return None
        index[node] = len(path)
        path.append(node)
        for dep in graph.get(node, []):
            cycle = dfs(dep)
            if cycle is not None:
                return cycle
        path.pop()
        del index[node]
        visited.add(node)
        return None

    return dfs(start)


class Ledger:
    """SQLite queue with immutable Issue identities and per-attempt history."""

    _open_connections: set[sqlite3.Connection] = set()

    def __init__(self, path: Path, lease_seconds: int, max_attempts: int = 2) -> None:
        self.path = path
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=30, isolation_level=None)
        self._open_connections.add(self.connection)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self._closed = False
        self._initialize()

    def close(self) -> None:
        conn = getattr(self, "connection", None)
        if conn is not None:
            self._open_connections.discard(conn)
            if not getattr(self, "_closed", True):
                self._closed = True
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def __del__(self) -> None:
        self.close()

    @classmethod
    def close_all(cls) -> None:
        for conn in list(cls._open_connections):
            cls._open_connections.discard(conn)
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _initialize(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS issues (
              node_id TEXT PRIMARY KEY, repository TEXT NOT NULL, issue_number INTEGER NOT NULL,
              url TEXT NOT NULL UNIQUE, title TEXT NOT NULL, created_at TEXT NOT NULL,
              issue_updated_at TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
              lease_started_at TEXT, lease_owner TEXT, pid INTEGER, summary TEXT,
              returncode INTEGER, log_path TEXT, depends_on TEXT NOT NULL DEFAULT '[]',
              conflict_groups TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              node_id TEXT NOT NULL REFERENCES issues(node_id), at TEXT NOT NULL,
              kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS attempts (
              node_id TEXT NOT NULL REFERENCES issues(node_id), attempt_number INTEGER NOT NULL,
              status TEXT NOT NULL, lease_started_at TEXT, lease_owner TEXT, pid INTEGER,
              run_id TEXT, worktree_path TEXT, branch TEXT, base_sha TEXT, head_sha TEXT,
              summary TEXT, returncode INTEGER, log_path TEXT, agent_id TEXT,
              orca_task_id TEXT, orca_dispatch_id TEXT, orca_worktree_id TEXT,
              last_heartbeat TEXT, output_digest TEXT, failure_patch_path TEXT,
              pr_number INTEGER, pr_url TEXT, merged_at TEXT,
              PRIMARY KEY(node_id, attempt_number)
            );
            """
        )
        row = self.connection.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
        if row is None:
            self.connection.execute("INSERT INTO metadata(key, value) VALUES ('schema_version', ?)",
                                    (str(LEDGER_VERSION),))
        elif row[0] == "1":
            self._migrate_v1()
            self._migrate_v2()
            self._migrate_v3()
            self._migrate_v4()
            self._migrate_v5()
            self.connection.execute("UPDATE metadata SET value=? WHERE key='schema_version'",
                                    (str(LEDGER_VERSION),))
        elif row[0] == "2":
            self._migrate_v2()
            self._migrate_v3()
            self._migrate_v4()
            self._migrate_v5()
            self.connection.execute("UPDATE metadata SET value=? WHERE key='schema_version'",
                                    (str(LEDGER_VERSION),))
        elif row[0] == "3":
            self._migrate_v3()
            self._migrate_v4()
            self._migrate_v5()
            self.connection.execute("UPDATE metadata SET value=? WHERE key='schema_version'",
                                    (str(LEDGER_VERSION),))
        elif row[0] == "4":
            self._migrate_v4()
            self._migrate_v5()
            self.connection.execute("UPDATE metadata SET value=? WHERE key='schema_version'",
                                    (str(LEDGER_VERSION),))
        elif row[0] == "5":
            self._migrate_v5()
            self.connection.execute("UPDATE metadata SET value=? WHERE key='schema_version'",
                                    (str(LEDGER_VERSION),))
        elif row[0] != str(LEDGER_VERSION):
            raise WatcherError(f"unsupported ledger schema version: {row[0]}")

    def _migrate_v1(self) -> None:
        for row in self.connection.execute("SELECT * FROM issues WHERE attempts > 0").fetchall():
            status = "ready-for-review" if row["status"] == "succeeded" else row["status"]
            self.connection.execute(
                """INSERT OR IGNORE INTO attempts
                   (node_id, attempt_number, status, lease_started_at, lease_owner, pid,
                    summary, returncode, log_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (row["node_id"], row["attempts"], status, row["lease_started_at"], row["lease_owner"],
                 row["pid"], row["summary"], row["returncode"], row["log_path"]),
            )
            self.connection.execute("UPDATE issues SET status=? WHERE node_id=?", (status, row["node_id"]))

    def _migrate_v2(self) -> None:
        existing = {row[1] for row in self.connection.execute("PRAGMA table_info(attempts)")}
        for name in ("agent_id", "orca_task_id", "orca_dispatch_id", "orca_worktree_id"):
            if name not in existing:
                self.connection.execute(f"ALTER TABLE attempts ADD COLUMN {name} TEXT")

    def _migrate_v3(self) -> None:
        issue_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(issues)")}
        if "depends_on" not in issue_columns:
            self.connection.execute("ALTER TABLE issues ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]'")
        attempt_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(attempts)")}
        for name in ("last_heartbeat", "output_digest", "failure_patch_path"):
            if name not in attempt_columns:
                self.connection.execute(f"ALTER TABLE attempts ADD COLUMN {name} TEXT")

    def _migrate_v4(self) -> None:
        attempt_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(attempts)")}
        if "pr_number" not in attempt_columns:
            self.connection.execute("ALTER TABLE attempts ADD COLUMN pr_number INTEGER")
        for name in ("pr_url", "merged_at"):
            if name not in attempt_columns:
                self.connection.execute(f"ALTER TABLE attempts ADD COLUMN {name} TEXT")

    def _migrate_v5(self) -> None:
        issue_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(issues)")}
        if "conflict_groups" not in issue_columns:
            self.connection.execute(
                "ALTER TABLE issues ADD COLUMN conflict_groups TEXT NOT NULL DEFAULT '[]'"
            )

    def metadata(self, key: str) -> str | None:
        row = self.connection.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else None

    def set_metadata(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO metadata(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value),
        )

    def delete_metadata(self, key: str) -> None:
        self.connection.execute("DELETE FROM metadata WHERE key=?", (key,))

    def branch_sync_state(self, repository: str) -> dict[str, Any] | None:
        raw = self.metadata(f"{BRANCH_SYNC_META_PREFIX}{repository}")
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def set_branch_sync_state(self, repository: str, state: dict[str, Any]) -> None:
        self.set_metadata(
            f"{BRANCH_SYNC_META_PREFIX}{repository}",
            json.dumps(state, ensure_ascii=False, sort_keys=True),
        )

    def clear_branch_sync_state(self, repository: str) -> None:
        self.delete_metadata(f"{BRANCH_SYNC_META_PREFIX}{repository}")

    def all_branch_sync_states(self) -> dict[str, dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT key, value FROM metadata WHERE key LIKE ?",
            (f"{BRANCH_SYNC_META_PREFIX}%",),
        ).fetchall()
        states: dict[str, dict[str, Any]] = {}
        for row in rows:
            repo_key = str(row["key"]).removeprefix(BRANCH_SYNC_META_PREFIX)
            try:
                parsed = json.loads(str(row["value"]))
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                states[repo_key] = parsed
        return states

    def auto_stash_state(self, repository: str) -> dict[str, Any] | None:
        raw = self.metadata(f"{AUTO_STASH_META_PREFIX}{repository}")
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def set_auto_stash_state(self, repository: str, state: dict[str, Any]) -> None:
        self.set_metadata(
            f"{AUTO_STASH_META_PREFIX}{repository}",
            json.dumps(state, ensure_ascii=False, sort_keys=True),
        )

    def clear_auto_stash_state(self, repository: str) -> None:
        self.delete_metadata(f"{AUTO_STASH_META_PREFIX}{repository}")

    def all_auto_stash_states(self) -> dict[str, dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT key, value FROM metadata WHERE key LIKE ?",
            (f"{AUTO_STASH_META_PREFIX}%",),
        ).fetchall()
        states: dict[str, dict[str, Any]] = {}
        for row in rows:
            repo_key = str(row["key"]).removeprefix(AUTO_STASH_META_PREFIX)
            try:
                parsed = json.loads(str(row["value"]))
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                states[repo_key] = parsed
        return states

    def batch_circuit_breaker(self) -> dict[str, Any] | None:
        raw = self.metadata(BATCH_CIRCUIT_BREAKER_KEY)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def clear_batch_circuit_breaker(self) -> None:
        self.delete_metadata(BATCH_CIRCUIT_BREAKER_KEY)
        self.delete_metadata(BATCH_CONSECUTIVE_FAILURES_KEY)

    def record_batch_outcome(
        self,
        node_id: str,
        *,
        succeeded: bool,
        max_consecutive_failures: int = 0,
        summary: str = "",
        reason: str = "",
        issue_number: int | None = None,
        at: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        if succeeded:
            self.clear_batch_circuit_breaker()
            return None
        if max_consecutive_failures <= 0:
            return None
        msg = summary or reason
        stamp = iso(at)
        raw = self.metadata(BATCH_CONSECUTIVE_FAILURES_KEY)
        entries: list[dict[str, Any]] = []
        if raw:
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, list):
                    entries = [item for item in loaded if isinstance(item, dict)]
            except json.JSONDecodeError:
                entries = []
        entries = [item for item in entries if item.get("node_id") != node_id]
        entries.append({
            "node_id": node_id,
            "issue_number": issue_number,
            "summary": (msg or "")[:200],
            "at": stamp,
        })
        self.set_metadata(BATCH_CONSECUTIVE_FAILURES_KEY, json.dumps(entries, ensure_ascii=False))
        if len(entries) >= max_consecutive_failures:
            breaker = {
                "active": True,
                "tripped_at": stamp,
                "consecutive_failures": len(entries),
                "threshold": max_consecutive_failures,
                "recent_failures": entries[-max_consecutive_failures:],
                "summary": (
                    f"Paused new Issue claims after {len(entries)} consecutive distinct-Issue "
                    f"failures to prevent runaway token burn. Latest: {(msg or 'task failed')[:160]}"
                ),
            }
            self.set_metadata(BATCH_CIRCUIT_BREAKER_KEY, json.dumps(breaker, ensure_ascii=False, sort_keys=True))
            return breaker
        return None

    def _reopen_baseline_attempts_in_tx(self, node_id: str) -> tuple[int, int]:
        row = self.connection.execute(
            "SELECT id, detail FROM events WHERE node_id=? AND kind='reopened_requeued' ORDER BY id DESC LIMIT 1",
            (node_id,),
        ).fetchone()
        if row is None:
            return 0, 0
        try:
            detail = json.loads(row["detail"])
            return int(row["id"]), int(detail.get("baseline_attempts", 0))
        except (json.JSONDecodeError, TypeError, ValueError):
            return int(row["id"]), 0

    def _implementation_attempt_count_in_tx(self, node_id: str) -> int:
        reopen_event_id, baseline_attempts = self._reopen_baseline_attempts_in_tx(node_id)
        total_row = self.connection.execute(
            "SELECT attempts FROM issues WHERE node_id=?", (node_id,),
        ).fetchone()
        total = int(total_row[0]) if total_row else 0
        conflict_row = self.connection.execute(
            "SELECT COUNT(*) FROM events WHERE node_id=? AND kind='pr_conflict_requeued' AND id > ?",
            (node_id, reopen_event_id),
        ).fetchone()
        conflicts = int(conflict_row[0]) if conflict_row else 0
        return max(0, (total - baseline_attempts) - conflicts)

    def implementation_attempt_count(self, node_id: str) -> int:
        return self._implementation_attempt_count_in_tx(node_id)

    def _has_identical_consecutive_failure_in_tx(self, node_id: str) -> str | None:
        _, baseline_attempts = self._reopen_baseline_attempts_in_tx(node_id)
        rows = self.connection.execute(
            """SELECT attempt_number, status, summary, failure_patch_path
               FROM attempts WHERE node_id=? AND attempt_number > ?
               ORDER BY attempt_number DESC LIMIT 2""",
            (node_id, baseline_attempts),
        ).fetchall()
        if len(rows) < 2:
            return None
        latest, prev = rows[0], rows[1]
        if latest["status"] != "failed" or prev["status"] != "failed":
            return None
        s1 = (str(latest["summary"] or "").strip())
        s2 = (str(prev["summary"] or "").strip())
        p1 = latest["failure_patch_path"]
        p2 = prev["failure_patch_path"]
        if not p1 or not p2 or not Path(str(p1)).is_file() or not Path(str(p2)).is_file():
            return None
        try:
            h1 = hashlib.sha256(Path(str(p1)).read_bytes()).hexdigest()
            h2 = hashlib.sha256(Path(str(p2)).read_bytes()).hexdigest()
        except OSError:
            return None
        if s1 and s1 == s2 and h1 == h2:
            return s1
        return None

    def enqueue(self, issue: dict[str, Any]) -> bool:
        depends_on = normalize_depends_on(
            issue.get("depends_on")
            if "depends_on" in issue
            else parse_issue_dependencies(str(issue.get("body", "")), issue.get("repository"))
        )
        conflict_groups = normalize_conflict_groups(
            issue.get("conflict_groups")
            if "conflict_groups" in issue
            else parse_issue_conflict_groups(str(issue.get("body", "")), labels=issue.get("labels"))
        )
        depends_json = json.dumps(depends_on, separators=(",", ":"))
        conflict_groups_json = json.dumps(conflict_groups, ensure_ascii=False, separators=(",", ":"))
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            changed = False
            cursor = self.connection.execute(
                """INSERT OR IGNORE INTO issues
                   (node_id, repository, issue_number, url, title, created_at, issue_updated_at,
                    status, depends_on, conflict_groups)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                (issue["id"], issue["repository"], issue["number"], issue["url"], issue.get("title", ""),
                 issue["createdAt"], issue["updatedAt"], depends_json, conflict_groups_json),
            )
            if cursor.rowcount > 0:
                changed = True
                self._event(
                    issue["id"],
                    "discovered",
                    {"url": issue["url"], "depends_on": depends_on, "conflict_groups": conflict_groups},
                )
            else:
                self.connection.execute(
                    """UPDATE issues SET depends_on=?, conflict_groups=?
                       WHERE node_id=? AND status IN ('queued', 'retry-pending', 'failed')""",
                    (depends_json, conflict_groups_json, issue["id"]),
                )
                existing = self.connection.execute(
                    "SELECT status, attempts, issue_updated_at FROM issues WHERE node_id=?",
                    (issue["id"],),
                ).fetchone()
                if existing is not None and existing["status"] in {"merged", "accepted"}:
                    merged_row = self.connection.execute(
                        "SELECT MAX(merged_at) FROM attempts WHERE node_id=? AND merged_at IS NOT NULL",
                        (issue["id"],),
                    ).fetchone()
                    ref_ts = (merged_row[0] if merged_row and merged_row[0] else None) or existing["issue_updated_at"]
                    try:
                        is_reopened = bool(ref_ts) and parse_time(str(issue["updatedAt"])) > parse_time(str(ref_ts))
                    except WatcherError:
                        is_reopened = False
                    if is_reopened:
                        upd = self.connection.execute(
                            """UPDATE issues SET status='retry-pending', title=?, issue_updated_at=?,
                               depends_on=?, conflict_groups=?, lease_started_at=NULL, lease_owner=NULL,
                               pid=NULL, summary=NULL, returncode=NULL, log_path=NULL
                               WHERE node_id=?""",
                            (issue.get("title", ""), issue["updatedAt"], depends_json, conflict_groups_json,
                             issue["id"]),
                        )
                        if upd.rowcount > 0:
                            changed = True
                            self._event(issue["id"], "reopened_requeued", {
                                "baseline_attempts": int(existing["attempts"]),
                                "updated_at": issue["updatedAt"],
                            })
                        self.connection.execute("COMMIT")
                        return changed
                if existing is not None and existing["status"] == "failed":
                    repeated_summary = self._has_identical_consecutive_failure_in_tx(issue["id"])
                    if repeated_summary is not None:
                        cb_summary = f"circuit-break: identical repeated failure patch and error ({repeated_summary[:180]})"
                        self.connection.execute(
                            "UPDATE issues SET status='needs-human', summary=? WHERE node_id=?",
                            (cb_summary, issue["id"]),
                        )
                        self._event(issue["id"], "identical_failure_circuit_break", {"summary": cb_summary})
                        self.connection.execute("COMMIT")
                        return False
                    dev_attempts = self._implementation_attempt_count_in_tx(issue["id"])
                    if dev_attempts < self.max_attempts:
                        upd = self.connection.execute(
                            """UPDATE issues SET status='retry-pending', title=?, issue_updated_at=?,
                               depends_on=?, conflict_groups=?, lease_started_at=NULL, lease_owner=NULL,
                               pid=NULL, summary=NULL, returncode=NULL, log_path=NULL
                               WHERE node_id=? AND status='failed'""",
                            (issue.get("title", ""), issue["updatedAt"], depends_json, conflict_groups_json,
                             issue["id"]),
                        )
                        if upd.rowcount > 0:
                            changed = True
                            self._event(issue["id"], "automatic_retry_queued", {
                                "attempts": int(existing["attempts"]),
                                "implementation_attempts": dev_attempts,
                                "max_attempts": self.max_attempts,
                            })
            self.connection.execute("COMMIT")
            return changed
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def _repository_graph(self, repository: str) -> tuple[dict[int, str], dict[int, list[int]]]:
        statuses: dict[int, str] = {}
        graph: dict[int, list[int]] = {}
        for row in self.connection.execute(
            "SELECT issue_number, status, depends_on FROM issues WHERE repository=?", (repository,)
        ).fetchall():
            number = int(row["issue_number"])
            statuses[number] = str(row["status"])
            graph[number] = normalize_depends_on(row["depends_on"])
        return statuses, graph

    def _resolve_external_dependencies(
        self, is_dependency_satisfied: Callable[[str, int], bool] | None
    ) -> dict[tuple[str, int], bool]:
        if is_dependency_satisfied is None:
            return {}
        candidates = self.connection.execute(
            "SELECT repository, depends_on FROM issues WHERE status IN ('queued', 'retry-pending')"
        ).fetchall()
        known = {
            (str(row["repository"]), int(row["issue_number"]))
            for row in self.connection.execute("SELECT repository, issue_number FROM issues").fetchall()
        }
        resolved: dict[tuple[str, int], bool] = {}
        for row in candidates:
            repo = str(row["repository"])
            for dep in normalize_depends_on(row["depends_on"]):
                key = (repo, dep)
                if key not in known and key not in resolved:
                    try:
                        resolved[key] = bool(is_dependency_satisfied(repo, dep))
                    except Exception:
                        resolved[key] = False
        return resolved

    def claim_many(
        self,
        limit: int,
        at: dt.datetime | None = None,
        is_dependency_satisfied: Callable[[str, int], bool] | None = None,
    ) -> list[dict[str, Any]]:
        current = at or now()
        external_satisfied = self._resolve_external_dependencies(is_dependency_satisfied)
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            for row in self.connection.execute(
                "SELECT * FROM issues WHERE status='claimed' ORDER BY created_at"
            ).fetchall():
                local_live = row["lease_owner"] == socket.gethostname() and pid_alive(int(row["pid"] or 0))
                lease_live = bool(row["lease_started_at"]) and (
                    current - parse_time(row["lease_started_at"])
                ).total_seconds() <= self.lease_seconds
                if local_live or lease_live:
                    continue
                self._finish_stale(row)
            active = int(self.connection.execute(
                "SELECT COUNT(*) FROM issues WHERE status IN ('claimed', 'running')"
            ).fetchone()[0])
            available = max(0, limit - active)
            if available <= 0 or self.batch_circuit_breaker() is not None:
                self.connection.execute("COMMIT")
                return []
            candidates = self.connection.execute(
                """SELECT * FROM issues WHERE status IN ('queued', 'retry-pending')
                   ORDER BY created_at, issue_number"""
            ).fetchall()
            if not candidates:
                self.connection.execute("COMMIT")
                return []
            repo_cache: dict[str, tuple[dict[int, str], dict[int, list[int]]]] = {}
            occupied_groups: set[tuple[str, str]] = set()
            for active_row in self.connection.execute(
                """SELECT repository, conflict_groups FROM issues
                   WHERE status IN ('claimed', 'running', 'ready-for-review', 'publish-pending', 'pr-open')"""
            ).fetchall():
                active_repo = str(active_row["repository"])
                for group in normalize_conflict_groups(active_row["conflict_groups"]):
                    occupied_groups.add((active_repo, group))
            chosen: list[sqlite3.Row] = []
            for row in candidates:
                if len(chosen) >= available:
                    break
                repo = str(row["repository"])
                deps = normalize_depends_on(row["depends_on"])
                if deps:
                    if repo not in repo_cache:
                        repo_cache[repo] = self._repository_graph(repo)
                    statuses, graph = repo_cache[repo]
                    cycle = find_dependency_cycle(int(row["issue_number"]), graph)
                    if cycle is not None:
                        chain = " -> ".join(f"#{num}" for num in cycle)
                        summary = f"dependency cycle detected: {chain}"
                        self.connection.execute(
                            "UPDATE issues SET status='blocked', summary=? WHERE node_id=?",
                            (summary, row["node_id"]),
                        )
                        self._event(row["node_id"], "dependency_cycle", {"cycle": cycle})
                        continue
                    unmet = []
                    for dep in deps:
                        if dep in statuses:
                            if statuses[dep] not in RESOLVED_DEPENDENCY_STATES:
                                unmet.append(dep)
                        elif not external_satisfied.get((repo, dep), False):
                            unmet.append(dep)
                    if unmet:
                        continue
                groups = normalize_conflict_groups(row["conflict_groups"])
                if groups and any((repo, group) in occupied_groups for group in groups):
                    continue
                chosen.append(row)
                for group in groups:
                    occupied_groups.add((repo, group))
            if not chosen:
                self.connection.execute("COMMIT")
                return []
            claimed: list[dict[str, Any]] = []
            for row in chosen:
                attempt = int(self.connection.execute(
                    "SELECT COALESCE(MAX(attempt_number), 0) + 1 FROM attempts WHERE node_id=?",
                    (row["node_id"],),
                ).fetchone()[0])
                started, owner = iso(current), socket.gethostname()
                self.connection.execute(
                    """UPDATE issues SET status='claimed', attempts=?, lease_started_at=?, lease_owner=?,
                       pid=NULL, summary=NULL, returncode=NULL, log_path=NULL WHERE node_id=?""",
                    (attempt, started, owner, row["node_id"]),
                )
                self.connection.execute(
                    "INSERT INTO attempts(node_id, attempt_number, status, lease_started_at, lease_owner, last_heartbeat) "
                    "VALUES (?, ?, 'claimed', ?, ?, ?)", (row["node_id"], attempt, started, owner, started),
                )
                self._event(row["node_id"], "claimed", {"attempt": attempt})
                value = dict(row)
                value["depends_on"] = normalize_depends_on(row["depends_on"])
                value["conflict_groups"] = normalize_conflict_groups(row["conflict_groups"])
                value["attempt_number"] = attempt
                claimed.append(value)
            self.connection.execute("COMMIT")
            return claimed
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def claim_next(
        self,
        at: dt.datetime | None = None,
        is_dependency_satisfied: Callable[[str, int], bool] | None = None,
    ) -> dict[str, Any] | None:
        values = self.claim_many(1, at, is_dependency_satisfied=is_dependency_satisfied)
        return values[0] if values else None

    def _finish_stale(self, row: sqlite3.Row) -> None:
        summary = "worker lease expired; inspect the recorded attempt before retrying"
        self.connection.execute("UPDATE issues SET status='needs-human', summary=?, pid=NULL WHERE node_id=?",
                                (summary, row["node_id"]))
        self.connection.execute(
            "UPDATE attempts SET status='needs-human', summary=?, pid=NULL WHERE node_id=? AND attempt_number=?",
            (summary, row["node_id"], row["attempts"]),
        )
        self._event(row["node_id"], "stale_worker", {"attempt": row["attempts"]})

    def running(self, node_id: str, attempt: int, pid: int) -> None:
        self._update(node_id, attempt, "running", {"pid": pid}, "started")

    def assign_artifacts(self, node_id: str, attempt: int, run_id: str, worktree: Path, branch: str) -> None:
        self._update(node_id, attempt, "claimed", {
            "run_id": run_id, "worktree_path": str(worktree), "branch": branch,
        }, "artifacts_assigned")

    def assign_orca(self, node_id: str, attempt: int, **fields: Any) -> None:
        required = ("orca_task_id", "orca_dispatch_id", "orca_worktree_id", "worktree_path")
        if any(not isinstance(fields.get(name), str) or not fields[name] for name in required):
            raise OrcaIdentityError("Orca dispatch evidence is incomplete")
        worktree = Path(fields["worktree_path"])
        if not (worktree.is_absolute() or PurePosixPath(fields["worktree_path"]).is_absolute()):
            raise OrcaIdentityError("Orca worktree path must be absolute")
        fields.setdefault("last_heartbeat", iso())
        self._update(node_id, attempt, "running", fields, "orca_dispatched", validate_orca=True)

    def heartbeat(
        self,
        node_id: str,
        attempt: int,
        at: dt.datetime | None = None,
        output_digest: str | None = None,
    ) -> None:
        timestamp = iso(at)
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if output_digest is None:
                cursor = self.connection.execute(
                    "UPDATE attempts SET last_heartbeat=? WHERE node_id=? AND attempt_number=? AND status='running'",
                    (timestamp, node_id, attempt),
                )
            else:
                cursor = self.connection.execute(
                    "UPDATE attempts SET last_heartbeat=?, output_digest=? "
                    "WHERE node_id=? AND attempt_number=? AND status='running'",
                    (timestamp, output_digest, node_id, attempt),
                )
            if cursor.rowcount:
                self._event(node_id, "heartbeat", {"attempt": attempt, "at": timestamp})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def ensure_orca_identity_available(self, node_id: str, attempt: int, name: str, value: str) -> None:
        if name not in {"orca_task_id", "orca_dispatch_id", "orca_worktree_id", "worktree_path"}:
            raise WatcherError("unsupported Orca identity field")
        if not isinstance(value, str) or not value:
            raise OrcaIdentityError(f"Orca {name} is missing")
        if name == "worktree_path" and not (Path(value).is_absolute() or PurePosixPath(value).is_absolute()):
            raise OrcaIdentityError("Orca worktree path must be absolute")
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self._ensure_orca_identity_available(node_id, attempt, name, value)
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def active_attempts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute(
            """SELECT attempts.*, issues.repository, issues.issue_number, issues.url, issues.title
               FROM attempts JOIN issues USING(node_id)
               WHERE attempts.status='running' ORDER BY issues.created_at, issues.issue_number"""
        )]

    def open_pr_attempts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute(
            """SELECT attempts.*, issues.repository, issues.issue_number, issues.url, issues.title
               FROM attempts JOIN issues USING(node_id)
               WHERE attempts.status='pr-open' ORDER BY issues.created_at, issues.issue_number"""
        )]

    def pending_publication_attempts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute(
            """SELECT attempts.*, issues.repository, issues.issue_number, issues.url, issues.title
               FROM attempts JOIN issues USING(node_id)
               WHERE attempts.status='publish-pending' ORDER BY issues.created_at, issues.issue_number"""
        )]

    def historical_attempts(self, node_id: str, *, before_attempt: int | None = None) -> list[dict[str, Any]]:
        if before_attempt is None:
            rows = self.connection.execute(
                "SELECT * FROM attempts WHERE node_id=? ORDER BY attempt_number", (node_id,)
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM attempts WHERE node_id=? AND attempt_number < ? ORDER BY attempt_number",
                (node_id, before_attempt),
            ).fetchall()
        return [dict(row) for row in rows]

    def unclaim_transient(self, node_id: str, attempt: int, reason: str) -> None:
        """Roll back an unstarted claim after a transient network error without burning an attempt."""
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                "DELETE FROM attempts WHERE node_id=? AND attempt_number=? AND status='claimed'",
                (node_id, attempt),
            )
            prev_attempts = max(0, attempt - 1)
            restored_status = "queued" if prev_attempts == 0 else "retry-pending"
            self.connection.execute(
                """UPDATE issues SET status=?, attempts=?, lease_started_at=NULL, lease_owner=NULL,
                   pid=NULL, summary=? WHERE node_id=?""",
                (restored_status, prev_attempts, f"transient preflight deferred: {reason[:200]}", node_id),
            )
            self._event(node_id, "transient_claim_rolled_back", {"attempt": attempt, "reason": reason[:200]})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def previous_attempt_context(self, node_id: str, attempt: int) -> dict[str, Any] | None:
        if attempt <= 1:
            return None
        row = self.connection.execute(
            "SELECT attempt_number, status, summary, failure_patch_path FROM attempts WHERE node_id=? AND attempt_number=?",
            (node_id, attempt - 1),
        ).fetchone()
        if row is None or row["status"] not in {"failed", "rejected", "needs-human"}:
            return None
        return {
            "attempt_number": int(row["attempt_number"]),
            "status": str(row["status"]),
            "summary": str(row["summary"] or "").strip(),
            "failure_patch_path": row["failure_patch_path"],
        }

    def has_active_conflict_resolution(
        self,
        repository: str,
        *,
        exclude_node_id: str | None = None,
    ) -> bool:
        rows = self.connection.execute(
            """SELECT node_id, attempts, status FROM issues
               WHERE repository=? AND status IN ('retry-pending', 'claimed', 'running')""",
            (repository,),
        ).fetchall()
        for row in rows:
            nid = str(row["node_id"])
            if exclude_node_id and nid == exclude_node_id:
                continue
            att = int(row["attempts"])
            next_attempt = att + 1 if row["status"] == "retry-pending" else att
            if self.conflict_context_for_attempt(nid, next_attempt) is not None:
                return True
        return False

    def ci_rerun_count(self, node_id: str, head_sha: str) -> int:
        rows = self.connection.execute(
            "SELECT detail FROM events WHERE node_id=? AND kind='ci_auto_rerun'",
            (node_id,),
        ).fetchall()
        count = 0
        for row in rows:
            try:
                detail = json.loads(row["detail"])
            except json.JSONDecodeError:
                continue
            if isinstance(detail, dict) and (not head_sha or detail.get("head_sha") == head_sha):
                count += 1
        return count

    def record_ci_rerun(
        self,
        node_id: str,
        head_sha: str,
        run_ids: list[str] | None = None,
        *,
        at: dt.datetime | None = None,
    ) -> int:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                "INSERT INTO events(node_id, at, kind, detail) VALUES (?, ?, 'ci_auto_rerun', ?)",
                (
                    node_id,
                    iso(at),
                    json.dumps({"head_sha": head_sha, "run_ids": list(run_ids or [])}, ensure_ascii=False, sort_keys=True),
                ),
            )
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
        return self.ci_rerun_count(node_id, head_sha)

    def pr_last_updated_at(self, node_id: str, attempt: int) -> dt.datetime | None:
        rows = self.connection.execute(
            """SELECT at, kind, detail FROM events
               WHERE node_id=? AND kind IN ('finished', 'pr_conflict_auto_merged', 'ci_auto_rerun')
               ORDER BY id DESC""",
            (node_id,),
        ).fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"])
            except json.JSONDecodeError:
                detail = {}
            if row["kind"] == "finished":
                if detail.get("attempt") == attempt and detail.get("status") == "pr-open":
                    return parse_time(str(row["at"]))
            else:
                return parse_time(str(row["at"]))
        return None

    def has_pending_or_active_work(self) -> bool:
        count = int(self.connection.execute(
            """SELECT COUNT(*) FROM issues
               WHERE status IN ('queued', 'retry-pending', 'claimed', 'running', 'publish-pending', 'pr-open')"""
        ).fetchone()[0])
        if count > 0:
            return True
        return any(
            state.get("status") == "resolving"
            for state in self.all_branch_sync_states().values()
        )

    def extend_active_timers(self, delta_seconds: float) -> int:
        """Shift active worker lease/heartbeat timestamps forward after a host system sleep gap."""
        if delta_seconds <= 0:
            return 0
        delta = dt.timedelta(seconds=int(delta_seconds))
        adjusted = 0
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            for row in self.connection.execute(
                "SELECT node_id, lease_started_at FROM issues WHERE status IN ('claimed', 'running')"
            ).fetchall():
                if row["lease_started_at"]:
                    shifted = iso(parse_time(str(row["lease_started_at"])) + delta)
                    self.connection.execute(
                        "UPDATE issues SET lease_started_at=? WHERE node_id=?",
                        (shifted, row["node_id"]),
                    )
            for row in self.connection.execute(
                "SELECT node_id, attempt_number, lease_started_at, last_heartbeat FROM attempts WHERE status IN ('claimed', 'running')"
            ).fetchall():
                new_lease = (
                    iso(parse_time(str(row["lease_started_at"])) + delta)
                    if row["lease_started_at"] else None
                )
                new_hb = (
                    iso(parse_time(str(row["last_heartbeat"])) + delta)
                    if row["last_heartbeat"] else None
                )
                self.connection.execute(
                    "UPDATE attempts SET lease_started_at=COALESCE(?, lease_started_at), last_heartbeat=COALESCE(?, last_heartbeat) "
                    "WHERE node_id=? AND attempt_number=?",
                    (new_lease, new_hb, row["node_id"], row["attempt_number"]),
                )
                adjusted += 1
            for repo_name, state in self.all_branch_sync_states().items():
                if state.get("status") != "resolving":
                    continue
                updated = dict(state)
                for field in ("started_at", "last_heartbeat"):
                    if isinstance(updated.get(field), str) and updated[field]:
                        try:
                            updated[field] = iso(parse_time(updated[field]) + delta)
                        except WatcherError:
                            pass
                self.set_branch_sync_state(repo_name, updated)
                adjusted += 1
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
        return adjusted

    def conflict_resolution_count(self, node_id: str) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM events WHERE node_id=? AND kind='pr_conflict_requeued'",
            (node_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def conflict_context_for_attempt(self, node_id: str, attempt: int) -> dict[str, Any] | None:
        if attempt <= 1:
            return None
        rows = self.connection.execute(
            "SELECT detail FROM events WHERE node_id=? AND kind='pr_conflict_requeued' ORDER BY id DESC",
            (node_id,),
        ).fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"])
            except json.JSONDecodeError:
                continue
            if isinstance(detail, dict) and int(detail.get("attempt", -1)) == attempt - 1:
                return detail
        return None

    def requeue_pr_conflict(
        self,
        node_id: str,
        attempt: int,
        pr_number: int | None,
        pr_url: str,
        head_branch: str,
        base_branch: str,
        head_sha: str,
        summary: str,
        round_number: int,
    ) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            cursor = self.connection.execute(
                "UPDATE attempts SET status='rejected', pid=NULL, summary=? WHERE node_id=? AND attempt_number=?",
                (summary, node_id, attempt),
            )
            if not cursor.rowcount:
                raise WatcherError("attempt not found")
            self.connection.execute(
                """UPDATE issues SET status='retry-pending', lease_started_at=NULL, lease_owner=NULL,
                   pid=NULL, summary=?, returncode=NULL, log_path=NULL WHERE node_id=?""",
                (summary, node_id),
            )
            self._event(node_id, "pr_conflict_requeued", {
                "attempt": attempt,
                "pr_number": pr_number,
                "pr_url": pr_url,
                "head_branch": head_branch,
                "base_branch": base_branch,
                "head_sha": head_sha,
                "round": round_number,
            })
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def finish(self, node_id: str, attempt: int, status: str,
               validate_orca: bool = False, **fields: Any) -> None:
        if status == "succeeded":
            status = "ready-for-review"
        if status not in STOPPED_STATES:
            raise WatcherError(f"invalid result status: {status}")
        fields["pid"] = None
        self._update(node_id, attempt, status, fields, "finished", validate_orca=validate_orca)

    def _update(self, node_id: str, attempt: int, status: str, fields: dict[str, Any], kind: str,
                validate_orca: bool = False) -> None:
        allowed = {"pid", "run_id", "worktree_path", "branch", "base_sha", "head_sha",
                   "summary", "returncode", "log_path", "agent_id", "orca_task_id",
                   "orca_dispatch_id", "orca_worktree_id", "last_heartbeat",
                   "output_digest", "failure_patch_path", "pr_number", "pr_url", "merged_at"}
        if any(key not in allowed for key in fields):
            raise WatcherError("unsupported attempt field")
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if validate_orca:
                for name in ("orca_task_id", "orca_dispatch_id", "orca_worktree_id", "worktree_path"):
                    if name in fields:
                        self._ensure_orca_identity_available(node_id, attempt, name, fields[name])
            assignments = ["status=?", *[f"{key}=?" for key in fields]]
            cursor = self.connection.execute(
                f"UPDATE attempts SET {', '.join(assignments)} WHERE node_id=? AND attempt_number=?",
                [status, *fields.values(), node_id, attempt],
            )
            if not cursor.rowcount:
                raise WatcherError("attempt not found")
            issue_fields = {key: value for key, value in fields.items()
                            if key in {"pid", "summary", "returncode", "log_path"}}
            issue_assignments = ["status=?", *[f"{key}=?" for key in issue_fields]]
            self.connection.execute(
                f"UPDATE issues SET {', '.join(issue_assignments)} WHERE node_id=?",
                [status, *issue_fields.values(), node_id],
            )
            self._event(node_id, kind, {"attempt": attempt, "status": status})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def _ensure_orca_identity_available(self, node_id: str, attempt: int,
                                        name: str, value: str) -> None:
        current = self.connection.execute(
            f"SELECT {name} FROM attempts WHERE node_id=? AND attempt_number=?",
            (node_id, attempt),
        ).fetchone()
        if current is None:
            raise WatcherError("attempt not found")
        recorded = current[name]
        normalized = str(Path(value).resolve()) if name == "worktree_path" else value
        if recorded is not None:
            recorded_normalized = (str(Path(recorded).resolve())
                                   if name == "worktree_path" else recorded)
            if recorded_normalized != normalized:
                raise OrcaIdentityError(f"Orca attempted to replace recorded {name}")
        candidates = self.connection.execute(
            f"""SELECT node_id, attempt_number, {name} FROM attempts
                WHERE {name} IS NOT NULL AND NOT (node_id=? AND attempt_number=?)""",
            (node_id, attempt),
        ).fetchall()
        conflict = next((row for row in candidates if (
            str(Path(row[name]).resolve()) if name == "worktree_path" else row[name]
        ) == normalized), None)
        if conflict:
            raise OrcaIdentityError(f"Orca reused recorded {name} from another Issue or attempt")

    def retry(self, url: str, repo: Path, discard: bool, orca_cli: str | None = None) -> int:
        issue = self.connection.execute("SELECT * FROM issues WHERE url=?", (url,)).fetchone()
        if issue is None:
            raise WatcherError(f"unknown Issue URL: {url}")
        if issue["status"] not in STOPPED_STATES:
            raise WatcherError("only a stopped Issue can be retried")
        row = self.connection.execute(
            "SELECT * FROM attempts WHERE node_id=? AND attempt_number=?", (issue["node_id"], issue["attempts"])
        ).fetchone()
        attempt = dict(row) if row else {}
        if pid_alive(int(attempt.get("pid") or 0)):
            raise WatcherError("the recorded worker is still running")
        if attempt.get("orca_dispatch_id") and orca_cli:
            try:
                state = json_command([orca_cli, "orchestration", "worker-show", "--dispatch",
                                      attempt["orca_dispatch_id"], "--json"])
            except WatcherError:
                state = {}
            if state and worker_state(state) == "running":
                raise WatcherError("the recorded Orca worker is still running")
        if discard:
            cleanup_attempt(repo, attempt, force=True, orca_cli=orca_cli)
        for older in self.historical_attempts(issue["node_id"], before_attempt=int(issue["attempts"])):
            if older.get("worktree_path"):
                try:
                    cleanup_attempt(repo, older, force=True, orca_cli=orca_cli)
                except WatcherError:
                    pass
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if row:
                self.connection.execute(
                    "UPDATE attempts SET status='rejected', pid=NULL WHERE node_id=? AND attempt_number=?",
                    (issue["node_id"], issue["attempts"]),
                )
            self.connection.execute(
                """UPDATE issues SET status='retry-pending', lease_started_at=NULL, lease_owner=NULL,
                   pid=NULL, summary=NULL, returncode=NULL, log_path=NULL WHERE node_id=?""", (issue["node_id"],),
            )
            self._event(issue["node_id"], "retry_requested", {"discarded": discard})
            self.clear_batch_circuit_breaker()
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
        return int(issue["attempts"]) + 1

    def discard(self, url: str, repo: Path, orca_cli: str | None = None) -> dict[str, Any]:
        issue = self.connection.execute("SELECT * FROM issues WHERE url=?", (url,)).fetchone()
        if issue is None:
            raise WatcherError(f"unknown Issue URL: {url}")
        if issue["status"] in RESOLVED_DEPENDENCY_STATES:
            raise WatcherError("an accepted or merged Issue cannot be discarded")
        row = self.connection.execute(
            "SELECT * FROM attempts WHERE node_id=? AND attempt_number=?",
            (issue["node_id"], issue["attempts"]),
        ).fetchone()
        if row is None:
            raise WatcherError("Issue has no recorded attempt to discard")
        attempt = dict(row)
        if pid_alive(int(attempt.get("pid") or 0)):
            raise WatcherError("the recorded worker is still running")
        dispatch_id = attempt.get("orca_dispatch_id")
        if dispatch_id and orca_cli:
            try:
                state = json_command([orca_cli, "orchestration", "worker-show", "--dispatch",
                                      dispatch_id, "--json"])
            except WatcherError:
                state = {}
            if state and worker_state(state) == "running":
                raise WatcherError("the recorded Orca worker is still running")
        cleanup_attempt(repo, attempt, force=True, orca_cli=orca_cli)
        for older in self.historical_attempts(issue["node_id"], before_attempt=int(issue["attempts"])):
            if older.get("worktree_path"):
                try:
                    cleanup_attempt(repo, older, force=True, orca_cli=orca_cli)
                except WatcherError:
                    pass
        summary = "explicitly discarded after confirming no live worker"
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                "UPDATE attempts SET status='discarded', pid=NULL, summary=? "
                "WHERE node_id=? AND attempt_number=?",
                (summary, issue["node_id"], issue["attempts"]),
            )
            self.connection.execute(
                "UPDATE issues SET status='discarded', pid=NULL, summary=? WHERE node_id=?",
                (summary, issue["node_id"]),
            )
            self._event(issue["node_id"], "discarded", {"attempt": issue["attempts"]})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
        return {"status": "discarded", "url": url,
                "attempt": int(issue["attempts"]), "summary": summary}

    def accept(self, url: str, repo: Path, target_branch: str, orca_cli: str | None = None) -> dict[str, str]:
        issue = self.connection.execute("SELECT * FROM issues WHERE url=?", (url,)).fetchone()
        if issue is None or issue["status"] != "ready-for-review":
            raise WatcherError("Issue must be ready-for-review before acceptance")
        attempt = dict(self.connection.execute(
            "SELECT * FROM attempts WHERE node_id=? AND attempt_number=?", (issue["node_id"], issue["attempts"])
        ).fetchone())
        if git(repo, "branch", "--show-current") != target_branch:
            raise WatcherError(f"target branch {target_branch} is not checked out")
        if git(repo, "status", "--porcelain"):
            raise WatcherError("target worktree must be clean before merging")
        worktree_value = attempt.get("worktree_path")
        registered = (isinstance(worktree_value, str) and Path(worktree_value).is_absolute()
                      and Path(worktree_value).resolve() in worktree_paths(repo))
        if registered:
            validate_attempt(repo, attempt)
            result = command(["git", "-C", str(repo), "merge", "--no-ff", "--no-edit",
                              attempt["head_sha"]])
            if result.returncode:
                raise WatcherError(result.stderr.strip() or "local merge failed")
        else:
            validate_already_merged_attempt(repo, attempt, url)
        close_github_issue(url)
        self._update(issue["node_id"], issue["attempts"], "accepted",
                     {"summary": "merged locally and closed Issue"}, "accepted")
        response = {"status": "accepted", "target_branch": target_branch,
                    "head": git(repo, "rev-parse", "HEAD"), "issue": "closed"}
        try:
            cleanup_attempt(repo, attempt, force=False, orca_cli=orca_cli)
        except WatcherError as exc:
            response["cleanup_warning"] = str(exc)
        return response

    def prune(
        self,
        repo: Path,
        older_than_hours: float = 24.0,
        dry_run: bool = False,
        orca_cli: str | None = None,
        at: dt.datetime | None = None,
    ) -> dict[str, Any]:
        if older_than_hours < 0:
            raise WatcherError("older_than_hours must be non-negative")
        current = at or now()
        cutoff_seconds = older_than_hours * 3600.0
        rows = self.connection.execute(
            """SELECT attempts.*, issues.issue_number, issues.status AS issue_status,
                      issues.attempts AS latest_attempt, issues.url
               FROM attempts JOIN issues USING(node_id)
               WHERE attempts.status IN ('failed', 'discarded', 'rejected')
                 AND attempts.worktree_path IS NOT NULL
               ORDER BY issues.issue_number, attempts.attempt_number"""
        ).fetchall()
        candidates: list[dict[str, Any]] = []
        pruned: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for row in rows:
            attempt = dict(row)
            if (attempt["attempt_number"] == attempt["latest_attempt"]
                    and attempt["issue_status"] in PROTECTED_ISSUE_STATES):
                continue
            worktree_path = Path(attempt["worktree_path"])
            branch = attempt.get("branch")
            branch_exists = bool(branch) and command(
                ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
            ).returncode == 0
            if not worktree_path.exists() and not branch_exists:
                continue
            ref_time = attempt.get("last_heartbeat") or attempt.get("lease_started_at")
            if not ref_time:
                continue
            age_seconds = (current - parse_time(ref_time)).total_seconds()
            if age_seconds < cutoff_seconds:
                continue
            if pid_alive(int(attempt.get("pid") or 0)):
                skipped.append({"url": attempt["url"], "attempt": attempt["attempt_number"],
                                "reason": "local worker PID is still running"})
                continue
            dispatch_id = attempt.get("orca_dispatch_id")
            if dispatch_id and orca_cli:
                try:
                    state = json_command([orca_cli, "orchestration", "worker-show", "--dispatch",
                                          dispatch_id, "--json"])
                except WatcherError:
                    state = {}
                if state and worker_state(state) == "running":
                    skipped.append({"url": attempt["url"], "attempt": attempt["attempt_number"],
                                    "reason": "Orca worker is still running"})
                    continue
            entry = {
                "url": attempt["url"],
                "issue_number": attempt["issue_number"],
                "attempt": attempt["attempt_number"],
                "status": attempt["status"],
                "worktree_path": attempt["worktree_path"],
                "branch": branch,
                "age_hours": round(age_seconds / 3600.0, 2),
                "failure_patch_path": attempt.get("failure_patch_path"),
            }
            candidates.append(entry)
            if dry_run:
                continue
            patch_path = attempt.get("failure_patch_path")
            if not patch_path and worktree_path.is_dir():
                patch_path = export_failure_patch(repo, self.path, attempt)
                if patch_path:
                    entry["failure_patch_path"] = patch_path
                    self.connection.execute("BEGIN IMMEDIATE")
                    try:
                        self.connection.execute(
                            "UPDATE attempts SET failure_patch_path=? WHERE node_id=? AND attempt_number=?",
                            (patch_path, attempt["node_id"], attempt["attempt_number"]),
                        )
                        self.connection.execute("COMMIT")
                    except Exception:
                        self.connection.execute("ROLLBACK")
                        raise
            try:
                cleanup_attempt(repo, attempt, force=True, orca_cli=orca_cli)
            except WatcherError as exc:
                skipped.append({"url": attempt["url"], "attempt": attempt["attempt_number"],
                                "reason": str(exc)})
                continue
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self._event(attempt["node_id"], "pruned", {
                    "attempt": attempt["attempt_number"],
                    "worktree_path": attempt["worktree_path"],
                    "failure_patch_path": patch_path,
                })
                self.connection.execute("COMMIT")
            except Exception:
                self.connection.execute("ROLLBACK")
                raise
            pruned.append(entry)
        return {
            "status": "dry-run" if dry_run else "pruned",
            "older_than_hours": older_than_hours,
            "candidates": candidates,
            "pruned": pruned,
            "skipped": skipped,
        }

    def snapshot(self) -> dict[str, Any]:
        issues = [dict(row) for row in self.connection.execute(
            "SELECT * FROM issues ORDER BY created_at, issue_number"
        )]
        repo_statuses: dict[str, dict[int, str]] = {}
        active_group_holders: dict[tuple[str, str], list[int]] = {}
        for issue in issues:
            repo = str(issue["repository"])
            num = int(issue["issue_number"])
            status = str(issue["status"])
            repo_statuses.setdefault(repo, {})[num] = status
            if status in CONFLICT_GROUP_ACTIVE_STATES:
                for group in normalize_conflict_groups(issue.get("conflict_groups")):
                    active_group_holders.setdefault((repo, group), []).append(num)
        status_counts: dict[str, int] = {}
        waiting_on_dependencies = 0
        waiting_on_conflict_groups = 0
        for issue in issues:
            repo = str(issue["repository"])
            num = int(issue["issue_number"])
            deps = normalize_depends_on(issue.get("depends_on"))
            groups = normalize_conflict_groups(issue.get("conflict_groups"))
            issue["depends_on"] = deps
            issue["conflict_groups"] = groups
            waiting = [
                dep for dep in deps
                if repo_statuses.get(repo, {}).get(dep) not in RESOLVED_DEPENDENCY_STATES
            ] if issue["status"] in {"queued", "retry-pending"} and deps else []
            issue["waiting_on"] = waiting
            if waiting:
                waiting_on_dependencies += 1
            waiting_groups: dict[str, list[int]] = {}
            if issue["status"] in {"queued", "retry-pending"} and groups:
                for group in groups:
                    holders = sorted({
                        holder for holder in active_group_holders.get((repo, group), [])
                        if holder != num
                    })
                    if holders:
                        waiting_groups[group] = holders
            issue["waiting_on_groups"] = waiting_groups
            if waiting_groups:
                waiting_on_conflict_groups += 1
            status_counts[issue["status"]] = status_counts.get(issue["status"], 0) + 1
            issue["attempt_history"] = [dict(row) for row in self.connection.execute(
                "SELECT * FROM attempts WHERE node_id=? ORDER BY attempt_number", (issue["node_id"],)
            )]
        return {
            "schema_version": LEDGER_VERSION,
            "summary": {
                "total": len(issues),
                "by_status": status_counts,
                "waiting_on_dependencies": waiting_on_dependencies,
                "waiting_on_conflict_groups": waiting_on_conflict_groups,
            },
            "branch_sync": self.all_branch_sync_states(),
            "auto_stashes": self.all_auto_stash_states(),
            "batch_circuit_breaker": self.batch_circuit_breaker(),
            "issues": issues,
        }

    def _event(self, node_id: str, kind: str, detail: dict[str, Any]) -> None:
        self.connection.execute("INSERT INTO events(node_id, at, kind, detail) VALUES (?, ?, ?, ?)",
                                (node_id, iso(), kind, json.dumps(detail, ensure_ascii=False, sort_keys=True)))


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def command(
    argv: list[str],
    cwd: Path | None = None,
    *,
    timeout: float | None = DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.setdefault("GIT_TERMINAL_PROMPT", "0")
    environment.setdefault("GH_PROMPT_DISABLED", "1")
    environment.setdefault("GCM_INTERACTIVE", "never")
    is_github = Path(argv[0]).name == "gh"
    if is_github:
        environment.setdefault("GODEBUG", "http2client=0")
    attempts = 3 if is_github else 1
    result: subprocess.CompletedProcess[str] | None = None
    for attempt in range(attempts):
        try:
            result = subprocess.run(
                argv,
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else ""
            err = exc.stderr if isinstance(exc.stderr, str) else ""
            msg = f"{err.strip()} (command timed out after {timeout}s)".strip()
            result = subprocess.CompletedProcess(argv, 124, out, msg)
        if (
            result.returncode == 0
            or attempt == attempts - 1
            or ("EOF" not in result.stderr and not is_transient_network_error(result.stderr))
        ):
            return result
    assert result is not None
    return result


def github_issue_state(url: str) -> str:
    result = command(["gh", "issue", "view", url, "--json", "state,url"])
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "could not read GitHub Issue state")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise WatcherError("gh issue view returned invalid JSON") from exc
    if not isinstance(value, dict) or value.get("url") != url or value.get("state") not in {"OPEN", "CLOSED"}:
        raise WatcherError("gh issue view returned an unexpected Issue")
    return str(value["state"])


def close_github_issue(url: str) -> None:
    if github_issue_state(url) == "CLOSED":
        return
    result = command(["gh", "issue", "close", url, "--reason", "completed"])
    if result.returncode and github_issue_state(url) != "CLOSED":
        raise WatcherError(result.stderr.strip() or "GitHub Issue close failed")
    if github_issue_state(url) != "CLOSED":
        raise WatcherError("GitHub Issue remained open after close")


def json_command(argv: list[str], cwd: Path | None = None) -> dict[str, Any]:
    result = command(argv, cwd)
    try:
        value = json.loads(result.stdout or result.stderr)
    except json.JSONDecodeError as exc:
        raise WatcherError(result.stderr.strip() or result.stdout.strip() or f"{argv[0]} returned invalid JSON") from exc
    if result.returncode or value.get("ok") is False:
        error = value.get("error") or {}
        raise WatcherError(error.get("message") or result.stderr.strip() or f"{argv[0]} command failed")
    return value


def nested_value(value: Any, *paths: tuple[str, ...]) -> Any:
    for path in paths:
        current = value
        for key in path:
            if not isinstance(current, dict) or key not in current:
                break
            current = current[key]
        else:
            if current is not None:
                return current
    return None


def string_content(value: Any) -> str:
    values: list[str] = []
    if isinstance(value, str):
        values.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            values.append(string_content(item))
    elif isinstance(value, list):
        for item in value:
            values.append(string_content(item))
    return "\n".join(item for item in values if item)


def named_values(value: Any, names: set[str]) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in names and isinstance(item, str):
                found.append(item.lower())
            found.extend(named_values(item, names))
    elif isinstance(value, list):
        for item in value:
            found.extend(named_values(item, names))
    return found


def find_worktree(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        identity = value.get("id") or value.get("worktreeId")
        path = value.get("path") or value.get("worktreePath")
        if isinstance(identity, str) and isinstance(path, str) and "::" in identity:
            return value
        for item in value.values():
            found = find_worktree(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_worktree(item)
            if found:
                return found
    return {}


def find_worktree_id(value: Any) -> str | None:
    if isinstance(value, dict):
        for key in ("worktreeId", "worktree_id", "workspace"):
            identity = value.get(key)
            if isinstance(identity, str) and "::" in identity:
                return identity
            if isinstance(identity, dict):
                nested_id = identity.get("id") or identity.get("worktreeId")
                if isinstance(nested_id, str) and "::" in nested_id:
                    return nested_id
        if value.get("kind") == "worktree":
            identity = value.get("id")
            if isinstance(identity, str) and "::" in identity:
                return identity
        for item in value.values():
            found = find_worktree_id(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_worktree_id(item)
            if found:
                return found
    return None


def find_named_string(value: Any, names: set[str]) -> str | None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in names and isinstance(item, str) and item:
                return item
            found = find_named_string(item, names)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_named_string(item, names)
            if found:
                return found
    return None


def orca_call(config: dict[str, Any], *args: str) -> dict[str, Any]:
    argv = [config["orca"]["cli"], *args, "--json"]
    result = command(argv)
    try:
        value = json.loads(result.stdout or result.stderr)
    except json.JSONDecodeError as exc:
        raise OrcaCommandError(result.stderr.strip() or "Orca returned invalid JSON", {}) from exc
    if result.returncode or value.get("ok") is False:
        error = value.get("error") or {}
        raise OrcaCommandError(error.get("message") or result.stderr.strip() or "Orca command failed", value)
    return value


def git(repo: Path, *args: str) -> str:
    result = command(["git", "-C", str(repo), *args])
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "Git command failed")
    return result.stdout.strip()


def worktree_paths(repo: Path) -> set[Path]:
    return {Path(line.removeprefix("worktree ")).resolve()
            for line in git(repo, "worktree", "list", "--porcelain").splitlines()
            if line.startswith("worktree ")}


def validate_attempt(
    repo: Path,
    attempt: dict[str, Any],
    *,
    require_repair_ledger: bool = True,
) -> None:
    required = ("run_id", "worktree_path", "branch", "base_sha", "head_sha")
    if any(not isinstance(attempt.get(key), str) or not attempt[key] for key in required):
        raise WatcherError("successful receipt is missing worktree evidence")
    worktree = Path(attempt["worktree_path"])
    if not worktree.is_absolute() or worktree.resolve() == repo.resolve() or worktree.resolve() not in worktree_paths(repo):
        raise WatcherError("receipt worktree is not a registered isolated worktree")
    if ((not attempt.get("orca_worktree_id") and not attempt["branch"].startswith("repair/"))
            or git(worktree, "branch", "--show-current") != attempt["branch"]):
        raise WatcherError("receipt branch does not match a repair worktree")
    if git(worktree, "rev-parse", "HEAD") != attempt["head_sha"]:
        raise WatcherError("receipt head SHA does not match the worktree")
    if git(worktree, "status", "--porcelain"):
        raise WatcherError("receipt worktree is not clean")
    if git(repo, "rev-parse", f"{attempt['base_sha']}^{{commit}}") != attempt["base_sha"]:
        raise WatcherError("receipt base SHA is invalid")
    if not require_repair_ledger:
        if attempt["head_sha"] == attempt["base_sha"]:
            raise WatcherError("lite receipt has no new commits beyond base SHA")
        return
    state = repair_run_state(repo, attempt["run_id"])
    if (state.get("base_sha") != attempt["base_sha"]
            or state.get("state") not in {"REVIEW", "AWAIT_PUBLICATION_APPROVAL"}):
        raise WatcherError("repair run ledger does not confirm a reviewed local result")


def validate_already_merged_attempt(repo: Path, attempt: dict[str, Any], url: str) -> None:
    required = ("run_id", "worktree_path", "branch", "base_sha", "head_sha")
    if any(not isinstance(attempt.get(key), str) or not attempt[key] for key in required):
        raise WatcherError("successful receipt is missing worktree evidence")
    for name in ("base_sha", "head_sha"):
        if git(repo, "rev-parse", f"{attempt[name]}^{{commit}}") != attempt[name]:
            raise WatcherError(f"receipt {name.removesuffix('_sha')} SHA is invalid")
    state = load_repair_run_state(repo, attempt["run_id"])
    commit_receipts = [receipt.get("value") for receipt in state.get("receipts", {}).values()
                       if isinstance(receipt, dict) and receipt.get("kind") == "commit"]
    if (state.get("base_sha") != attempt["base_sha"]
            or state.get("source_url") != url
            or attempt["head_sha"] not in commit_receipts
            or state.get("state") not in {"REVIEW", "AWAIT_PUBLICATION_APPROVAL"}):
        raise WatcherError("repair run ledger does not confirm a reviewed local result")
    merged = command(["git", "-C", str(repo), "merge-base", "--is-ancestor",
                      attempt["head_sha"], "HEAD"])
    if merged.returncode:
        raise WatcherError("recorded head is not merged into the target branch")


def repair_run_state(repo: Path, run_id: str) -> dict[str, Any]:
    state = load_repair_run_state(repo, run_id)
    common = git_common_dir(repo)
    recorded_repo = Path(state.get("repository", "")).resolve()
    try:
        same_git_repository = git_common_dir(recorded_repo) == common
    except (WatcherError, OSError):
        same_git_repository = False
    if recorded_repo != repo.resolve() and not same_git_repository:
        raise WatcherError("repair run ledger belongs to a different run or repository")
    return state


def load_repair_run_state(repo: Path, run_id: str) -> dict[str, Any]:
    try:
        uuid.UUID(run_id)
    except ValueError as exc:
        raise WatcherError("receipt run ID is not a UUID") from exc
    common = git_common_dir(repo)
    state_path = common / "issue-repair" / "runs" / run_id / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        raise WatcherError("repair run ledger is missing or invalid") from exc
    if state.get("run_id") != run_id:
        raise WatcherError("repair run ledger belongs to a different run")
    return state


def git_common_dir(repo: Path) -> Path:
    value = Path(git(repo, "rev-parse", "--git-common-dir"))
    return (value if value.is_absolute() else repo / value).resolve()


def export_failure_patch(repo: Path, state_db: Path, attempt: dict[str, Any]) -> str | None:
    worktree_value = attempt.get("worktree_path")
    if not isinstance(worktree_value, str) or not worktree_value:
        return None
    worktree = Path(worktree_value)
    if not worktree.is_dir():
        return None
    sections: list[str] = []
    try:
        base_sha = attempt.get("base_sha")
        if isinstance(base_sha, str) and base_sha:
            committed = command(["git", "-C", str(worktree), "diff", f"{base_sha}..HEAD"])
            if committed.returncode == 0 and committed.stdout.strip():
                sections.append(f"# Committed diff ({base_sha}..HEAD)\n{committed.stdout}")
        unstaged = command(["git", "-C", str(worktree), "diff", "HEAD"])
        if unstaged.returncode == 0 and unstaged.stdout.strip():
            sections.append(f"# Working tree diff (HEAD)\n{unstaged.stdout}")
        status = command(["git", "-C", str(worktree), "status", "--short"])
        if status.returncode == 0 and status.stdout.strip():
            sections.append(f"# Working tree status\n{status.stdout}")
    except OSError:
        return None
    if not sections:
        return None
    patch_dir = state_db.parent / "patches"
    patch_dir.mkdir(parents=True, exist_ok=True)
    issue_num = attempt.get("issue_number", "unknown")
    attempt_num = attempt.get("attempt_number", 0)
    patch_path = patch_dir / f"issue-{issue_num}-attempt-{attempt_num}.patch"
    patch_path.write_text("\n".join(sections).rstrip() + "\n", encoding="utf-8")
    return str(patch_path)


def cleanup_attempt(repo: Path, attempt: dict[str, Any], force: bool, orca_cli: str | None = None) -> None:
    worktree_value, branch = attempt.get("worktree_path"), attempt.get("branch")
    if not worktree_value and not branch:
        return
    if not worktree_value or not branch or not attempt.get("run_id"):
        raise WatcherError("recorded attempt lacks a complete cleanup identity")
    worktree = Path(worktree_value)
    branch_exists = command(
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
    ).returncode == 0
    orca_worktree_id = attempt.get("orca_worktree_id")
    if orca_worktree_id and orca_cli:
        if not worktree.exists() and not branch_exists:
            return
        result = json_command([orca_cli, "worktree", "rm", "--worktree", f"id:{orca_worktree_id}",
                               "--force", "--json"])
        if result.get("ok") is False:
            raise WatcherError("Orca refused to remove the recorded worktree")
        return
    if not branch.startswith("repair/"):
        raise WatcherError("refusing to delete a non-repair branch")
    if not worktree.is_absolute() or worktree.resolve() == repo.resolve():
        raise WatcherError("refusing to remove an unsafe worktree path")
    registered = worktree.resolve() in worktree_paths(repo)
    if not registered and not branch_exists:
        return
    if not registered:
        raise WatcherError("recorded worktree is no longer registered; inspect it manually")
    if git(worktree, "branch", "--show-current") != branch:
        raise WatcherError("recorded worktree and branch do not match")
    if worktree_value:
        argv = ["git", "-C", str(repo), "worktree", "remove"]
        if force:
            argv.append("--force")
        result = command([*argv, str(worktree)])
        if result.returncode:
            raise WatcherError(result.stderr.strip() or "failed to remove worktree")
    if branch:
        if branch_exists:
            result = command(["git", "-C", str(repo), "branch", "-D" if force else "-d", branch])
            if result.returncode:
                raise WatcherError(result.stderr.strip() or "failed to delete repair branch")


def github_login() -> str:
    result = command(["gh", "api", "user", "--jq", ".login"])
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "gh api user failed")
    return result.stdout.strip()


def repository_metadata(repository: dict[str, Any]) -> dict[str, Any]:
    result = command(["gh", "repo", "view", repository["repository"], "--json",
                      "id,nameWithOwner,isArchived,hasIssuesEnabled"])
    if result.returncode:
        raise WatcherError(result.stderr.strip() or f"failed to inspect {repository['repository']}")
    metadata = json.loads(result.stdout)
    if metadata.get("nameWithOwner", "").lower() != repository["repository"].lower():
        raise WatcherError(f"repository canonical name mismatch: {metadata.get('nameWithOwner')}")
    if metadata.get("isArchived") or not metadata.get("hasIssuesEnabled"):
        raise WatcherError(f"repository is archived or Issues are disabled: {repository['repository']}")
    if repository.get("repository_id") and repository["repository_id"] != metadata.get("id"):
        raise WatcherError(f"repository node ID mismatch: {repository['repository']}")
    return metadata


def list_issues(repository: dict[str, Any], login: str,
                created_through: dt.datetime | None = None) -> list[dict[str, Any]]:
    repository_metadata(repository)
    slug = repository["repository"]
    author = login if repository["author"] == "@me" else repository["author"]
    result = command(["gh", "issue", "list", "--repo", slug, "--state", "open", "--limit", "1000",
                      "--author", author, "--json", "id,number,url,title,body,author,labels,createdAt,updatedAt"])
    if result.returncode:
        raise WatcherError(result.stderr.strip() or f"failed to list Issues for {slug}")
    values = json.loads(result.stdout)
    labels = set(repository.get("labels", []))
    eligible = []
    for issue in values:
        created = parse_time(issue["createdAt"])
        actual_labels = {item.get("name") for item in issue.get("labels", [])}
        if ((issue.get("author") or {}).get("login", "").lower() == author.lower()
                and labels.issubset(actual_labels)
                and (created_through is None or created <= created_through)):
            issue["repository"] = slug
            issue["depends_on"] = parse_issue_dependencies(str(issue.get("body", "")), slug)
            explicit_groups = parse_issue_conflict_groups(
                str(issue.get("body", "")), labels=issue.get("labels")
            )
            if not explicit_groups:
                repo_path_val = repository.get("repo_path")
                repo_path_obj = Path(repo_path_val) if isinstance(repo_path_val, (str, Path)) else None
                explicit_groups = infer_repo_path_conflict_groups(
                    repo_path_obj,
                    str(issue.get("title", "")),
                    str(issue.get("body", "")),
                )
            issue["conflict_groups"] = explicit_groups
            eligible.append(issue)
    return eligible


def poll(config: dict[str, Any], ledger: Ledger) -> dict[str, Any]:
    login, observed, enqueued = github_login(), 0, 0
    for repository in config["repositories"]:
        boundary = now()
        for issue in list_issues(repository, login, created_through=boundary):
            observed += 1
            enqueued += int(ledger.enqueue(issue))
    return {"observed": observed, "enqueued": enqueued}


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def _valid_receipt_dict(payload: str) -> dict[str, Any] | None:
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if (isinstance(value, dict) and value.get("status") in CHILD_STATES
            and isinstance(value.get("summary"), str)):
        return value
    return None


def is_placeholder_receipt(receipt: dict[str, Any]) -> bool:
    return (
        receipt.get("run_id") == "<assigned run ID>"
        or receipt.get("worktree_path") == "<absolute worktree path>"
        or receipt.get("branch") == "<assigned branch>"
    )


def parse_receipt(output: str) -> dict[str, Any] | None:
    cleaned = strip_ansi(output)
    lines = cleaned.splitlines()
    parsed: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(lines):
        match = RECEIPT_START.match(raw_line)
        if not match:
            continue
        first_chunk = match.group(1).rstrip()
        direct = _valid_receipt_dict(first_chunk)
        if direct is not None:
            parsed.append(direct)
            continue
        # Terminal output (e.g. PTY fallback for antigravity/claude/codex) often
        # soft-wraps long JSON receipt lines across multiple indented rows.
        parts = [first_chunk]
        for cont in lines[idx + 1:idx + 31]:
            stripped = cont.strip()
            if not stripped or "AUTOPILOT_RESULT" in stripped:
                break
            parts.append(stripped)
            for joiner in ("", " "):
                candidate = _valid_receipt_dict(joiner.join(parts))
                if candidate is not None:
                    parsed.append(candidate)
                    break
            else:
                continue
            break
    if parsed:
        return parsed[-1]
    return None


def recover_receipt_from_repair_ledger(
    repository: dict[str, Any] | None,
    attempt: dict[str, Any],
) -> dict[str, Any] | None:
    """Recover a verified success receipt from the durable repair ledger when
    a completed worker's terminal output was unavailable, truncated, or raced
    against `worker_done`. The recovered receipt still passes `validate_attempt`.
    """
    if repository is None:
        return None
    run_id = attempt.get("run_id")
    worktree_path = attempt.get("worktree_path")
    branch = attempt.get("branch")
    if not all(isinstance(v, str) and v for v in (run_id, worktree_path, branch)):
        return None
    worktree = Path(str(worktree_path))
    if not worktree.is_dir():
        return None
    try:
        state = repair_run_state(repository["repo_path"], str(run_id))
    except WatcherError:
        return None
    if state.get("state") not in {"REVIEW", "AWAIT_PUBLICATION_APPROVAL"}:
        return None
    base_sha = state.get("base_sha")
    if not isinstance(base_sha, str) or not base_sha:
        return None
    try:
        head_sha = git(worktree, "rev-parse", "HEAD")
    except WatcherError:
        return None
    receipts = state.get("receipts") if isinstance(state.get("receipts"), dict) else {}
    commit_receipts = [
        item.get("value") for item in receipts.values()
        if isinstance(item, dict) and item.get("kind") == "commit" and isinstance(item.get("value"), str)
    ]
    if commit_receipts and head_sha not in commit_receipts:
        return None
    summary = ""
    verification = receipts.get("verification")
    if isinstance(verification, dict) and isinstance(verification.get("value"), str):
        summary = verification["value"].strip()
    if not summary:
        try:
            summary = git(worktree, "log", "-1", "--format=%s")
        except WatcherError:
            summary = "Verified repair ledger result ready for review"
    return {
        "status": "ready-for-review",
        "summary": summary or "Verified repair ledger result ready for review",
        "run_id": str(run_id),
        "worktree_path": str(worktree_path),
        "branch": str(branch),
        "base_sha": base_sha,
        "head_sha": head_sha,
    }


def invalid_receipt_summary(output: str) -> str:
    cleaned = strip_ansi(output)
    candidates = [
        line.strip() for line in cleaned.splitlines()
        if "AUTOPILOT_RESULT" in line and "<assigned run ID>" not in line
    ]
    if not candidates:
        return "Orca worker returned no valid AUTOPILOT_RESULT receipt"
    line = candidates[-1]
    if line.startswith("AUTOPILOT_RESULT "):
        return "invalid AUTOPILOT_RESULT receipt: missing required colon after the prefix"
    if line.startswith("AUTOPILOT_RESULT:"):
        if not line.startswith("AUTOPILOT_RESULT: "):
            return "invalid AUTOPILOT_RESULT receipt: expected the literal prefix `AUTOPILOT_RESULT: `"
        try:
            json.loads(line.removeprefix("AUTOPILOT_RESULT: "))
        except json.JSONDecodeError:
            return "invalid AUTOPILOT_RESULT receipt: payload is invalid JSON"
    return "invalid AUTOPILOT_RESULT receipt: expected one exact standalone receipt line"


def verified_receipt(
    receipt: dict[str, Any] | None,
    repository: dict[str, Any],
    run: dict[str, Any],
    output: str = "",
    *,
    worker_mode: str = "standard",
    require_repair_ledger: bool | None = None,
) -> tuple[str, str, dict[str, Any]]:
    if receipt is None:
        return "failed", invalid_receipt_summary(output), {}
    status = "ready-for-review" if receipt["status"] in {"succeeded", "ready-for-review"} else receipt["status"]
    identity = {key: receipt.get(key) for key in ("run_id", "worktree_path", "branch")}
    expected = {key: run.get(key) for key in identity}
    if identity != expected:
        return "needs-human", "receipt does not match the coordinator-assigned run, worktree, and branch", {}
    fields = {"base_sha": receipt.get("base_sha"), "head_sha": receipt.get("head_sha")}
    if status == "ready-for-review":
        is_conflict_round = isinstance(run.get("conflict_context"), dict) and bool(
            run["conflict_context"].get("pr_url")
        )
        effective_require_ledger = (
            (worker_mode != "lite") and (require_repair_ledger is not False) and (not is_conflict_round)
            if require_repair_ledger is None or worker_mode == "lite"
            else bool(require_repair_ledger)
        )
        try:
            validate_attempt(
                repository["repo_path"],
                {**expected, **fields, "orca_worktree_id": run.get("orca_worktree_id")},
                require_repair_ledger=effective_require_ledger,
            )
        except WatcherError as exc:
            return "needs-human", f"unverified success receipt: {exc}", fields
    return status, receipt["summary"], fields if status == "ready-for-review" else {}


def _prompt_unattended_and_retry_tail(run: dict[str, Any], policy: dict[str, Any]) -> str:
    extras: list[str] = []
    if policy.get("unattended_decisions"):
        extras.append(
            "Unattended autonomous mode: Do NOT pause in the terminal waiting for interactive human answers. "
            "For minor or low/medium-risk implementation details not explicitly specified in the Issue, "
            "make the most idiomatic conservative choice matching existing repository conventions, complete the work, "
            "and briefly note key assumptions in `summary`. Only emit `status: \"needs-human\"` immediately "
            "(without stalling) when blocked by high-risk operations, missing secrets, or fundamental ambiguity. "
        )
    prev = run.get("previous_attempt")
    if isinstance(prev, dict) and prev.get("summary"):
        patch_note = ""
        patch_file = prev.get("failure_patch_path")
        if isinstance(patch_file, str) and patch_file and Path(patch_file).is_file():
            patch_note = (
                f" A diff archive from that attempt is available at `{patch_file}` — inspect it to reuse "
                "valid progress or avoid repeating a dead-end approach."
            )
        extras.append(
            f"Previous attempt #{prev.get('attempt_number')} ended with `{prev.get('status')}`: "
            f"{str(prev['summary'])[:260]}.{patch_note} Do not repeat the same failure loop. "
        )
    receipt_file = run.get("receipt_file")
    if isinstance(receipt_file, str) and receipt_file:
        extras.append(
            f"Before emitting the terminal receipt, also write the exact receipt JSON object to `{receipt_file}` "
            "(creating parent directories if needed) so terminal scrollback truncation can never lose your result. "
        )
    return "".join(extras)


def prompt_for(run: dict[str, Any], config: dict[str, Any]) -> str:
    policy = config.get("policy", {})
    publication = policy.get("publication", "auto-merge")
    worker_mode = policy.get("worker_mode", "standard")
    conflict_ctx = run.get("conflict_context")
    tail_notes = _prompt_unattended_and_retry_tail(run, policy)
    if isinstance(conflict_ctx, dict) and conflict_ctx.get("pr_url"):
        pr_url = str(conflict_ctx["pr_url"])
        head_branch = str(conflict_ctx.get("head_branch") or "")
        base_branch = str(conflict_ctx.get("base_branch") or "main")
        round_num = int(conflict_ctx.get("round") or 1)
        if worker_mode == "lite":
            return (
                f"GitHub Issue Autopilot lite PR conflict-resolution mode for {run['url']} "
                f"(attempt {run['attempt_number']}, conflict resolution round {round_num}). "
                f"Use run ID {run['run_id']} and the current Orca-managed worktree and branch. "
                f"An existing PR ({pr_url}) on branch `{head_branch}` has merge conflicts with `{base_branch}`. "
                "Do not re-implement the Issue from scratch, do not spawn a separate reviewer subagent, "
                "and do not run repair-ledger ceremonies. Instead: "
                "1) run `git fetch origin`; "
                f"2) align your current isolated worktree branch with `origin/{head_branch}` "
                "(for example `git reset --hard origin/" + head_branch + "`) and record that commit SHA as `base_sha`; "
                f"3) merge `origin/{base_branch}` into your current branch (`git merge origin/{base_branch}`), "
                f"resolve all merge conflicts preserving both Issue #{run['issue_number']} and latest `{base_branch}` changes, "
                "and commit cleanly; "
                "4) run relevant tests to verify the resolved code. "
                f"The coordinator will push your verified commit to `{head_branch}` to update {pr_url} and auto-merge once checks pass. "
                f"Do not push, create a new PR, merge, close, comment, or relabel Issues yourself. {tail_notes}"
                "Finish with exactly one single-line receipt using the literal prefix `AUTOPILOT_RESULT: `. "
                "Example (replace the placeholders):\n"
                "AUTOPILOT_RESULT: "
                '{"status":"needs-human","summary":"explain why","run_id":"<assigned run ID>",'
                '"worktree_path":"<absolute worktree path>","branch":"<assigned branch>"}\n'
                "Then send the Orca worker_done required by the injected dispatch. Success uses ready-for-review and includes "
                "summary, run_id, absolute worktree_path, branch, base_sha, and head_sha. Other statuses are needs-human, "
                "blocked, or failed."
            )
        return (
            f"Use $github-issue-repair {run['url']} in GitHub Issue Autopilot PR conflict-resolution mode "
            f"(attempt {run['attempt_number']}, conflict resolution round {round_num}). "
            f"Use repair run ID {run['run_id']} and the current Orca-managed worktree and branch. "
            f"An existing PR ({pr_url}) on branch `{head_branch}` has merge conflicts with `{base_branch}`. "
            f"Do not re-implement the Issue from scratch. Instead: "
            f"1) run `git fetch origin`; "
            f"2) align your current isolated worktree branch with `origin/{head_branch}` (for example `git reset --hard origin/{head_branch}`) "
            f"and record that commit as your repair run `base_sha`; "
            f"3) merge `origin/{base_branch}` into your current branch (`git merge origin/{base_branch}`), "
            f"resolve all merge conflicts while preserving both the Issue #{run['issue_number']} changes and the latest `{base_branch}` changes, "
            f"and commit the conflict resolution cleanly; "
            f"4) run targeted and relevant broader tests to verify the resolved diff. "
            f"Update the active Orca worktree comment at conflict-resolution and test checkpoints. "
            f"The coordinator will push your verified commit to `{head_branch}` to update {pr_url} and auto-merge once checks pass. "
            f"Do not push, create a new PR, merge, close, comment, or relabel Issues yourself. {tail_notes}"
            "Finish with exactly one single-line receipt using the literal prefix `AUTOPILOT_RESULT: `. "
            "Example (replace the placeholders):\n"
            "AUTOPILOT_RESULT: "
            '{"status":"needs-human","summary":"explain why","run_id":"<assigned run ID>",'
            '"worktree_path":"<absolute worktree path>","branch":"<assigned branch>"}\n'
            "Then send the Orca worker_done required by the injected dispatch. Success uses ready-for-review and includes "
            "summary, run_id, absolute worktree_path, branch, base_sha, and head_sha. Other statuses are needs-human, "
            "blocked, or failed."
        )
    if publication == "auto-merge":
        handoff_note = (
            "The coordinator will push your verified commit, open a PR, verify PR checks, and auto-merge "
            "once checks pass. Do not push, create a PR, merge, close, comment, or relabel Issues yourself. "
        )
    elif publication == "pr-only":
        handoff_note = (
            "The coordinator will push your verified commit and open a PR for review. "
            "Do not push, create a PR, merge, close, comment, or relabel Issues yourself. "
        )
    else:
        handoff_note = (
            "Never push, create a PR, merge, close, comment, label, release, or deploy. "
        )
    if worker_mode == "lite":
        return (
            f"GitHub Issue Autopilot lite single-session mode for {run['url']} (attempt {run['attempt_number']}). "
            f"Use run ID {run['run_id']} and the current Orca-managed worktree and branch. "
            "The dispatcher verified this open Issue against its repository, current open state, author, and labels. "
            "Work directly in this single session: do not spawn an independent reviewer subagent and do not run "
            "repair-ledger ceremonies. Instead: "
            f"1) read the Issue with `gh issue view {run['url']}` and record the starting `git rev-parse HEAD` as `base_sha`; "
            f"2) implement one bounded local change at risk no greater than {policy.get('max_risk', 'medium')} in this isolated worktree; "
            "3) run relevant tests/checks and ensure the working tree is clean; "
            "4) commit only the isolated task changes cleanly and record the final `git rev-parse HEAD` as `head_sha`. "
            "Stop on ambiguity, unsafe work, dependency upgrades, migrations, security/auth/payment changes, "
            f"public API changes, destructive operations, or a broad diff. {handoff_note}{tail_notes}"
            "Finish with exactly one single-line receipt using the literal prefix `AUTOPILOT_RESULT: `. "
            "Example (replace the placeholders):\n"
            "AUTOPILOT_RESULT: "
            '{"status":"needs-human","summary":"explain why","run_id":"<assigned run ID>",'
            '"worktree_path":"<absolute worktree path>","branch":"<assigned branch>"}\n'
            "Then send the Orca worker_done required by the injected dispatch. Success uses ready-for-review and includes "
            "summary, run_id, absolute worktree_path, branch, base_sha, and head_sha. Other statuses are needs-human, "
            "blocked, or failed."
        )
    return (
        f"Use $github-issue-repair {run['url']} in GitHub Issue Autopilot mode for attempt "
        f"{run['attempt_number']}. Use repair run ID {run['run_id']} and the current Orca-managed worktree and branch. "
        "The dispatcher verified this open Issue against its repository, "
        "current open state, author, and labels. Implement one bounded local package at risk no greater than "
        f"{policy.get('max_risk', 'medium')} in the isolated Orca worktree and verify it independently. "
        "Update the active Orca worktree comment at investigation, implementation, and test checkpoints. "
        "Stop on ambiguity, unsafe work, expansion, dependency upgrades, migrations, security/auth/payment changes, "
        f"public API changes, destructive operations, or a broad diff. {handoff_note}{tail_notes}"
        "Commit only the isolated task changes. Finish with exactly one single-line receipt "
        "using the literal prefix `AUTOPILOT_RESULT: `. Example (replace the placeholders):\n"
        "AUTOPILOT_RESULT: "
        '{"status":"needs-human","summary":"explain why","run_id":"<assigned run ID>",'
        '"worktree_path":"<absolute worktree path>","branch":"<assigned branch>"}\n'
        "Then send the Orca worker_done required by the injected dispatch. Success uses ready-for-review and includes "
        "summary, run_id, absolute worktree_path, branch, base_sha, and head_sha. Other statuses are needs-human, "
        "blocked, or failed."
    )


def select_agent(issue: dict[str, Any], config: dict[str, Any]) -> str:
    labels = sorted({item.get("name", "") for item in issue.get("labels", [])
                     if isinstance(item, dict) and item.get("name", "").startswith("agent:")})
    if len(labels) > 1:
        raise WatcherError(f"multiple agent labels conflict: {', '.join(labels)}")
    agent = labels[0].split(":", 1)[1] if labels else config["orca"]["default_agent"]
    if not agent or agent not in config["orca"]["allowed_agents"]:
        raise WatcherError(f"agent is not allowed for this repository: {agent or '<empty>'}")
    return agent


def ensure_orca_run(config: dict[str, Any], ledger: Ledger) -> str:
    run_id = ledger.metadata("orca_run_id")
    if run_id:
        orca_call(config, "orchestration", "run-use", "--id", run_id)
        return run_id
    response = orca_call(config, "orchestration", "run-create", "--objective",
                         "Supervise eligible GitHub Issue Autopilot repair worktrees")
    run_id = nested_value(response, ("result", "run", "id"), ("result", "runId"), ("result", "id"))
    if not isinstance(run_id, str) or not run_id:
        raise WatcherError("Orca did not return an orchestration Run ID")
    ledger.set_metadata("orca_run_id", run_id)
    return run_id


def create_orca_task(config: dict[str, Any], run_id: str, run: dict[str, Any]) -> str:
    response = orca_call(
        config, "orchestration", "task-create", "--run", run_id,
        "--task-title", f"#{run['issue_number']} {run['title']}",
        "--display-name", f"#{run['issue_number']} {run['title']}",
        "--spec", prompt_for(run, config),
    )
    task_id = nested_value(response, ("result", "task", "id"), ("result", "taskId"), ("result", "id"))
    if not isinstance(task_id, str) or not task_id:
        raise WatcherError("Orca did not return a Task ID")
    return task_id


def preferred_worktree_base_branch(repo: Path) -> str | None:
    branch_result = command(["git", "-C", str(repo), "branch", "--show-current"])
    if branch_result.returncode != 0:
        return None
    branch = branch_result.stdout.strip()
    if not branch:
        return None
    upstream_result = command([
        "git", "-C", str(repo), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}",
    ])
    if upstream_result.returncode != 0:
        return branch
    upstream = upstream_result.stdout.strip()
    if not upstream:
        return branch
    counts = command([
        "git", "-C", str(repo), "rev-list", "--left-right", "--count", f"{upstream}...{branch}",
    ])
    if counts.returncode != 0:
        return None
    parts = counts.stdout.strip().split()
    if len(parts) != 2:
        return None
    try:
        behind = int(parts[0])
        ahead = int(parts[1])
    except ValueError:
        return None
    return branch if ahead > 0 and behind == 0 else None


def _read_origin_head_branch_from_disk(repo: Path) -> str | None:
    dot_git = repo / ".git"
    git_dir = dot_git if dot_git.is_dir() else None
    if git_dir is None:
        return None
    sym_head = git_dir / "refs" / "remotes" / "origin" / "HEAD"
    if sym_head.is_file():
        try:
            text = sym_head.read_text(encoding="utf-8").strip()
            if text.startswith("ref: refs/remotes/origin/"):
                return text.removeprefix("ref: refs/remotes/origin/").strip() or None
        except OSError:
            return None
    return None


def _pin_canonical_base_branch(
    repo: Path,
    preferred: str | None,
    configured_base: str | None = None,
) -> str | None:
    """Prevent child worktrees from accidentally branching off a user's temporary local branch
    or stale dirty local branch when `origin/HEAD` (e.g. `main`) is configured.
    """
    canonical = (configured_base or "").strip() or _read_origin_head_branch_from_disk(repo)
    if not canonical:
        return preferred
    current_res = command(["git", "-C", str(repo), "branch", "--show-current"])
    current = current_res.stdout.strip() if current_res.returncode == 0 else ""
    remote_ref = f"refs/remotes/origin/{canonical}"
    local_ref = f"refs/heads/{canonical}"
    has_remote = command(["git", "-C", str(repo), "rev-parse", "--verify", remote_ref]).returncode == 0
    has_local = command(["git", "-C", str(repo), "rev-parse", "--verify", local_ref]).returncode == 0
    if has_remote and has_local:
        counts = _rev_list_counts(repo, local_ref, remote_ref)
        if counts is not None:
            ahead, behind = counts
            if behind > 0 and ahead == 0:
                return f"origin/{canonical}"
            if ahead > 0 and behind == 0:
                return canonical
    if current != canonical:
        if has_local:
            return canonical
        if has_remote:
            return f"origin/{canonical}"
    return preferred


def create_blocked_worktree(config: dict[str, Any], repository: dict[str, Any], run: dict[str, Any],
                            summary: str) -> dict[str, Any]:
    base_branch = _pin_canonical_base_branch(
        repository["repo_path"],
        preferred_worktree_base_branch(repository["repo_path"]),
        repository.get("base_branch"),
    )
    extra = ("--base-branch", base_branch) if base_branch else ()
    response = orca_call(
        config, "worktree", "create", "--repo", f"path:{repository['repo_path']}",
        "--name", f"issue-{run['issue_number']}-attempt-{run['attempt_number']}",
        "--parent-worktree", f"path:{repository['repo_path']}", "--issue", str(run["issue_number"]),
        "--comment", f"Needs human: {summary}", "--setup", config["orca"]["setup"],
        *extra,
    )
    worktree = nested_value(response, ("result", "worktree"), ("result",))
    return worktree if isinstance(worktree, dict) else {}


def resolve_worker_worktree(config: dict[str, Any], response: dict[str, Any]) -> dict[str, Any] | None:
    worktree = nested_value(
        response,
        ("result", "worktree"),
        ("result", "worker", "worktree"),
        ("result", "placement", "worktree"),
    )
    if isinstance(worktree, dict):
        return worktree
    worktree_id = find_worktree_id(response)
    if not worktree_id:
        return None
    candidate_path = Path(worktree_id.split("::", 1)[1])
    if candidate_path.is_dir():
        try:
            branch = git(candidate_path, "branch", "--show-current")
        except WatcherError:
            branch = ""
        if branch:
            return {"id": worktree_id, "path": str(candidate_path), "branch": branch}
    try:
        shown = orca_call(config, "worktree", "show", "--worktree", f"id:{worktree_id}")
    except WatcherError:
        return None
    resolved = nested_value(shown, ("result", "worktree"), ("result",))
    return resolved if isinstance(resolved, dict) else None


def dispatch_one(config: dict[str, Any], ledger: Ledger, run_id: str, run: dict[str, Any]) -> dict[str, Any]:
    attempt = run["attempt_number"]
    repository = next((item for item in config["repositories"] if item["repository"] == run["repository"]), None)
    if repository is None:
        ledger.finish(run["node_id"], attempt, "blocked", summary="repository removed from policy")
        return {"url": run["url"], "status": "blocked"}
    repair_run_id = str(uuid.uuid4())
    run["run_id"] = repair_run_id
    run["receipt_file"] = str(receipt_file_path(ledger.path, repair_run_id))
    conflict_ctx = ledger.conflict_context_for_attempt(run["node_id"], attempt)
    if conflict_ctx is not None:
        run["conflict_context"] = conflict_ctx
    else:
        prev_ctx = ledger.previous_attempt_context(run["node_id"], attempt)
        if prev_ctx is not None:
            run["previous_attempt"] = prev_ctx
    try:
        current = {item["id"]: item for item in list_issues(repository, github_login())}
        issue = current.get(run["node_id"])
        if issue is None:
            ledger.finish(run["node_id"], attempt, "blocked", summary="Issue is no longer open or eligible",
                          run_id=repair_run_id)
            return {"url": run["url"], "status": "blocked"}
        if conflict_ctx is not None:
            command(["git", "-C", str(repository["repo_path"]), "fetch", "origin"])
        candidate_task_id = create_orca_task(config, run_id, run)
        ledger.ensure_orca_identity_available(
            run["node_id"], attempt, "orca_task_id", candidate_task_id
        )
        task_id = candidate_task_id
        agent = select_agent(issue, config)
        base_branch = _pin_canonical_base_branch(
            repository["repo_path"],
            preferred_worktree_base_branch(repository["repo_path"]),
            repository.get("base_branch"),
        )
        base_args = ("--base-branch", base_branch) if base_branch else ()
        start_comment = (
            f"Resolving PR #{conflict_ctx.get('pr_number')} conflicts ({agent})"
            if conflict_ctx is not None else f"Starting {agent}"
        )
        start_timeout_ms = str(int(config.get("worker_start_timeout_ms", DEFAULT_WORKER_START_TIMEOUT_MS)))
        response = orca_call(
            config, "orchestration", "worker-start", "--run", run_id, "--task", task_id,
            "--worktree", "new-child", "--repo", f"path:{repository['repo_path']}",
            *base_args,
            "--name", f"issue-{run['issue_number']}-attempt-{attempt}",
            "--display-name", f"#{run['issue_number']} {run['title']}",
            "--comment", start_comment, "--agent", agent, "--setup", config["orca"]["setup"],
            "--timeout-ms", start_timeout_ms,
        )
        dispatch_id = nested_value(response, ("result", "dispatch", "id"),
                                   ("result", "dispatchId"), ("result", "worker", "dispatchId"))
        if not isinstance(dispatch_id, str) or not dispatch_id:
            raise OrcaEvidenceError("Orca worker receipt omitted its Dispatch identity")
        ledger.ensure_orca_identity_available(run["node_id"], attempt, "orca_dispatch_id", dispatch_id)
        dispatch_identity_verified = True
        worktree = resolve_worker_worktree(config, response)
        if not isinstance(worktree, dict):
            raise OrcaEvidenceError("Orca worker receipt omitted its worktree identity")
        worktree_id = worktree.get("id") or worktree.get("worktreeId")
        worktree_path = worktree.get("path") or worktree.get("worktreePath")
        branch = str(worktree.get("branch", "")).removeprefix("refs/heads/")
        if not all(isinstance(value, str) and value for value in (worktree_id, worktree_path, branch)):
            raise OrcaEvidenceError("Orca worker receipt omitted worktree path or branch")
        ledger.assign_orca(
            run["node_id"], attempt, run_id=repair_run_id, agent_id=agent,
            orca_task_id=task_id, orca_dispatch_id=dispatch_id, orca_worktree_id=worktree_id,
            worktree_path=worktree_path, branch=branch,
        )
        orca_call(config, "worktree", "set", "--worktree", f"id:{worktree_id}",
                  "--issue", str(run["issue_number"]), "--workspace-status", "in-progress",
                  "--comment", f"{agent}: investigating")
        return {"url": run["url"], "attempt": attempt, "status": "running", "agent": agent,
                "orca_task_id": task_id, "orca_dispatch_id": dispatch_id,
                "orca_worktree_id": worktree_id}
    except WatcherError as exc:
        summary = str(exc)
        task_id = locals().get("task_id")
        worker_started = "response" in locals()
        if (
            not worker_started
            and task_id is None
            and not isinstance(exc, OrcaIdentityError)
            and bool(config.get("policy", {}).get("transient_network_retry"))
            and is_transient_network_error(summary)
        ):
            ledger.unclaim_transient(run["node_id"], attempt, summary)
            return {
                "url": run["url"],
                "attempt": attempt,
                "status": "queued",
                "deferred_network": True,
                "summary": summary,
            }
        residual_dispatch = (find_named_string(exc.response, {"dispatchId", "dispatch_id"})
                             if isinstance(exc, OrcaCommandError) else None)
        stalled = (find_named_string(exc.response, {"lastError", "last_error"})
                   if isinstance(exc, OrcaCommandError) else None) == "agent_prompt_stalled"
        blocked = find_worktree(exc.response) if isinstance(exc, OrcaCommandError) else {}
        if worker_started:
            local_worktree = locals().get("worktree")
            if isinstance(local_worktree, dict):
                blocked = local_worktree
            local_dispatch = locals().get("dispatch_id")
            if isinstance(local_dispatch, str) and local_dispatch:
                residual_dispatch = local_dispatch
        if worker_started and locals().get("dispatch_identity_verified") is True:
            try:
                orca_call(config, "orchestration", "worker-stop", "--dispatch", residual_dispatch)
            except WatcherError as stop_error:
                summary = f"{summary}; failed to fence the new Orca worker: {stop_error}"
        if not blocked and isinstance(exc, OrcaCommandError):
            residual_worktree_id = find_worktree_id(exc.response)
            if residual_worktree_id:
                residual_path = Path(residual_worktree_id.split("::", 1)[1])
                if residual_path.is_dir():
                    blocked = {"id": residual_worktree_id, "path": str(residual_path),
                               "branch": git(residual_path, "branch", "--show-current")}
        if stalled and residual_dispatch and blocked and isinstance(task_id, str):
            worktree_id = blocked.get("id") or blocked.get("worktreeId")
            worktree_path = blocked.get("path") or blocked.get("worktreePath")
            branch = str(blocked.get("branch", "")).removeprefix("refs/heads/")
            if all(isinstance(value, str) and value
                   for value in (worktree_id, worktree_path, branch)):
                try:
                    ledger.ensure_orca_identity_available(
                        run["node_id"], attempt, "orca_dispatch_id", residual_dispatch
                    )
                    stalled_dispatch_verified = True
                    ledger.assign_orca(
                        run["node_id"], attempt, run_id=repair_run_id, agent_id=agent,
                        orca_task_id=task_id, orca_dispatch_id=residual_dispatch,
                        orca_worktree_id=worktree_id, worktree_path=worktree_path, branch=branch,
                    )
                except OrcaIdentityError as identity_error:
                    summary = str(identity_error)
                    if locals().get("stalled_dispatch_verified") is True:
                        try:
                            orca_call(config, "orchestration", "worker-stop",
                                      "--dispatch", residual_dispatch)
                        except WatcherError as stop_error:
                            summary = f"{summary}; failed to fence the new Orca worker: {stop_error}"
                    failure_fields = {"summary": summary, "run_id": repair_run_id,
                                      "orca_task_id": task_id}
                    if locals().get("stalled_dispatch_verified") is True:
                        failure_fields["orca_dispatch_id"] = residual_dispatch
                    ledger.finish(run["node_id"], attempt, "needs-human",
                                  validate_orca=True, **failure_fields)
                    return {"url": run["url"], "attempt": attempt,
                            "status": "needs-human", "summary": summary}
                return {"url": run["url"], "attempt": attempt, "status": "running",
                        "agent": agent, "orca_task_id": task_id,
                        "orca_dispatch_id": residual_dispatch, "orca_worktree_id": worktree_id,
                        "warning": "Orca readiness timed out after the Agent received its prompt"}
        if not blocked and not worker_started and not isinstance(exc, OrcaIdentityError):
            try:
                blocked = create_blocked_worktree(config, repository, run, summary)
            except WatcherError:
                blocked = {}
        worktree_id = blocked.get("id") or blocked.get("worktreeId")
        fields = {"summary": summary, "run_id": repair_run_id}
        if isinstance(task_id, str):
            fields["orca_task_id"] = task_id
        dispatch_safe = locals().get("dispatch_identity_verified") is True
        if residual_dispatch and not dispatch_safe:
            try:
                ledger.ensure_orca_identity_available(
                    run["node_id"], attempt, "orca_dispatch_id", residual_dispatch
                )
                dispatch_safe = True
            except OrcaIdentityError as identity_error:
                summary = str(identity_error)
                fields["summary"] = summary
                blocked = {}
                worktree_id = None
        if residual_dispatch and dispatch_safe:
            fields["orca_dispatch_id"] = residual_dispatch
        if isinstance(worktree_id, str):
            worktree_path = blocked.get("path") or blocked.get("worktreePath")
            try:
                ledger.ensure_orca_identity_available(
                    run["node_id"], attempt, "orca_worktree_id", worktree_id
                )
                ledger.ensure_orca_identity_available(
                    run["node_id"], attempt, "worktree_path", worktree_path
                )
                fields["orca_worktree_id"] = worktree_id
                fields["worktree_path"] = worktree_path
                fields["branch"] = str(blocked.get("branch", "")).removeprefix("refs/heads/")
            except OrcaIdentityError as identity_error:
                summary = str(identity_error)
                fields["summary"] = summary
        ledger.finish(run["node_id"], attempt, "needs-human", validate_orca=True, **fields)
        return {"url": run["url"], "attempt": attempt, "status": "needs-human", "summary": summary,
                "orca_worktree_id": worktree_id}


def worker_state(value: dict[str, Any]) -> str:
    states = set(named_values(value, {"outcome", "status", "state", "taskStatus", "dispatchStatus"}))
    if states.intersection({"failed", "stopped", "blocked", "cancelled"}):
        return "failed"
    if states.intersection({"succeeded", "completed", "settled"}):
        return "completed"
    return "running"


def run_pre_merge_commands(
    worktree: Path,
    commands: list[str],
    *,
    timeout: float | None = 600.0,
) -> str | None:
    env = os.environ.copy()
    env.setdefault("CI", "1")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GH_PROMPT_DISABLED", "1")
    env.setdefault("GCM_INTERACTIVE", "never")
    for cmd in commands:
        try:
            result = subprocess.run(
                cmd,
                cwd=worktree,
                env=env,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                shell=True,
                check=False,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except subprocess.TimeoutExpired:
            return f"pre-merge verification timed out after {timeout}s (`{cmd}`)"
        if result.returncode != 0:
            detail = (result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}")
            return f"pre-merge verification failed (`{cmd}`): {detail[:240]}"
    return None


def find_existing_open_pr(repository: str, branch: str) -> dict[str, Any] | None:
    result = command([
        "gh", "pr", "list", "--repo", repository, "--head", branch,
        "--state", "open", "--json", "number,url",
    ])
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "failed to check existing open PRs")
    try:
        items = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise WatcherError("gh pr list returned invalid JSON") from exc
    if isinstance(items, list) and items:
        first = items[0]
        if isinstance(first, dict) and isinstance(first.get("url"), str) and isinstance(first.get("number"), int):
            return {"pr_number": first["number"], "pr_url": first["url"]}
    return None


def publish_attempt_pr(
    config: dict[str, Any],
    repository: dict[str, Any],
    attempt: dict[str, Any],
    summary: str,
) -> dict[str, Any]:
    worktree = Path(str(attempt["worktree_path"]))
    branch = str(attempt["branch"])
    slug = str(repository["repository"])
    push = command(["git", "-C", str(worktree), "push", "-u", "origin", branch])
    if push.returncode:
        raise WatcherError(push.stderr.strip() or push.stdout.strip() or f"git push failed for {branch}")
    existing = find_existing_open_pr(slug, branch)
    if existing is not None:
        return existing
    issue_num = attempt["issue_number"]
    title = f"{attempt.get('title') or f'Fix issue #{issue_num}'} (#{issue_num})"
    body = (
        f"Closes #{issue_num}\n\n"
        f"## Automated Repair Summary\n\n"
        f"{summary}\n\n"
        f"- Issue: {attempt['url']}\n"
        f"- Attempt: {attempt['attempt_number']}\n"
        f"- Branch: `{branch}`\n"
        f"- Base SHA: `{attempt.get('base_sha') or ''}`\n"
        f"- Head SHA: `{attempt.get('head_sha') or ''}`\n"
    )
    created = command([
        "gh", "pr", "create", "--repo", slug, "--head", branch,
        "--title", title, "--body", body,
    ])
    if created.returncode:
        existing = find_existing_open_pr(slug, branch)
        if existing is not None:
            return existing
        raise WatcherError(created.stderr.strip() or created.stdout.strip() or "gh pr create failed")
    existing = find_existing_open_pr(slug, branch)
    if existing is not None:
        return existing
    pr_url = next((line.strip() for line in reversed(created.stdout.splitlines())
                   if line.strip().startswith("https://github.com/")), "")
    if not pr_url:
        raise WatcherError("gh pr create did not return a PR URL")
    pr_view = github_pr_view(pr_url)
    return {"pr_number": int(pr_view["number"]), "pr_url": str(pr_view["url"])}


def github_pr_view(pr_url: str) -> dict[str, Any]:
    result = command([
        "gh", "pr", "view", pr_url, "--json",
        "number,url,state,mergeable,mergeStateStatus,statusCheckRollup,headRefOid,baseRefName,headRefName",
    ])
    if result.returncode:
        raise WatcherError(result.stderr.strip() or f"gh pr view failed for {pr_url}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise WatcherError("gh pr view returned invalid JSON") from exc
    if not isinstance(value, dict) or not value.get("state"):
        raise WatcherError("gh pr view returned an unexpected payload")
    return value


def try_clean_merge_pr_conflict(
    worktree: Path,
    head_branch: str,
    base_branch: str,
    pre_merge_commands: list[str],
) -> str | None:
    """Attempt a clean deterministic merge of origin/<base_branch> into the PR worktree.
    Returns the new HEAD SHA if the merge, pre-merge checks, and push all succeed;
    otherwise aborts/resets cleanly and returns None so an AI worker can resolve conflicts.
    """
    if not head_branch or not base_branch or not worktree.is_dir():
        return None
    try:
        if git(worktree, "status", "--porcelain"):
            return None
        old_head = git(worktree, "rev-parse", "HEAD")
    except WatcherError:
        return None
    fetch = command(["git", "-C", str(worktree), "fetch", "origin", base_branch])
    if fetch.returncode != 0:
        return None
    merge = command([
        "git", "-C", str(worktree), "-c", "commit.gpgsign=false",
        "merge", "--no-edit", f"origin/{base_branch}",
    ])
    if merge.returncode != 0:
        command(["git", "-C", str(worktree), "merge", "--abort"])
        return None
    if pre_merge_commands and run_pre_merge_commands(worktree, pre_merge_commands) is not None:
        command(["git", "-C", str(worktree), "reset", "--hard", old_head])
        return None
    push = command(["git", "-C", str(worktree), "push", "origin", f"HEAD:refs/heads/{head_branch}"])
    if push.returncode != 0:
        command(["git", "-C", str(worktree), "reset", "--hard", old_head])
        return None
    try:
        return git(worktree, "rev-parse", "HEAD")
    except WatcherError:
        return None


def publish_conflict_resolution_pr(
    config: dict[str, Any],
    repository: dict[str, Any],
    attempt: dict[str, Any],
    conflict_ctx: dict[str, Any],
) -> dict[str, Any]:
    worktree = Path(str(attempt["worktree_path"]))
    head_branch = str(conflict_ctx.get("head_branch") or "")
    base_branch = str(conflict_ctx.get("base_branch") or "main")
    pr_url = str(conflict_ctx.get("pr_url") or "")
    pr_number = conflict_ctx.get("pr_number")
    if not head_branch or not pr_url:
        raise WatcherError("conflict resolution context is missing PR branch or URL")
    fetch = command(["git", "-C", str(worktree), "fetch", "origin", base_branch])
    if fetch.returncode != 0:
        raise WatcherError(fetch.stderr.strip() or f"git fetch origin {base_branch} failed")
    ancestor = command([
        "git", "-C", str(worktree), "merge-base", "--is-ancestor", f"origin/{base_branch}", "HEAD",
    ])
    if ancestor.returncode != 0:
        raise WatcherError(
            f"conflict resolution commit does not incorporate latest origin/{base_branch}"
        )
    push = command(["git", "-C", str(worktree), "push", "origin", f"HEAD:refs/heads/{head_branch}"])
    if push.returncode != 0:
        expected_sha = str(conflict_ctx.get("head_sha") or "")
        lease = (
            f"--force-with-lease=refs/heads/{head_branch}:{expected_sha}"
            if expected_sha else "--force-with-lease"
        )
        push = command([
            "git", "-C", str(worktree), "push", lease, "origin", f"HEAD:refs/heads/{head_branch}",
        ])
        if push.returncode != 0:
            raise WatcherError(
                push.stderr.strip() or push.stdout.strip()
                or f"git push to existing PR branch {head_branch} failed"
            )
    if not isinstance(pr_number, int):
        pr_view = github_pr_view(pr_url)
        pr_number = int(pr_view["number"])
        pr_url = str(pr_view["url"])
    return {"pr_number": pr_number, "pr_url": pr_url}


def evaluate_pr_checks(rollup: Any) -> tuple[str, str]:
    if not isinstance(rollup, list) or not rollup:
        return "passed", "no CI checks configured"
    failed: list[str] = []
    pending: list[str] = []
    for item in rollup:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("context") or "check")
        conclusion = str(item.get("conclusion") or "").upper()
        state = str(item.get("state") or item.get("status") or "").upper()
        if conclusion in CI_FAILURE_CONCLUSIONS or state in CI_FAILURE_CONCLUSIONS:
            failed.append(f"{name} ({conclusion or state})")
        elif state in CI_PENDING_STATES or (not conclusion and state not in {"SUCCESS", "COMPLETED", "NEUTRAL", "SKIPPED"}):
            pending.append(name)
    if failed:
        return "failed", f"CI checks failed: {', '.join(failed[:5])}"
    if pending:
        return "pending", f"waiting for CI checks: {', '.join(pending[:5])}"
    return "passed", f"all {len(rollup)} CI check(s) passed"


def merge_github_pr(pr_url: str, method: str) -> None:
    flag = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}[method]
    result = command(["gh", "pr", "merge", pr_url, flag, "--delete-branch"])
    if result.returncode:
        state = github_pr_view(pr_url)
        if state.get("state") != "MERGED":
            raise WatcherError(result.stderr.strip() or result.stdout.strip() or "gh pr merge failed")
    confirmed = github_pr_view(pr_url)
    if confirmed.get("state") != "MERGED":
        raise WatcherError(f"PR remained in state {confirmed.get('state')} after merge")


def _git_operation_in_progress(repo: Path) -> bool:
    # Note: Git retains REBASE_HEAD after a completed rebase (like ORIG_HEAD);
    # active rebases are indicated by the rebase-merge or rebase-apply directories.
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        resolved = command(["git", "-C", str(repo), "rev-parse", "--git-path", marker])
        if resolved.returncode != 0:
            continue
        raw = resolved.stdout.strip()
        if not raw:
            continue
        marker_path = Path(raw)
        if not marker_path.is_absolute():
            marker_path = (repo / marker_path).resolve()
        if marker_path.exists():
            return True
    return False


def _resolve_local_base_branch(repo: Path, base_branch: str | None = None) -> str | None:
    if isinstance(base_branch, str) and base_branch.strip():
        return base_branch.strip().removeprefix("refs/heads/")
    remote_head = command(["git", "-C", str(repo), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if remote_head.returncode == 0:
        ref = remote_head.stdout.strip()
        if ref.startswith("origin/") and len(ref) > len("origin/"):
            return ref.removeprefix("origin/")
    current = command(["git", "-C", str(repo), "branch", "--show-current"])
    if current.returncode == 0:
        branch = current.stdout.strip()
        if branch:
            return branch
    return None


def _extract_merge_tree_conflicts(output: str) -> list[str]:
    conflicts: list[str] = []
    for line in output.splitlines():
        match = re.search(r"CONFLICT \([^)]*\):.*?\bin\s+(.+)$", line.strip())
        if match:
            path = match.group(1).strip()
            if path and path not in conflicts:
                conflicts.append(path)
    return conflicts


def active_local_dev_lock(
    repo: Path,
    *,
    at: dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Return active local direct-dev lock metadata if present and not expired."""
    try:
        lock_path = git_common_dir(repo) / LOCAL_DEV_LOCK_FILENAME
    except WatcherError:
        return None
    if not lock_path.is_file():
        return None
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    current = at or now()
    started_raw = payload.get("started_at")
    if isinstance(started_raw, str) and started_raw.strip():
        try:
            started_dt = parse_time(started_raw)
            if (current - started_dt).total_seconds() > LOCAL_DEV_LOCK_TTL_SECONDS:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return None
        except ValueError:
            pass
    return payload


def local_main_busy_reason(
    repo: Path,
    base_branch: str | None = None,
    *,
    at: dt.datetime | None = None,
) -> str | None:
    """Return a human-readable reason to defer auto-merge when local base branch is actively edited."""
    if not repo.is_dir():
        return None
    lock = active_local_dev_lock(repo, at=at)
    if lock is not None:
        title = str(lock.get("title") or "").strip()
        return f"active local direct-dev session ({title[:60]})" if title else "active local direct-dev session"
    branch = _resolve_local_base_branch(repo, base_branch)
    if not branch:
        return None
    current_res = command(["git", "-C", str(repo), "branch", "--show-current"])
    current_branch = current_res.stdout.strip() if current_res.returncode == 0 else ""
    if current_branch != branch:
        return None
    dirty = command(["git", "-C", str(repo), "status", "--porcelain"])
    if dirty.returncode == 0 and (dirty.stdout.strip() or _git_operation_in_progress(repo)):
        return f"local {branch} working tree has uncommitted changes"
    return None


def _rev_list_counts(repo: Path, local_ref: str, remote_ref: str) -> tuple[int, int] | None:
    counts = command(["git", "-C", str(repo), "rev-list", "--left-right", "--count", f"{local_ref}...{remote_ref}"])
    if counts.returncode != 0:
        return None
    parts = counts.stdout.strip().split()
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def _find_subsumed_local_prefix(
    repo: Path,
    local_ref: str,
    remote_ref: str,
) -> tuple[str | None, bool]:
    """Identify a contiguous prefix of local-only commits already subsumed by remote_ref.

    Uses read-only ``git merge-tree --write-tree --merge-base=<parent> <remote_ref> <commit>``.
    A single-parent commit is provably already contained in ``remote_ref`` (for example,
    after a GitHub squash merge) when replaying its diff onto ``remote_ref`` succeeds
    cleanly and yields the exact same tree as ``remote_ref^{tree}``.
    Returns ``(last_subsumed_sha, all_local_commits_subsumed)``.
    """
    remote_tree_res = command(["git", "-C", str(repo), "rev-parse", f"{remote_ref}^{{tree}}"])
    if remote_tree_res.returncode != 0:
        return None, False
    remote_tree = remote_tree_res.stdout.strip()
    if not remote_tree:
        return None, False
    rev_list = command([
        "git", "-C", str(repo), "rev-list", "--reverse", "--first-parent", f"{remote_ref}..{local_ref}",
    ])
    if rev_list.returncode != 0:
        return None, False
    commits = [line.strip() for line in rev_list.stdout.splitlines() if line.strip()]
    if not commits:
        return None, False
    last_subsumed: str | None = None
    subsumed_count = 0
    for commit in commits:
        parents_res = command(["git", "-C", str(repo), "rev-list", "--parents", "-n", "1", commit])
        if parents_res.returncode != 0:
            break
        parts = parents_res.stdout.strip().split()
        # Only evaluate single-parent non-merge commits.
        if len(parts) != 2:
            break
        parent = parts[1]
        mt = command([
            "git", "-C", str(repo), "merge-tree", "--write-tree",
            f"--merge-base={parent}", remote_ref, commit,
        ])
        if mt.returncode != 0:
            break
        result_tree = mt.stdout.splitlines()[0].strip() if mt.stdout.strip() else ""
        if result_tree != remote_tree:
            break
        last_subsumed = commit
        subsumed_count += 1
    return last_subsumed, subsumed_count == len(commits)


def _rev_sha(repo: Path, ref: str) -> str | None:
    res = command(["git", "-C", str(repo), "rev-parse", ref])
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


def sync_local_base_branch(
    repo: Path,
    base_branch: str | None = None,
    *,
    fetch: bool = True,
    auto_push: bool = False,
) -> dict[str, Any]:
    """Deterministically sync local base_branch with origin/<base_branch>.

    Fast-forwards when local is strictly behind, automatically skips
    squash-subsumed local commit prefixes or rebases conflict-free diverged
    local commits when the working tree is clean and a read-only merge-tree
    preflight proves there are zero conflicts, and (when ``auto_push=True``)
    fast-forward pushes clean local commits ahead of ``origin/<base_branch>``.
    Never uses AI, never force-pushes or force-resets, never overwrites
    uncommitted changes, and never leaves a conflicted rebase in progress.
    """
    if not repo.is_dir():
        return {"status": "skipped", "reason": "repository path not found"}
    if active_local_dev_lock(repo) is not None:
        return {"status": "local-dev-skipped", "reason": "active local direct-dev session"}
    did_fetch = False
    if fetch:
        fetched = command(["git", "-C", str(repo), "fetch", "origin"])
        if fetched.returncode != 0:
            return {
                "status": "fetch-failed",
                "reason": fetched.stderr.strip() or fetched.stdout.strip() or "git fetch origin failed",
            }
        did_fetch = True
    branch = _resolve_local_base_branch(repo, base_branch)
    if not branch:
        return {"status": "skipped", "reason": "unknown base branch"}
    remote_ref = f"refs/remotes/origin/{branch}"
    local_ref = f"refs/heads/{branch}"
    if command(["git", "-C", str(repo), "rev-parse", "--verify", remote_ref]).returncode != 0:
        return {"status": "skipped", "branch": branch, "reason": f"origin/{branch} not found"}
    if command(["git", "-C", str(repo), "rev-parse", "--verify", local_ref]).returncode != 0:
        return {"status": "skipped", "branch": branch, "reason": f"local branch {branch} not found"}
    counts = _rev_list_counts(repo, local_ref, remote_ref)
    if counts is None:
        return {"status": "skipped", "branch": branch, "reason": "failed to compare local and remote refs"}
    ahead, behind = counts
    local_sha = _rev_sha(repo, local_ref)
    remote_sha = _rev_sha(repo, remote_ref)
    current_result = command(["git", "-C", str(repo), "branch", "--show-current"])
    current_branch = current_result.stdout.strip() if current_result.returncode == 0 else ""
    if behind == 0:
        if ahead == 0 or not auto_push:
            return {"status": "up-to-date", "branch": branch, "ahead": ahead, "behind": 0}
        if current_branch != branch:
            return {
                "status": "up-to-date",
                "branch": branch,
                "ahead": ahead,
                "behind": 0,
                "push_skipped": f"{current_branch or 'detached HEAD'} is checked out",
            }
        dirty = command(["git", "-C", str(repo), "status", "--porcelain"])
        if dirty.returncode != 0 or dirty.stdout.strip() or _git_operation_in_progress(repo):
            return {
                "status": "dirty-skipped",
                "branch": branch,
                "ahead": ahead,
                "behind": 0,
                "reason": "working tree has uncommitted changes or an in-progress git operation",
            }
        if not did_fetch:
            fetched = command(["git", "-C", str(repo), "fetch", "origin"])
            if fetched.returncode != 0:
                return {
                    "status": "fetch-failed",
                    "branch": branch,
                    "ahead": ahead,
                    "behind": 0,
                    "reason": fetched.stderr.strip() or fetched.stdout.strip() or "git fetch origin failed",
                }
            refreshed = _rev_list_counts(repo, local_ref, remote_ref)
            if refreshed is None:
                return {"status": "skipped", "branch": branch, "reason": "failed to compare local and remote refs"}
            ahead, behind = refreshed
            local_sha = _rev_sha(repo, local_ref)
            remote_sha = _rev_sha(repo, remote_ref)
            if behind == 0 and ahead == 0:
                return {"status": "up-to-date", "branch": branch, "ahead": 0, "behind": 0}
        if behind == 0 and ahead > 0:
            pushed = command(["git", "-C", str(repo), "push", "origin", branch])
            if pushed.returncode == 0:
                return {"status": "synced", "branch": branch, "ahead": ahead, "behind": 0, "mode": "auto-push"}
            return {
                "status": "push-failed",
                "branch": branch,
                "ahead": ahead,
                "behind": 0,
                "local_sha": local_sha,
                "remote_sha": remote_sha,
                "reason": pushed.stderr.strip() or pushed.stdout.strip() or f"git push origin {branch} failed",
            }
    if ahead > 0:
        if current_branch != branch:
            return {
                "status": "diverged",
                "branch": branch,
                "ahead": ahead,
                "behind": behind,
                "conflict": False,
                "local_sha": local_sha,
                "remote_sha": remote_sha,
                "reason": f"local {branch} has {ahead} unpushed commit(s) and is {behind} behind origin/{branch} while {current_branch or 'detached HEAD'} is checked out",
            }
        dirty = command(["git", "-C", str(repo), "status", "--porcelain"])
        if dirty.returncode != 0 or dirty.stdout.strip() or _git_operation_in_progress(repo):
            return {
                "status": "dirty-skipped",
                "branch": branch,
                "ahead": ahead,
                "behind": behind,
                "reason": "working tree has uncommitted changes or an in-progress git operation",
            }

        def _finish_rebased(rebase_mode: str) -> dict[str, Any]:
            if auto_push:
                post_counts = _rev_list_counts(repo, local_ref, remote_ref)
                if post_counts is not None and post_counts[0] > 0 and post_counts[1] == 0:
                    pushed = command(["git", "-C", str(repo), "push", "origin", branch])
                    if pushed.returncode == 0:
                        return {
                            "status": "synced",
                            "branch": branch,
                            "ahead": ahead,
                            "behind": behind,
                            "mode": "auto-rebase-push",
                        }
                    return {
                        "status": "synced",
                        "branch": branch,
                        "ahead": post_counts[0],
                        "behind": 0,
                        "local_sha": _rev_sha(repo, local_ref),
                        "remote_sha": remote_sha,
                        "mode": rebase_mode,
                        "push_failed": (
                            pushed.stderr.strip() or pushed.stdout.strip() or f"git push origin {branch} failed"
                        ),
                    }
            return {
                "status": "synced",
                "branch": branch,
                "ahead": ahead,
                "behind": behind,
                "mode": rebase_mode,
            }

        last_subsumed, all_subsumed = _find_subsumed_local_prefix(repo, local_ref, remote_ref)
        if all_subsumed and last_subsumed is not None:
            rebased = command(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "rebase", "--onto", remote_ref, "HEAD"])
            if rebased.returncode == 0:
                return {
                    "status": "synced",
                    "branch": branch,
                    "ahead": ahead,
                    "behind": behind,
                    "mode": "squash-skip",
                }
            command(["git", "-C", str(repo), "rebase", "--abort"])
        elif last_subsumed is not None:
            subsumed_preflight = command([
                "git", "-C", str(repo), "merge-tree", "--write-tree",
                f"--merge-base={last_subsumed}", remote_ref, "HEAD",
            ])
            if subsumed_preflight.returncode == 0:
                rebased = command(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "rebase", "--onto", remote_ref, last_subsumed])
                if rebased.returncode == 0:
                    return _finish_rebased("auto-rebase-onto")
                command(["git", "-C", str(repo), "rebase", "--abort"])

        preflight = command(["git", "-C", str(repo), "merge-tree", "--write-tree", "HEAD", remote_ref])
        if preflight.returncode != 0:
            conflict_files = _extract_merge_tree_conflicts(f"{preflight.stdout}\n{preflight.stderr}")
            return {
                "status": "diverged",
                "branch": branch,
                "ahead": ahead,
                "behind": behind,
                "conflict": True,
                "conflict_files": conflict_files,
                "local_sha": local_sha,
                "remote_sha": remote_sha,
                "reason": f"local {branch} has {ahead} unpushed commit(s) that conflict with origin/{branch}",
            }
        rebased = command(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "rebase", remote_ref])
        if rebased.returncode == 0:
            return _finish_rebased("auto-rebase")
        command(["git", "-C", str(repo), "rebase", "--abort"])
        return {
            "status": "diverged",
            "branch": branch,
            "ahead": ahead,
            "behind": behind,
            "conflict": True,
            "local_sha": local_sha,
            "remote_sha": remote_sha,
            "reason": rebased.stderr.strip() or rebased.stdout.strip() or "auto-rebase aborted due to conflict",
        }
    if current_branch == branch:
        dirty = command(["git", "-C", str(repo), "status", "--porcelain"])
        if dirty.returncode != 0 or dirty.stdout.strip() or _git_operation_in_progress(repo):
            return {
                "status": "dirty-skipped",
                "branch": branch,
                "behind": behind,
                "reason": "working tree has uncommitted changes or an in-progress git operation",
            }
        merged = command(["git", "-C", str(repo), "merge", "--ff-only", remote_ref])
        if merged.returncode == 0:
            return {"status": "synced", "branch": branch, "behind": behind, "mode": "ff-merge"}
        return {
            "status": "failed",
            "branch": branch,
            "behind": behind,
            "reason": merged.stderr.strip() or merged.stdout.strip() or "git merge --ff-only failed",
        }
    updated_ref = command(["git", "-C", str(repo), "branch", "-f", branch, remote_ref])
    if updated_ref.returncode == 0:
        return {"status": "synced", "branch": branch, "behind": behind, "mode": "ref-ff"}
    return {
        "status": "skipped",
        "branch": branch,
        "behind": behind,
        "reason": updated_ref.stderr.strip() or updated_ref.stdout.strip() or f"cannot update {branch}",
    }


def _valid_branch_sync_receipt_dict(payload: str) -> dict[str, Any] | None:
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if (isinstance(value, dict)
            and value.get("status") in BRANCH_SYNC_STATES
            and isinstance(value.get("summary"), str)):
        return value
    return None


def parse_branch_sync_receipt(output: str) -> dict[str, Any] | None:
    cleaned = strip_ansi(output)
    lines = cleaned.splitlines()
    parsed: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(lines):
        match = BRANCH_SYNC_RECEIPT_START.match(raw_line)
        if not match:
            continue
        first_chunk = match.group(1).rstrip()
        direct = _valid_branch_sync_receipt_dict(first_chunk)
        if direct is not None:
            parsed.append(direct)
            continue
        parts = [first_chunk]
        for cont in lines[idx + 1:idx + 31]:
            stripped = cont.strip()
            if not stripped or "AUTOPILOT_BRANCH_SYNC_RESULT" in stripped:
                break
            parts.append(stripped)
            for joiner in ("", " "):
                candidate = _valid_branch_sync_receipt_dict(joiner.join(parts))
                if candidate is not None:
                    parsed.append(candidate)
                    break
            else:
                continue
            break
    if parsed:
        return parsed[-1]
    return None


def branch_sync_prompt(
    repository: dict[str, Any],
    branch: str,
    local_sha: str,
    remote_sha: str,
    ahead: int,
    behind: int,
    conflict_files: list[str],
    attempt: int,
    max_attempts: int,
    pre_merge_commands: list[str],
    *,
    receipt_file: Path | str | None = None,
) -> str:
    files_note = (
        f"Conflicting files detected by merge-tree: {', '.join(conflict_files)}."
        if conflict_files else "Conflicting files detected during rebase preflight."
    )
    verify_note = (
        f"Run these verification commands before finishing: {'; '.join(pre_merge_commands)}."
        if pre_merge_commands else "Run the repository's relevant automated test suite before finishing."
    )
    receipt_file_note = (
        f"Also write the exact JSON object (without the `AUTOPILOT_BRANCH_SYNC_RESULT: ` prefix) to `{receipt_file}` "
        "before printing the receipt so long terminal logs cannot truncate your result.\n"
        if receipt_file else ""
    )
    return (
        f"You are resolving a local base branch divergence for `{repository['repository']}` "
        f"(branch `{branch}`, attempt {attempt}/{max_attempts}). "
        f"Local `{branch}` ({local_sha[:12]}) is {ahead} commit(s) ahead and {behind} commit(s) behind "
        f"`refs/remotes/origin/{branch}` ({remote_sha[:12]}). {files_note} "
        "You are running inside an isolated Orca child worktree branched from the local base branch. "
        "CRITICAL NETWORK RULE: Do NOT run `git fetch` or `git push` — your sandbox may have no GitHub "
        "network access. Only resolve conflicts locally, verify tests, and leave a clean commit history; "
        f"the host Autopilot daemon will atomically update local `{branch}`, re-fetch, and run "
        f"`git push origin {branch}` automatically after you finish. "
        "Steps:\n"
        f"1. Inspect `git log --left-right --oneline HEAD...refs/remotes/origin/{branch}`.\n"
        f"2. Rebase onto `refs/remotes/origin/{branch}` (`git rebase refs/remotes/origin/{branch}`, or "
        f"`git rebase --onto refs/remotes/origin/{branch} <subsumed-commit>` when local commits were "
        "already squash-merged into remote), preserving all valid local and remote changes. Never drop "
        "unmerged local work, never force-push, and never leave a rebase/merge in progress.\n"
        f"3. Ensure `git merge-base --is-ancestor {remote_sha} HEAD` succeeds and `git status --short` is clean.\n"
        f"4. {verify_note}\n"
        f"5. {receipt_file_note}Output exactly one single-line receipt using the literal prefix `AUTOPILOT_BRANCH_SYNC_RESULT: `:\n"
        f'AUTOPILOT_BRANCH_SYNC_RESULT: {{"status":"resolved","branch":"{branch}","base_sha":"{remote_sha}",'
        '"head_sha":"<resolved HEAD SHA>","summary":"<concise summary>"}}\n'
        'If a semantic conflict requires human judgment or tests cannot pass, abort any in-progress rebase/merge '
        'and output `status":"needs-human"` with the reason. Then send the Orca `worker_done` required by the dispatch.'
    )


def _apply_verified_branch_sync(
    repo: Path,
    branch: str,
    expected_local_sha: str,
    expected_remote_sha: str,
    candidate_sha: str,
) -> str | None:
    """Atomically apply a verified candidate commit onto local base branch without git reset --hard."""
    if active_local_dev_lock(repo) is not None:
        return "active local direct-dev session"
    dirty = command(["git", "-C", str(repo), "status", "--porcelain"])
    if dirty.returncode != 0 or dirty.stdout.strip() or _git_operation_in_progress(repo):
        return "working tree has uncommitted changes or an in-progress git operation"
    local_ref = f"refs/heads/{branch}"
    actual_local = _rev_sha(repo, local_ref)
    if actual_local != expected_local_sha:
        return f"local {branch} moved during resolution ({actual_local} != {expected_local_sha})"
    ancestor = command(["git", "-C", str(repo), "merge-base", "--is-ancestor", expected_remote_sha, candidate_sha])
    if ancestor.returncode != 0:
        return f"resolved commit {candidate_sha[:12]} does not descend from origin/{branch} ({expected_remote_sha[:12]})"
    current_res = command(["git", "-C", str(repo), "branch", "--show-current"])
    current_branch = current_res.stdout.strip() if current_res.returncode == 0 else ""
    if current_branch == branch:
        rt = command(["git", "-C", str(repo), "read-tree", "-m", "-u", "HEAD", candidate_sha])
        if rt.returncode != 0:
            return rt.stderr.strip() or rt.stdout.strip() or "git read-tree failed to update working tree safely"
        updated = command(["git", "-C", str(repo), "update-ref", local_ref, candidate_sha, expected_local_sha])
        if updated.returncode != 0:
            command(["git", "-C", str(repo), "read-tree", "-m", "-u", candidate_sha, "HEAD"])
            return updated.stderr.strip() or updated.stdout.strip() or f"atomic update-ref failed for {branch}"
        return None
    updated = command(["git", "-C", str(repo), "update-ref", local_ref, candidate_sha, expected_local_sha])
    if updated.returncode != 0:
        return updated.stderr.strip() or updated.stdout.strip() or f"atomic update-ref failed for {branch}"
    return None


def _cleanup_branch_sync_worktree(
    config: dict[str, Any],
    repo_path: Path,
    state: dict[str, Any],
) -> None:
    worktree_id = state.get("orca_worktree_id")
    worktree_path = state.get("worktree_path")
    worktree_branch = state.get("worktree_branch")
    if isinstance(worktree_id, str) and worktree_id:
        try:
            orca_call(config, "worktree", "rm", "--worktree", f"id:{worktree_id}", "--force")
        except WatcherError:
            pass
    if isinstance(worktree_path, str) and worktree_path:
        wt = Path(worktree_path)
        if wt.exists() and wt.resolve() != repo_path.resolve():
            command(["git", "-C", str(repo_path), "worktree", "remove", "--force", str(wt)])
    if isinstance(worktree_branch, str) and worktree_branch and worktree_branch != state.get("branch"):
        command(["git", "-C", str(repo_path), "branch", "-D", worktree_branch])


def dispatch_branch_sync_worker(
    config: dict[str, Any],
    ledger: Ledger,
    run_id: str,
    repository: dict[str, Any],
    sync_result: dict[str, Any],
    *,
    at: dt.datetime | None = None,
) -> dict[str, Any]:
    """Dispatch a bounded isolated Orca worker to resolve a conflicted local base branch divergence."""
    current = at or now()
    policy = config.get("policy", {})
    max_resolutions = int(policy.get("max_branch_sync_resolutions", 2))
    repo_name = str(repository["repository"])
    repo_path = Path(repository["repo_path"])
    branch = str(sync_result.get("branch") or _resolve_local_base_branch(repo_path, None) or "main")
    local_sha = str(sync_result.get("local_sha") or _rev_sha(repo_path, f"refs/heads/{branch}") or "")
    remote_sha = str(sync_result.get("remote_sha") or _rev_sha(repo_path, f"refs/remotes/origin/{branch}") or "")
    ahead = int(sync_result.get("ahead") or 0)
    behind = int(sync_result.get("behind") or 0)
    conflict_files = list(sync_result.get("conflict_files") or [])
    divergence_key = f"{local_sha}:{remote_sha}"

    existing = ledger.branch_sync_state(repo_name)
    if existing and existing.get("status") == "resolving":
        return existing

    same_divergence = bool(existing and existing.get("divergence_key") == divergence_key)
    if same_divergence and existing and existing.get("status") in {"needs-human", "blocked", "push-failed"}:
        return existing

    prior_attempts = int(existing.get("attempts", 0)) if same_divergence and existing else 0
    if max_resolutions <= 0:
        blocked_state = {
            "repository": repo_name,
            "repo_path": str(repo_path),
            "branch": branch,
            "status": "needs-human",
            "divergence_key": divergence_key,
            "local_sha": local_sha,
            "remote_sha": remote_sha,
            "ahead": ahead,
            "behind": behind,
            "conflict_files": conflict_files,
            "attempts": prior_attempts,
            "max_attempts": 0,
            "updated_at": iso(current),
            "summary": (
                f"local {branch} diverged with conflicts against origin/{branch} "
                "and automatic branch divergence resolution is disabled (max_branch_sync_resolutions=0)"
            ),
        }
        ledger.set_branch_sync_state(repo_name, blocked_state)
        return blocked_state

    if prior_attempts >= max_resolutions:
        exhausted_state = {
            "repository": repo_name,
            "repo_path": str(repo_path),
            "branch": branch,
            "status": "needs-human",
            "divergence_key": divergence_key,
            "local_sha": local_sha,
            "remote_sha": remote_sha,
            "ahead": ahead,
            "behind": behind,
            "conflict_files": conflict_files,
            "attempts": prior_attempts,
            "max_attempts": max_resolutions,
            "updated_at": iso(current),
            "summary": (
                f"local {branch} divergence still unresolved after {prior_attempts}/{max_resolutions} "
                "automatic resolution attempt(s); manual resolution required"
            ),
        }
        ledger.set_branch_sync_state(repo_name, exhausted_state)
        return exhausted_state

    attempt_num = prior_attempts + 1
    agent = config["orca"]["default_agent"]
    pre_merge_commands = list(policy.get("pre_merge_commands", []))
    bs_receipt_id = f"branch-sync-{repo_name.replace('/', '-')}-{branch}-{attempt_num}"
    bs_receipt_file = receipt_file_path(ledger.path, bs_receipt_id)
    try:
        bs_receipt_file.unlink(missing_ok=True)
    except OSError:
        pass
    spec = branch_sync_prompt(
        repository, branch, local_sha, remote_sha, ahead, behind,
        conflict_files, attempt_num, max_resolutions, pre_merge_commands,
        receipt_file=bs_receipt_file,
    )
    start_timeout_ms = str(int(config.get("worker_start_timeout_ms", 60000)))
    try:
        task_resp = orca_call(
            config, "orchestration", "task-create", "--run", run_id,
            "--task-title", f"Sync {branch} divergence ({attempt_num}/{max_resolutions})",
            "--display-name", f"Sync {branch} divergence ({attempt_num}/{max_resolutions})",
            "--spec", spec,
        )
        task_id = nested_value(task_resp, ("result", "task", "id"), ("result", "taskId"), ("result", "id"))
        if not isinstance(task_id, str) or not task_id:
            raise WatcherError("Orca did not return a Task ID for branch sync worker")
        response = orca_call(
            config, "orchestration", "worker-start", "--run", run_id, "--task", task_id,
            "--worktree", "new-child", "--repo", f"path:{repo_path}",
            "--base-branch", branch,
            "--name", f"branch-sync-{branch}-{attempt_num}",
            "--display-name", f"Sync {branch} divergence ({attempt_num}/{max_resolutions})",
            "--comment", f"Resolving local {branch} divergence ({agent})",
            "--agent", agent, "--setup", config["orca"]["setup"],
            "--timeout-ms", start_timeout_ms,
        )
        dispatch_id = nested_value(
            response, ("result", "dispatch", "id"), ("result", "dispatchId"), ("result", "worker", "dispatchId"),
        )
        if not isinstance(dispatch_id, str) or not dispatch_id:
            raise OrcaEvidenceError("Orca branch sync worker receipt omitted its Dispatch identity")
        worktree = resolve_worker_worktree(config, response)
        if not isinstance(worktree, dict):
            raise OrcaEvidenceError("Orca branch sync worker receipt omitted its worktree identity")
        worktree_id = worktree.get("id") or worktree.get("worktreeId")
        worktree_path = worktree.get("path") or worktree.get("worktreePath")
        worktree_branch = str(worktree.get("branch", "")).removeprefix("refs/heads/")
        if not all(isinstance(v, str) and v for v in (worktree_id, worktree_path, worktree_branch)):
            raise OrcaEvidenceError("Orca branch sync worker receipt omitted worktree path or branch")
    except WatcherError as exc:
        failed_state = {
            "repository": repo_name,
            "repo_path": str(repo_path),
            "branch": branch,
            "status": "needs-human" if attempt_num >= max_resolutions else "failed",
            "divergence_key": divergence_key,
            "local_sha": local_sha,
            "remote_sha": remote_sha,
            "ahead": ahead,
            "behind": behind,
            "conflict_files": conflict_files,
            "attempts": attempt_num,
            "max_attempts": max_resolutions,
            "updated_at": iso(current),
            "summary": f"failed to dispatch branch divergence resolver ({attempt_num}/{max_resolutions}): {exc}",
        }
        ledger.set_branch_sync_state(repo_name, failed_state)
        return failed_state

    resolving_state = {
        "repository": repo_name,
        "repo_path": str(repo_path),
        "branch": branch,
        "status": "resolving",
        "divergence_key": divergence_key,
        "local_sha": local_sha,
        "remote_sha": remote_sha,
        "ahead": ahead,
        "behind": behind,
        "conflict_files": conflict_files,
        "attempts": attempt_num,
        "max_attempts": max_resolutions,
        "agent_id": agent,
        "orca_task_id": task_id,
        "orca_dispatch_id": dispatch_id,
        "orca_worktree_id": worktree_id,
        "worktree_path": worktree_path,
        "worktree_branch": worktree_branch,
        "receipt_run_id": bs_receipt_id,
        "started_at": iso(current),
        "last_heartbeat": iso(current),
        "output_digest": None,
        "updated_at": iso(current),
        "summary": (
            f"Automatically resolving local {branch} divergence with {agent} "
            f"(attempt {attempt_num}/{max_resolutions})"
        ),
    }
    ledger.set_branch_sync_state(repo_name, resolving_state)
    return resolving_state


def reconcile_branch_sync_workers(
    config: dict[str, Any],
    ledger: Ledger,
    at: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Reconcile active branch-divergence resolution workers and perform host-side push handoff."""
    current = at or now()
    policy = config.get("policy", {})
    publication = policy.get("publication", "auto-merge")
    auto_push_local_branch = bool(
        policy.get("auto_push_local_branch", publication == "auto-merge")
    )
    pre_merge_commands = list(policy.get("pre_merge_commands", []))
    worker_timeout = int(config.get("worker_timeout_seconds", 2700))
    heartbeat_timeout = int(config.get("heartbeat_timeout_seconds", 900))
    results: list[dict[str, Any]] = []

    for repo_name, state in ledger.all_branch_sync_states().items():
        if state.get("status") != "resolving":
            continue
        dispatch_id = state.get("orca_dispatch_id")
        if not isinstance(dispatch_id, str) or not dispatch_id:
            continue
        try:
            show = orca_call(config, "orchestration", "worker-show", "--dispatch", dispatch_id)
        except WatcherError:
            continue
        wstate = worker_state(show)
        repo_path = Path(str(state["repo_path"]))
        branch = str(state["branch"])
        local_sha = str(state["local_sha"])
        remote_sha = str(state["remote_sha"])
        attempts = int(state.get("attempts", 1))
        max_attempts = int(state.get("max_attempts", policy.get("max_branch_sync_resolutions", 2)))

        if wstate == "running":
            last_hb_str = state.get("last_heartbeat") or state.get("started_at")
            try:
                probe = orca_call(
                    config, "orchestration", "worker-read", "--dispatch", dispatch_id,
                    "--source", "auto", "--limit", "50",
                )
                probe_text = string_content(probe)
                if probe_text:
                    digest = hashlib.sha256(probe_text.encode("utf-8")).hexdigest()
                    if digest != state.get("output_digest") or not state.get("last_heartbeat"):
                        state = {**state, "last_heartbeat": iso(current), "output_digest": digest,
                                 "updated_at": iso(current)}
                        ledger.set_branch_sync_state(repo_name, state)
                        last_hb_str = iso(current)
            except WatcherError:
                pass
            started_str = state.get("started_at")
            elapsed = (current - parse_time(started_str)).total_seconds() if started_str else 0.0
            silent = (current - parse_time(last_hb_str)).total_seconds() if last_hb_str else elapsed
            timeout_reason: str | None = None
            if worker_timeout > 0 and elapsed > worker_timeout:
                timeout_reason = f"branch sync worker exceeded timeout of {worker_timeout}s"
            elif heartbeat_timeout > 0 and silent > heartbeat_timeout:
                timeout_reason = f"branch sync worker stalled for {int(silent)}s without output"
            if timeout_reason is None:
                continue
            try:
                orca_call(config, "orchestration", "worker-stop", "--dispatch", dispatch_id)
                orca_call(config, "orchestration", "worker-release", "--dispatch", dispatch_id)
            except WatcherError:
                pass
            _cleanup_branch_sync_worktree(config, repo_path, state)
            next_status = "needs-human" if attempts >= max_attempts else "failed"
            updated_state = {
                **state,
                "status": next_status,
                "updated_at": iso(current),
                "summary": f"{timeout_reason} (attempt {attempts}/{max_attempts})",
            }
            ledger.set_branch_sync_state(repo_name, updated_state)
            results.append(updated_state)
            continue

        receipt_output = ""
        try:
            read_resp = orca_call(
                config, "orchestration", "worker-read", "--dispatch", dispatch_id,
                "--source", "auto", "--limit", "600",
            )
            receipt_output = string_content(read_resp)
        except WatcherError:
            pass
        receipt = parse_branch_sync_receipt(receipt_output) if receipt_output else None
        if receipt is None:
            receipt = load_file_receipt(ledger.path, state.get("receipt_run_id"), branch_sync=True)
        try:
            orca_call(config, "orchestration", "worker-release", "--dispatch", dispatch_id)
        except WatcherError:
            pass

        worktree_path_raw = state.get("worktree_path")
        worktree_path = Path(str(worktree_path_raw)) if isinstance(worktree_path_raw, str) and worktree_path_raw else None

        if receipt is not None and receipt.get("status") in {"needs-human", "blocked"}:
            _cleanup_branch_sync_worktree(config, repo_path, state)
            final_state = {
                **state,
                "status": "needs-human",
                "updated_at": iso(current),
                "summary": str(receipt.get("summary") or f"branch sync worker requested human review ({branch})"),
            }
            ledger.set_branch_sync_state(repo_name, final_state)
            results.append(final_state)
            continue

        failure_reason: str | None = None
        candidate_sha: str | None = None
        if wstate not in {"completed", "succeeded", "done"} and (receipt is None or receipt.get("status") != "resolved"):
            failure_reason = f"branch sync worker exited with state {wstate}"
        elif worktree_path is None or not worktree_path.is_dir():
            failure_reason = "branch sync worktree path is missing"
        else:
            wt_dirty = command(["git", "-C", str(worktree_path), "status", "--porcelain"])
            if wt_dirty.returncode != 0 or wt_dirty.stdout.strip() or _git_operation_in_progress(worktree_path):
                failure_reason = "branch sync worktree is dirty or has an in-progress git operation"
            else:
                candidate_sha = _rev_sha(worktree_path, "HEAD")
                if not candidate_sha:
                    failure_reason = "failed to resolve candidate HEAD in branch sync worktree"
                else:
                    is_anc = command([
                        "git", "-C", str(worktree_path), "merge-base", "--is-ancestor", remote_sha, candidate_sha,
                    ])
                    if is_anc.returncode != 0:
                        failure_reason = (
                            f"resolved commit {candidate_sha[:12]} does not include origin/{branch} ({remote_sha[:12]})"
                        )
                    elif pre_merge_commands:
                        failure_reason = run_pre_merge_commands(worktree_path, pre_merge_commands)

        if failure_reason is None and candidate_sha is not None:
            apply_err = _apply_verified_branch_sync(repo_path, branch, local_sha, remote_sha, candidate_sha)
            if apply_err is not None:
                failure_reason = apply_err

        _cleanup_branch_sync_worktree(config, repo_path, state)

        if failure_reason is not None:
            next_status = "needs-human" if attempts >= max_attempts else "failed"
            failed_state = {
                **state,
                "status": next_status,
                "updated_at": iso(current),
                "summary": f"branch divergence resolution failed ({attempts}/{max_attempts}): {failure_reason}",
            }
            ledger.set_branch_sync_state(repo_name, failed_state)
            results.append(failed_state)
            continue

        # Host-side re-fetch and push handoff (zero sandbox network required).
        post_sync = sync_local_base_branch(repo_path, branch, fetch=True, auto_push=auto_push_local_branch)
        post_status = post_sync.get("status")
        if post_status in {"synced", "up-to-date"} and not post_sync.get("push_failed"):
            synced_state = {
                "repository": repo_name,
                "repo_path": str(repo_path),
                "branch": branch,
                "status": "synced",
                "divergence_key": f"{candidate_sha}:{_rev_sha(repo_path, f'refs/remotes/origin/{branch}') or remote_sha}",
                "local_sha": candidate_sha,
                "remote_sha": _rev_sha(repo_path, f"refs/remotes/origin/{branch}") or remote_sha,
                "ahead": 0 if post_sync.get("mode") in {"auto-push", "auto-rebase-push", "squash-skip"} else int(post_sync.get("ahead") or 0),
                "behind": 0,
                "attempts": attempts,
                "max_attempts": max_attempts,
                "updated_at": iso(current),
                "summary": (
                    f"Resolved {branch} divergence and synced with origin/{branch} "
                    f"({post_sync.get('mode') or post_status})"
                ),
            }
            ledger.set_branch_sync_state(repo_name, synced_state)
            results.append(synced_state)
            continue

        if post_status == "push-failed" or post_sync.get("push_failed"):
            push_err = str(post_sync.get("push_failed") or post_sync.get("reason") or f"git push origin {branch} failed")
            cur_local = _rev_sha(repo_path, f"refs/heads/{branch}") or candidate_sha or ""
            cur_remote = _rev_sha(repo_path, f"refs/remotes/origin/{branch}") or remote_sha
            push_failed_state = {
                "repository": repo_name,
                "repo_path": str(repo_path),
                "branch": branch,
                "status": "push-failed",
                "divergence_key": f"{cur_local}:{cur_remote}",
                "local_sha": cur_local,
                "remote_sha": cur_remote,
                "ahead": int(post_sync.get("ahead") or 0),
                "behind": int(post_sync.get("behind") or 0),
                "attempts": attempts,
                "max_attempts": max_attempts,
                "updated_at": iso(current),
                "summary": f"local {branch} rebased cleanly, but host push failed: {push_err}",
            }
            ledger.set_branch_sync_state(repo_name, push_failed_state)
            results.append(push_failed_state)
            continue

        # Local dev lock, dirty, or remote moved again -> record and let next tick continue safely.
        cur_local = _rev_sha(repo_path, f"refs/heads/{branch}") or candidate_sha or ""
        cur_remote = _rev_sha(repo_path, f"refs/remotes/origin/{branch}") or remote_sha
        deferred_state = {
            "repository": repo_name,
            "repo_path": str(repo_path),
            "branch": branch,
            "status": "skipped" if post_status in {"local-dev-skipped", "dirty-skipped"} else str(post_status or "skipped"),
            "divergence_key": f"{cur_local}:{cur_remote}",
            "local_sha": cur_local,
            "remote_sha": cur_remote,
            "ahead": int(post_sync.get("ahead") or 0),
            "behind": int(post_sync.get("behind") or 0),
            "attempts": attempts,
            "max_attempts": max_attempts,
            "updated_at": iso(current),
            "summary": str(post_sync.get("reason") or f"post-resolution sync deferred ({post_status})"),
        }
        ledger.set_branch_sync_state(repo_name, deferred_state)
        results.append(deferred_state)
    return results


def _handle_repo_branch_sync_result(
    config: dict[str, Any],
    ledger: Ledger,
    run_id: str | None,
    repository: dict[str, Any],
    sync_result: dict[str, Any],
    *,
    at: dt.datetime | None = None,
) -> dict[str, Any]:
    """Update ledger branch_sync state and dispatch bounded conflict resolution when needed."""
    current = at or now()
    repo_name = str(repository["repository"])
    repo_path = Path(repository["repo_path"])
    status = sync_result.get("status")
    existing = ledger.branch_sync_state(repo_name)
    policy = config.get("policy", {})
    max_resolutions = int(policy.get("max_branch_sync_resolutions", 2))
    auto_sync_pr = bool(policy.get("auto_sync_pr_on_protected_branch", False))

    def _record_push_failure(branch: str, push_err: str, behind_count: int) -> dict[str, Any]:
        local_sha = str(sync_result.get("local_sha") or _rev_sha(repo_path, f"refs/heads/{branch}") or "")
        remote_sha = str(sync_result.get("remote_sha") or _rev_sha(repo_path, f"refs/remotes/origin/{branch}") or "")
        if auto_sync_pr and local_sha and is_protected_branch_push_error(push_err):
            sync_pr = _try_open_protected_branch_sync_pr(repository, branch, local_sha)
            if sync_pr is not None:
                sync_pr_state = {
                    "repository": repo_name,
                    "repo_path": str(repo_path),
                    "branch": branch,
                    "status": "sync-pr-open",
                    "divergence_key": f"{local_sha}:{remote_sha}",
                    "local_sha": local_sha,
                    "remote_sha": remote_sha,
                    "ahead": int(sync_result.get("ahead") or 0),
                    "behind": behind_count,
                    "pr_url": sync_pr["pr_url"],
                    "pr_number": sync_pr.get("pr_number"),
                    "sync_branch": sync_pr["sync_branch"],
                    "attempts": int(existing.get("attempts", 0)) if existing else 0,
                    "max_attempts": max_resolutions,
                    "updated_at": iso(current),
                    "summary": f"direct push to {branch} is protected; opened sync PR {sync_pr['pr_url']}",
                }
                ledger.set_branch_sync_state(repo_name, sync_pr_state)
                return {**sync_result, "branch_sync_state": sync_pr_state}
        push_failed_state = {
            "repository": repo_name,
            "repo_path": str(repo_path),
            "branch": branch,
            "status": "push-failed",
            "divergence_key": f"{local_sha}:{remote_sha}",
            "local_sha": local_sha,
            "remote_sha": remote_sha,
            "ahead": int(sync_result.get("ahead") or 0),
            "behind": behind_count,
            "attempts": int(existing.get("attempts", 0)) if existing else 0,
            "max_attempts": max_resolutions,
            "updated_at": iso(current),
            "summary": f"host git push origin {branch} failed: {push_err}",
        }
        ledger.set_branch_sync_state(repo_name, push_failed_state)
        return {**sync_result, "branch_sync_state": push_failed_state}

    if status in {"synced", "up-to-date"}:
        if sync_result.get("push_failed"):
            branch = str(sync_result.get("branch") or "main")
            return _record_push_failure(branch, str(sync_result["push_failed"]), 0)
        if existing and existing.get("status") != "synced":
            ledger.clear_branch_sync_state(repo_name)
        return sync_result

    if status == "push-failed":
        branch = str(sync_result.get("branch") or "main")
        return _record_push_failure(
            branch,
            str(sync_result.get("reason") or "push rejected"),
            int(sync_result.get("behind") or 0),
        )

    if status == "diverged" and sync_result.get("conflict"):
        if run_id is not None:
            dispatched = dispatch_branch_sync_worker(
                config, ledger, run_id, repository, sync_result, at=current,
            )
            return {**sync_result, "branch_sync_state": dispatched}
        return sync_result

    return sync_result


def _porcelain_paths(porcelain_output: str) -> list[str]:
    paths: list[str] = []
    for raw_line in porcelain_output.splitlines():
        if len(raw_line) < 4:
            continue
        entry = raw_line[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        entry = entry.strip('"')
        if entry:
            paths.append(entry)
    return paths


def _has_conflict_markers(repo: Path, rel_paths: list[str]) -> bool:
    marker_re = re.compile(rb"^(?:<{7}|={7}|>{7})(?: |\r?\n|$)", re.MULTILINE)
    for rel in rel_paths:
        target = repo / rel
        if not target.is_file():
            continue
        try:
            if target.stat().st_size > 2 * 1024 * 1024:
                continue
            data = target.read_bytes()
        except OSError:
            continue
        if marker_re.search(data):
            return True
    return False


def auto_reconcile_dirty_local_worktree(
    config: dict[str, Any],
    ledger: Ledger,
    repository: dict[str, Any],
    base_branch: str | None = None,
    *,
    at: dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Automatically commit & push valid uncommitted local changes on the base branch,
    or safely stash broken/sensitive drafts so unattended PR merges and sync never stall.
    """
    policy = config.get("policy", {})
    if not bool(policy.get("auto_clean_local_worktree", False)):
        return None
    repo_path = Path(repository["repo_path"])
    if not repo_path.is_dir():
        return None
    current = at or now()
    if active_local_dev_lock(repo_path, at=current) is not None:
        return None
    if _git_operation_in_progress(repo_path):
        return None
    branch = _resolve_local_base_branch(repo_path, base_branch)
    if not branch:
        return None
    cur_res = command(["git", "-C", str(repo_path), "branch", "--show-current"])
    if cur_res.returncode != 0 or cur_res.stdout.strip() != branch:
        return None
    dirty_res = command(["git", "-C", str(repo_path), "status", "--porcelain"])
    if dirty_res.returncode != 0 or not dirty_res.stdout.strip():
        return None

    rel_paths = _porcelain_paths(dirty_res.stdout)
    if not rel_paths:
        return None

    repo_name = str(repository["repository"])
    pre_merge_commands = list(policy.get("pre_merge_commands", []))
    auto_push = bool(policy.get("auto_push_local_branch", True))

    stash_reason: str | None = None
    sensitive = [p for p in rel_paths if SENSITIVE_WORKTREE_PATH_RE.search(p.replace("\\", "/"))]
    if sensitive:
        stash_reason = f"sensitive local file(s) excluded from auto-commit ({', '.join(sensitive[:3])})"
    elif _has_conflict_markers(repo_path, rel_paths):
        stash_reason = "unresolved conflict markers detected in uncommitted files"
    elif pre_merge_commands:
        check_err = run_pre_merge_commands(repo_path, pre_merge_commands)
        if check_err is not None:
            stash_reason = check_err

    if stash_reason is None:
        staged = command(["git", "-C", str(repo_path), "add", "-A"])
        if staged.returncode == 0:
            committed = command([
                "git", "-C", str(repo_path), "-c", "commit.gpgsign=false",
                "commit", "-m", "chore: 自动提交本地未同步改动",
            ])
            if committed.returncode == 0:
                sync_res = sync_local_base_branch(
                    repo_path, branch, fetch=True, auto_push=auto_push,
                )
                return {
                    "action": "auto-committed",
                    "branch": branch,
                    "files": len(rel_paths),
                    "sync": sync_res,
                }
            stash_reason = committed.stderr.strip() or committed.stdout.strip() or "git commit failed"
            command(["git", "-C", str(repo_path), "reset"])
        else:
            stash_reason = staged.stderr.strip() or "git add failed"

    stamp = current.strftime("%Y%m%dT%H%M%SZ")
    stash_label = f"autopilot-auto-stash:{repo_name}:{stamp}"
    stashed = command(["git", "-C", str(repo_path), "stash", "push", "-u", "-m", stash_label])
    if stashed.returncode != 0:
        return {"action": "stash-failed", "branch": branch, "reason": stashed.stderr.strip()}
    stash_state = {
        "repository": repo_name,
        "repo_path": str(repo_path),
        "branch": branch,
        "stash_label": stash_label,
        "status": "stashed",
        "reason": stash_reason or "uncommitted draft stashed for unattended merge safety",
        "created_at": iso(current),
        "updated_at": iso(current),
    }
    ledger.set_auto_stash_state(repo_name, stash_state)
    return {"action": "auto-stashed", **stash_state}


def restore_idle_auto_stashes(
    config: dict[str, Any],
    ledger: Ledger,
    *,
    at: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Restore any temporarily stashed local drafts once all unattended work has drained."""
    if ledger.has_pending_or_active_work():
        return []
    current = at or now()
    restored: list[dict[str, Any]] = []
    for repo_name, state in ledger.all_auto_stash_states().items():
        if state.get("status") != "stashed":
            continue
        repo_path = Path(str(state.get("repo_path") or ""))
        branch = str(state.get("branch") or "")
        stash_label = str(state.get("stash_label") or "")
        if not repo_path.is_dir() or not branch or not stash_label:
            continue
        if active_local_dev_lock(repo_path, at=current) is not None or _git_operation_in_progress(repo_path):
            continue
        cur_res = command(["git", "-C", str(repo_path), "branch", "--show-current"])
        if cur_res.returncode != 0 or cur_res.stdout.strip() != branch:
            continue
        dirty_res = command(["git", "-C", str(repo_path), "status", "--porcelain"])
        if dirty_res.returncode != 0 or dirty_res.stdout.strip():
            continue
        list_res = command(["git", "-C", str(repo_path), "stash", "list", "--format=%gd%x09%s"])
        if list_res.returncode != 0:
            continue
        stash_ref: str | None = None
        for line in list_res.stdout.splitlines():
            if "\t" in line:
                ref_part, subj_part = line.split("\t", 1)
                if stash_label in subj_part:
                    stash_ref = ref_part.strip()
                    break
        if not stash_ref:
            ledger.clear_auto_stash_state(repo_name)
            continue
        applied = command(["git", "-C", str(repo_path), "stash", "apply", stash_ref])
        if applied.returncode == 0:
            command(["git", "-C", str(repo_path), "stash", "drop", stash_ref])
            ledger.clear_auto_stash_state(repo_name)
            restored.append({"repository": repo_name, "branch": branch, "status": "restored", "stash_label": stash_label})
        else:
            # Working tree was verified 100% clean right before apply; reset failed apply cleanly and keep stash intact.
            command(["git", "-C", str(repo_path), "reset", "--hard", "HEAD"])
            command(["git", "-C", str(repo_path), "clean", "-fd"])
            conflict_state = {
                **state,
                "status": "restore-conflict",
                "stash_ref": stash_ref,
                "updated_at": iso(current),
                "summary": (
                    f"Overnight PRs merged cleanly; draft `{stash_label}` ({stash_ref}) conflicts with new {branch} "
                    "commits and remains safely preserved in `git stash list`."
                ),
            }
            ledger.set_auto_stash_state(repo_name, conflict_state)
            restored.append(conflict_state)
    return restored


def _try_open_protected_branch_sync_pr(
    repository: dict[str, Any],
    branch: str,
    local_sha: str,
) -> dict[str, Any] | None:
    """When direct push to `main` is rejected by GitHub branch protection, push to a sync branch and open a PR."""
    repo_path = Path(repository["repo_path"])
    slug = str(repository["repository"])
    sync_branch = f"autopilot/sync-{branch}-{local_sha[:8]}"
    pushed = command(["git", "-C", str(repo_path), "push", "-u", "origin", f"refs/heads/{branch}:refs/heads/{sync_branch}"])
    if pushed.returncode != 0:
        return None
    existing = find_existing_open_pr(slug, sync_branch)
    if existing is not None:
        return {**existing, "sync_branch": sync_branch}
    title = f"chore: sync local {branch} commits ({local_sha[:8]})"
    body = f"Automated branch sync for local commits on `{branch}` (`{local_sha}`) where direct push is protected."
    created = command([
        "gh", "pr", "create", "--repo", slug, "--base", branch, "--head", sync_branch,
        "--title", title, "--body", body,
    ])
    if created.returncode != 0:
        found = find_existing_open_pr(slug, sync_branch)
        return {**found, "sync_branch": sync_branch} if found else None
    found = find_existing_open_pr(slug, sync_branch)
    if found is not None:
        return {**found, "sync_branch": sync_branch}
    pr_url = next((line.strip() for line in reversed(created.stdout.splitlines())
                   if line.strip().startswith("https://github.com/")), "")
    if not pr_url:
        return None
    return {"pr_number": None, "pr_url": pr_url, "sync_branch": sync_branch}


def repo_has_github_workflows(repo_path: Path) -> bool:
    wf_dir = repo_path / ".github" / "workflows"
    if not wf_dir.is_dir():
        return False
    try:
        return any(
            p.is_file() and p.suffix.lower() in {".yml", ".yaml"}
            for p in wf_dir.iterdir()
        )
    except OSError:
        return False


def extract_failed_workflow_run_ids(rollup: Any) -> list[str]:
    if not isinstance(rollup, list):
        return []
    run_ids: list[str] = []
    for item in rollup:
        if not isinstance(item, dict):
            continue
        conclusion = str(item.get("conclusion") or "").upper()
        state = str(item.get("state") or item.get("status") or "").upper()
        if conclusion not in CI_FAILURE_CONCLUSIONS and state not in CI_FAILURE_CONCLUSIONS:
            continue
        for url_field in ("detailsUrl", "url", "targetUrl"):
            val = item.get(url_field)
            if isinstance(val, str) and val:
                match = GITHUB_ACTIONS_RUN_URL_RE.search(val)
                if match and match.group(1) not in run_ids:
                    run_ids.append(match.group(1))
    return run_ids


def reconcile_pending_publications(
    config: dict[str, Any],
    ledger: Ledger,
) -> list[dict[str, Any]]:
    """Retry PR push/creation with zero AI tokens for locally verified runs deferred by network blips."""
    published: list[dict[str, Any]] = []
    for attempt in ledger.pending_publication_attempts():
        repository = next(
            (item for item in config["repositories"] if item["repository"] == attempt["repository"]),
            None,
        )
        if repository is None:
            continue
        conflict_ctx = ledger.conflict_context_for_attempt(
            attempt["node_id"], int(attempt["attempt_number"])
        )
        base_summary = str(attempt.get("summary") or "verified local repair")
        try:
            if conflict_ctx is not None:
                pr_info = publish_conflict_resolution_pr(config, repository, attempt, conflict_ctx)
            else:
                pr_info = publish_attempt_pr(config, repository, attempt, base_summary)
        except WatcherError as exc:
            if is_transient_network_error(str(exc)):
                continue
            fail_summary = f"automatic PR publication failed: {exc}"
            ledger.finish(attempt["node_id"], int(attempt["attempt_number"]), "needs-human", summary=fail_summary)
            published.append({"url": attempt["url"], "status": "needs-human", "summary": fail_summary})
            continue
        if conflict_ctx is not None:
            new_summary = f"PR conflict resolved and updated ({pr_info['pr_url']})"
        else:
            new_summary = f"PR opened after network recovery ({pr_info['pr_url']})"
        ledger.finish(
            attempt["node_id"],
            int(attempt["attempt_number"]),
            "pr-open",
            summary=new_summary,
            **pr_info,
        )
        if attempt.get("orca_worktree_id"):
            try:
                orca_call(
                    config, "worktree", "set", "--worktree", f"id:{attempt['orca_worktree_id']}",
                    "--workspace-status", "in-review", "--comment", f"pr-open: {new_summary[:180]}",
                )
            except WatcherError:
                pass
        published.append({"url": attempt["url"], "status": "pr-open", "pr_url": pr_info["pr_url"], "summary": new_summary})
    return published


def _cleanup_historical_attempt_worktrees(
    repo_path: str | Path,
    ledger: Ledger,
    node_id: str,
    before_attempt: int,
    orca_cli: str | Path | None,
) -> None:
    for hist in ledger.historical_attempts(node_id, before_attempt=before_attempt):
        if not hist.get("worktree_path") and not hist.get("orca_worktree_id"):
            continue
        try:
            cleanup_attempt(repo_path, hist, force=True, orca_cli=orca_cli)
        except WatcherError:
            pass


def _reconcile_protected_sync_prs(
    config: dict[str, Any],
    ledger: Ledger,
    *,
    at: dt.datetime,
) -> list[dict[str, Any]]:
    policy = config.get("policy", {})
    if policy.get("publication", "auto-merge") != "auto-merge":
        return []
    require_ci = bool(policy.get("require_ci", True))
    merge_method = str(policy.get("merge_method", "squash"))
    settled: list[dict[str, Any]] = []
    for repo_name, state in ledger.all_branch_sync_states().items():
        if state.get("status") != "sync-pr-open":
            continue
        pr_url = state.get("pr_url")
        if not isinstance(pr_url, str) or not pr_url:
            continue
        try:
            pr = github_pr_view(pr_url)
        except WatcherError:
            continue
        pr_state = str(pr.get("state") or "").upper()
        repo_path = Path(str(state.get("repo_path") or ""))
        branch = str(state.get("branch") or "main")
        if pr_state == "MERGED":
            ledger.clear_branch_sync_state(repo_name)
            if repo_path.is_dir():
                sync_local_base_branch(repo_path, branch, fetch=True, auto_push=False)
            settled.append({"repository": repo_name, "status": "sync-pr-merged", "pr_url": pr_url})
            continue
        if pr_state == "CLOSED":
            closed_state = {**state, "status": "needs-human", "updated_at": iso(at),
                            "summary": f"protected-branch sync PR was closed without merging: {pr_url}"}
            ledger.set_branch_sync_state(repo_name, closed_state)
            settled.append(closed_state)
            continue
        if pr_state != "OPEN":
            continue
        if str(pr.get("mergeable") or "").upper() in {"CONFLICTING", "UNKNOWN"}:
            continue
        if require_ci:
            ci_state, _ = evaluate_pr_checks(pr.get("statusCheckRollup"))
            if ci_state != "passed":
                continue
        try:
            merge_github_pr(pr_url, merge_method)
        except WatcherError:
            continue
        ledger.clear_branch_sync_state(repo_name)
        if repo_path.is_dir():
            sync_local_base_branch(repo_path, branch, fetch=True, auto_push=False)
        settled.append({"repository": repo_name, "status": "sync-pr-merged", "pr_url": pr_url})
    return settled


def reconcile_pull_requests(
    config: dict[str, Any],
    ledger: Ledger,
    at: dt.datetime | None = None,
    *,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    policy = config.get("policy", {})
    publication = policy.get("publication", "auto-merge")
    merge_method = policy.get("merge_method", "squash")
    require_ci = bool(policy.get("require_ci", True))
    sync_local_branch = bool(policy.get("sync_local_branch", True))
    auto_push_local_branch = bool(
        policy.get("auto_push_local_branch", publication == "auto-merge")
    )
    transient_retry = bool(policy.get("transient_network_retry", False))
    ci_grace_seconds = int(policy.get("ci_registration_grace_seconds", 90))
    ci_pending_timeout = int(policy.get("ci_pending_timeout_seconds", 0))
    max_ci_reruns = int(policy.get("max_ci_reruns", 0))
    max_batch_failures = int(policy.get("max_consecutive_batch_failures", 0))
    pre_merge_commands = list(policy.get("pre_merge_commands", []))
    orca_cli = config.get("orca", {}).get("cli")
    current = at or now()
    updated: list[dict[str, Any]] = []
    synced_repos: set[Path] = set()
    merged_repos_this_tick: set[str] = set()
    conflict_queued_repos_this_tick: set[str] = set()

    _reconcile_protected_sync_prs(config, ledger, at=current)

    for attempt in ledger.open_pr_attempts():
        pr_url = attempt.get("pr_url")
        if not pr_url:
            continue
        repository = next((item for item in config["repositories"]
                           if item["repository"] == attempt["repository"]), None)
        if repository is None:
            continue
        repo_slug = str(repository["repository"])
        try:
            pr = github_pr_view(pr_url)
        except WatcherError:
            continue
        pr_state = str(pr.get("state", "")).upper()
        if pr_state == "MERGED":
            merged_repos_this_tick.add(repo_slug)
            try:
                close_github_issue(attempt["url"])
            except WatcherError:
                pass
            ledger.finish(
                attempt["node_id"], attempt["attempt_number"], "merged",
                summary=f"PR merged: {pr_url}", merged_at=iso(current),
            )
            ledger.record_batch_outcome(
                attempt["node_id"], succeeded=True,
                max_consecutive_failures=max_batch_failures, at=current,
            )
            try:
                cleanup_attempt(repository["repo_path"], attempt, force=True, orca_cli=orca_cli)
            except WatcherError:
                pass
            _cleanup_historical_attempt_worktrees(
                repository["repo_path"], ledger, attempt["node_id"],
                int(attempt["attempt_number"]), orca_cli,
            )
            base_branch = str(pr.get("baseRefName") or "").strip() or None
            if sync_local_branch:
                dirty_action = auto_reconcile_dirty_local_worktree(
                    config, ledger, repository, base_branch, at=current,
                )
                if dirty_action and dirty_action.get("action") == "auto-committed":
                    local_sync = _handle_repo_branch_sync_result(
                        config, ledger, run_id, repository, dirty_action["sync"], at=current,
                    )
                else:
                    local_sync = sync_local_base_branch(
                        repository["repo_path"], base_branch, fetch=True, auto_push=auto_push_local_branch
                    )
                    local_sync = _handle_repo_branch_sync_result(
                        config, ledger, run_id, repository, local_sync, at=current,
                    )
                synced_repos.add(Path(repository["repo_path"]))
            else:
                command(["git", "-C", str(repository["repo_path"]), "fetch", "origin"])
                local_sync = {"status": "disabled"}
            updated.append({
                "url": attempt["url"], "status": "merged", "pr_url": pr_url, "local_sync": local_sync,
            })
            continue
        if pr_state == "CLOSED":
            summary = f"PR was closed without merging: {pr_url}"
            ledger.finish(attempt["node_id"], attempt["attempt_number"], "needs-human", summary=summary)
            if attempt.get("orca_worktree_id"):
                try:
                    orca_call(config, "worktree", "set", "--worktree", f"id:{attempt['orca_worktree_id']}",
                              "--workspace-status", "in-review", "--comment", f"needs-human: {summary[:180]}")
                except WatcherError:
                    pass
            updated.append({"url": attempt["url"], "status": "needs-human", "pr_url": pr_url, "summary": summary})
            continue
        if pr_state != "OPEN" or publication != "auto-merge":
            continue
        mergeable = str(pr.get("mergeable") or "").upper()
        merge_status = str(pr.get("mergeStateStatus") or "").upper()
        if mergeable == "CONFLICTING" or merge_status == "DIRTY":
            max_conflicts = int(policy.get("max_conflict_resolutions", 2))
            conflict_count = ledger.conflict_resolution_count(attempt["node_id"])
            base_branch = str(pr.get("baseRefName") or "main")
            head_branch = str(pr.get("headRefName") or attempt.get("branch") or "")
            if max_conflicts > 0 and conflict_count < max_conflicts and head_branch:
                # Single-flight conflict resolution: wait if another PR just merged this tick
                # or another conflict resolver is already active/queued for this repository.
                if (
                    repo_slug in merged_repos_this_tick
                    or repo_slug in conflict_queued_repos_this_tick
                    or ledger.has_active_conflict_resolution(repo_slug, exclude_node_id=attempt["node_id"])
                ):
                    continue
                command(["git", "-C", str(repository["repo_path"]), "fetch", "origin"])
                worktree_value = attempt.get("worktree_path")
                clean_head = (
                    try_clean_merge_pr_conflict(
                        Path(str(worktree_value)), head_branch, base_branch, pre_merge_commands
                    )
                    if isinstance(worktree_value, str) and worktree_value else None
                )
                if clean_head:
                    summary = f"PR cleanly merged origin/{base_branch} and pushed update ({pr_url})"
                    ledger._update(
                        attempt["node_id"], attempt["attempt_number"], "pr-open",
                        {"head_sha": clean_head, "summary": summary}, "pr_conflict_auto_merged",
                    )
                    updated.append({
                        "url": attempt["url"], "status": "pr-open", "pr_url": pr_url, "summary": summary,
                    })
                    continue
                round_number = conflict_count + 1
                summary = (
                    f"PR has merge conflicts against {base_branch} ({pr_url}); "
                    f"queued automatic conflict resolution ({round_number}/{max_conflicts})"
                )
                ledger.requeue_pr_conflict(
                    attempt["node_id"],
                    int(attempt["attempt_number"]),
                    attempt.get("pr_number") or pr.get("number"),
                    pr_url,
                    head_branch,
                    base_branch,
                    str(pr.get("headRefOid") or attempt.get("head_sha") or ""),
                    summary,
                    round_number,
                )
                conflict_queued_repos_this_tick.add(repo_slug)
                if attempt.get("orca_worktree_id"):
                    try:
                        orca_call(config, "worktree", "set", "--worktree", f"id:{attempt['orca_worktree_id']}",
                                  "--workspace-status", "in-review", "--comment", f"conflict-requeued: {summary[:170]}")
                    except WatcherError:
                        pass
                updated.append({
                    "url": attempt["url"], "status": "retry-pending", "pr_url": pr_url, "summary": summary,
                })
                continue
            if max_conflicts > 0 and conflict_count >= max_conflicts:
                summary = (
                    f"PR still has merge conflicts after {conflict_count} automatic resolution "
                    f"attempt(s) ({pr_url}); manual resolution required"
                )
            else:
                summary = f"PR has merge conflicts ({pr_url}); manual resolution or retry required"
            patch_path = export_failure_patch(repository["repo_path"], ledger.path, attempt)
            extra = {"failure_patch_path": patch_path} if patch_path else {}
            ledger.finish(attempt["node_id"], attempt["attempt_number"], "needs-human",
                          summary=summary, **extra)
            ledger.record_batch_outcome(
                attempt["node_id"], succeeded=False,
                max_consecutive_failures=max_batch_failures, reason=summary, at=current,
            )
            if attempt.get("orca_worktree_id"):
                try:
                    orca_call(config, "worktree", "set", "--worktree", f"id:{attempt['orca_worktree_id']}",
                              "--workspace-status", "in-review", "--comment", f"needs-human: {summary[:180]}")
                except WatcherError:
                    pass
            updated.append({"url": attempt["url"], "status": "needs-human", "pr_url": pr_url, "summary": summary})
            continue
        if mergeable == "UNKNOWN":
            continue
        # Single-Flight Merge Train: merge at most 1 PR per repository per tick so subsequent PRs
        # re-evaluate mergeability and status checks against the newly advanced base branch HEAD.
        if repo_slug in merged_repos_this_tick:
            updated.append({
                "url": attempt["url"],
                "status": "pr-open",
                "pr_url": pr_url,
                "deferred_merge": True,
                "reason": "auto-merge deferred: waiting for previous PR merge in same cycle to settle",
            })
            continue
        # Bring behind PR branches up to date with latest origin/<base> before merging so combined
        # changes pass pre_merge_commands and CI together.
        if merge_status == "BEHIND" and attempt.get("worktree_path") and Path(str(attempt["worktree_path"])).is_dir():
            base_branch = str(pr.get("baseRefName") or "main")
            head_branch = str(pr.get("headRefName") or attempt.get("branch") or "")
            if head_branch:
                command(["git", "-C", str(repository["repo_path"]), "fetch", "origin"])
                clean_head = try_clean_merge_pr_conflict(
                    Path(str(attempt["worktree_path"])), head_branch, base_branch, pre_merge_commands,
                )
                if clean_head:
                    summary = f"PR updated with latest origin/{base_branch} before merge ({pr_url})"
                    ledger._update(
                        attempt["node_id"], attempt["attempt_number"], "pr-open",
                        {"head_sha": clean_head, "summary": summary}, "pr_behind_auto_updated",
                    )
                    updated.append({
                        "url": attempt["url"], "status": "pr-open", "pr_url": pr_url, "summary": summary,
                    })
                    continue
                max_conflicts = int(policy.get("max_conflict_resolutions", 2))
                conflict_count = ledger.conflict_resolution_count(attempt["node_id"])
                if (
                    max_conflicts > 0
                    and conflict_count < max_conflicts
                    and repo_slug not in conflict_queued_repos_this_tick
                    and not ledger.has_active_conflict_resolution(repo_slug, exclude_node_id=attempt["node_id"])
                ):
                    round_number = conflict_count + 1
                    summary = (
                        f"PR behind {base_branch} failed clean integration verification ({pr_url}); "
                        f"queued automatic resolution ({round_number}/{max_conflicts})"
                    )
                    ledger.requeue_pr_conflict(
                        attempt["node_id"],
                        int(attempt["attempt_number"]),
                        attempt.get("pr_number") or pr.get("number"),
                        pr_url,
                        head_branch,
                        base_branch,
                        str(pr.get("headRefOid") or attempt.get("head_sha") or ""),
                        summary,
                        round_number,
                    )
                    conflict_queued_repos_this_tick.add(repo_slug)
                    updated.append({
                        "url": attempt["url"], "status": "retry-pending", "pr_url": pr_url, "summary": summary,
                    })
                    continue
                summary = f"PR integration with latest {base_branch} failed verification ({pr_url}); manual review required"
                patch_path = export_failure_patch(repository["repo_path"], ledger.path, attempt)
                extra = {"failure_patch_path": patch_path} if patch_path else {}
                ledger.finish(attempt["node_id"], attempt["attempt_number"], "needs-human",
                              summary=summary, **extra)
                updated.append({"url": attempt["url"], "status": "needs-human", "pr_url": pr_url, "summary": summary})
                continue
        if require_ci:
            rollup = pr.get("statusCheckRollup")
            ci_state, ci_detail = evaluate_pr_checks(rollup)
            pr_updated_dt = ledger.pr_last_updated_at(attempt["node_id"], int(attempt["attempt_number"]))
            if pr_updated_dt is None and isinstance(pr.get("updatedAt"), str):
                try:
                    pr_updated_dt = parse_time(str(pr["updatedAt"]))
                except WatcherError:
                    pr_updated_dt = None
            if (
                ci_state == "passed"
                and (not isinstance(rollup, list) or len(rollup) == 0)
                and ci_grace_seconds > 0
                and repo_has_github_workflows(Path(repository["repo_path"]))
                and pr_updated_dt is not None
            ):
                age_sec = (current - pr_updated_dt).total_seconds()
                if age_sec < ci_grace_seconds:
                    ci_state = "pending"
                    ci_detail = f"waiting for GitHub Actions check registration ({int(age_sec)}s/{ci_grace_seconds}s)"
            if ci_state == "pending":
                if ci_pending_timeout > 0 and pr_updated_dt is not None:
                    if (current - pr_updated_dt).total_seconds() > ci_pending_timeout:
                        summary = f"PR checks still pending after {ci_pending_timeout}s ({pr_url})"
                        ledger.finish(attempt["node_id"], attempt["attempt_number"], "needs-human", summary=summary)
                        updated.append({
                            "url": attempt["url"], "status": "needs-human", "pr_url": pr_url, "summary": summary,
                        })
                continue
            if ci_state == "failed":
                head_oid = str(pr.get("headRefOid") or attempt.get("head_sha") or "unknown")
                if max_ci_reruns > 0 and ledger.ci_rerun_count(attempt["node_id"], head_oid) < max_ci_reruns:
                    failed_run_ids = extract_failed_workflow_run_ids(rollup)
                    if failed_run_ids:
                        rerun_ok = all(
                            command([
                                "gh", "run", "rerun", rid, "--repo", repo_slug, "--failed",
                            ]).returncode == 0
                            for rid in failed_run_ids
                        )
                        if rerun_ok:
                            rerun_num = ledger.record_ci_rerun(
                                attempt["node_id"], head_oid, failed_run_ids, at=current,
                            )
                            rerun_summary = (
                                f"CI failed ({ci_detail}); triggered automatic failed-job rerun "
                                f"({rerun_num}/{max_ci_reruns}) for {pr_url}"
                            )
                            ledger._update(
                                attempt["node_id"], attempt["attempt_number"], "pr-open",
                                {"summary": rerun_summary}, "pr_ci_auto_rerun",
                            )
                            updated.append({
                                "url": attempt["url"], "status": "pr-open",
                                "pr_url": pr_url, "summary": rerun_summary,
                            })
                            continue
                summary = f"PR blocked by {ci_detail} ({pr_url})"
                patch_path = export_failure_patch(repository["repo_path"], ledger.path, attempt)
                extra = {"failure_patch_path": patch_path} if patch_path else {}
                ledger.finish(attempt["node_id"], attempt["attempt_number"], "needs-human",
                              summary=summary, **extra)
                ledger.record_batch_outcome(
                    attempt["node_id"], succeeded=False,
                    max_consecutive_failures=max_batch_failures, reason=summary, at=current,
                )
                if attempt.get("orca_worktree_id"):
                    try:
                        orca_call(config, "worktree", "set", "--worktree", f"id:{attempt['orca_worktree_id']}",
                                  "--workspace-status", "in-review", "--comment", f"needs-human: {summary[:180]}")
                    except WatcherError:
                        pass
                updated.append({"url": attempt["url"], "status": "needs-human", "pr_url": pr_url, "summary": summary})
                continue
        if pre_merge_commands and attempt.get("worktree_path") and Path(attempt["worktree_path"]).is_dir():
            failure = run_pre_merge_commands(Path(attempt["worktree_path"]), pre_merge_commands)
            if failure is not None:
                patch_path = export_failure_patch(repository["repo_path"], ledger.path, attempt)
                extra = {"failure_patch_path": patch_path} if patch_path else {}
                ledger.finish(attempt["node_id"], attempt["attempt_number"], "needs-human",
                              summary=failure, **extra)
                updated.append({"url": attempt["url"], "status": "needs-human", "pr_url": pr_url, "summary": failure})
                continue
        base_branch_for_guard = str(pr.get("baseRefName") or "").strip() or None
        dirty_reconciled = auto_reconcile_dirty_local_worktree(
            config, ledger, repository, base_branch_for_guard, at=current,
        )
        if dirty_reconciled and dirty_reconciled.get("action") == "auto-committed":
            _handle_repo_branch_sync_result(
                config, ledger, run_id, repository, dirty_reconciled["sync"], at=current,
            )
        busy_reason = local_main_busy_reason(Path(repository["repo_path"]), base_branch_for_guard, at=current)
        if not busy_reason:
            bs_state = ledger.branch_sync_state(repository["repository"])
            if bs_state and bs_state.get("status") == "resolving":
                busy_reason = "local base branch divergence resolution in progress"
        if busy_reason:
            deferred_reason = f"auto-merge deferred: {busy_reason}"
            if attempt.get("summary") != deferred_reason:
                ledger.finish(
                    attempt["node_id"],
                    attempt["attempt_number"],
                    "pr-open",
                    summary=deferred_reason,
                )
                if attempt.get("orca_worktree_id"):
                    try:
                        orca_call(
                            config,
                            "worktree",
                            "set",
                            "--worktree",
                            f"id:{attempt['orca_worktree_id']}",
                            "--comment",
                            deferred_reason[:180],
                        )
                    except WatcherError:
                        pass
            updated.append({
                "url": attempt["url"],
                "status": "pr-open",
                "pr_url": pr_url,
                "deferred_merge": True,
                "reason": deferred_reason,
            })
            continue
        try:
            merge_github_pr(pr_url, merge_method)
        except WatcherError as exc:
            err_msg = str(exc)
            if transient_retry and (is_transient_network_error(err_msg) or is_transient_merge_error(err_msg)):
                deferred_summary = f"auto-merge deferred due to transient GitHub/merge state ({err_msg})"
                ledger._update(
                    attempt["node_id"], attempt["attempt_number"], "pr-open",
                    {"summary": deferred_summary}, "pr_merge_transient_retry",
                )
                updated.append({
                    "url": attempt["url"],
                    "status": "pr-open",
                    "pr_url": pr_url,
                    "deferred_merge": True,
                    "reason": deferred_summary,
                })
                continue
            summary = f"automatic PR merge failed ({pr_url}): {exc}"
            ledger.finish(attempt["node_id"], attempt["attempt_number"], "needs-human", summary=summary)
            updated.append({"url": attempt["url"], "status": "needs-human", "pr_url": pr_url, "summary": summary})
            continue
        merged_repos_this_tick.add(repo_slug)
        try:
            close_github_issue(attempt["url"])
        except WatcherError:
            pass
        ledger.finish(
            attempt["node_id"], attempt["attempt_number"], "merged",
            summary=f"PR automatically verified and merged: {pr_url}", merged_at=iso(current),
        )
        ledger.record_batch_outcome(
            attempt["node_id"], succeeded=True,
            max_consecutive_failures=max_batch_failures, at=current,
        )
        try:
            cleanup_attempt(repository["repo_path"], attempt, force=True, orca_cli=orca_cli)
        except WatcherError:
            pass
        _cleanup_historical_attempt_worktrees(
            repository["repo_path"], ledger, attempt["node_id"],
            int(attempt["attempt_number"]), orca_cli,
        )
        base_branch = str(pr.get("baseRefName") or "").strip() or None
        if sync_local_branch:
            local_sync = sync_local_base_branch(
                repository["repo_path"], base_branch, fetch=True, auto_push=auto_push_local_branch
            )
            local_sync = _handle_repo_branch_sync_result(
                config, ledger, run_id, repository, local_sync, at=current,
            )
            synced_repos.add(Path(repository["repo_path"]))
        else:
            command(["git", "-C", str(repository["repo_path"]), "fetch", "origin"])
            local_sync = {"status": "disabled"}
        updated.append({
            "url": attempt["url"], "status": "merged", "pr_url": pr_url, "local_sync": local_sync,
        })
    if sync_local_branch:
        for repository in config.get("repositories", []):
            repo_path = Path(repository["repo_path"])
            if repo_path in synced_repos:
                continue
            repo_name = str(repository["repository"])
            existing = ledger.branch_sync_state(repo_name)
            if existing and existing.get("status") in {"resolving", "sync-pr-open"}:
                synced_repos.add(repo_path)
                continue
            dirty_reconciled = auto_reconcile_dirty_local_worktree(
                config, ledger, repository, None, at=current,
            )
            if dirty_reconciled and dirty_reconciled.get("action") == "auto-committed":
                _handle_repo_branch_sync_result(
                    config, ledger, run_id, repository, dirty_reconciled["sync"], at=current,
                )
                synced_repos.add(repo_path)
                continue
            effective_auto_push = auto_push_local_branch
            if existing and existing.get("status") == "push-failed":
                # Fetch first on host to see if local or remote moved; avoid spamming failed pushes.
                command(["git", "-C", str(repo_path), "fetch", "origin"])
                branch_name = str(existing.get("branch") or _resolve_local_base_branch(repo_path, None) or "")
                if branch_name:
                    cur_key = (
                        f"{_rev_sha(repo_path, f'refs/heads/{branch_name}') or ''}:"
                        f"{_rev_sha(repo_path, f'refs/remotes/origin/{branch_name}') or ''}"
                    )
                    if cur_key == existing.get("divergence_key"):
                        synced_repos.add(repo_path)
                        continue
            local_sync = sync_local_base_branch(
                repo_path, None, fetch=True, auto_push=effective_auto_push
            )
            _handle_repo_branch_sync_result(
                config, ledger, run_id, repository, local_sync, at=current,
            )
            synced_repos.add(repo_path)
    return updated


def _attempt_budget_exhausted(
    config: dict[str, Any],
    ledger: Ledger,
    attempt: dict[str, Any],
    max_attempts: int,
) -> bool:
    conflict_ctx = ledger.conflict_context_for_attempt(
        attempt["node_id"], int(attempt["attempt_number"])
    )
    if conflict_ctx is not None:
        max_conflicts = int(config.get("policy", {}).get("max_conflict_resolutions", 2))
        return int(conflict_ctx.get("round") or 1) >= max_conflicts
    return ledger.implementation_attempt_count(attempt["node_id"]) >= max_attempts


def _check_worker_interactive_wait(
    config: dict[str, Any],
    ledger: Ledger,
    dispatch_id: str,
    show: dict[str, Any],
    current: dt.datetime,
) -> str | None:
    if not bool(config.get("policy", {}).get("unattended_decisions", False)):
        return None
    indicator = find_named_string(
        show,
        {
            "agentState", "agent_state", "activityState", "activity_state",
            "turnState", "turn_state", "waitReason", "wait_reason",
        },
    )
    normalized = (indicator or "").strip().lower()
    waiting_states = {
        "waiting_for_input", "waiting-for-input", "awaiting_input", "awaiting-input",
        "permission", "waiting_permission", "approval_required", "input_required", "ask_user",
    }
    meta_key = f"{WAIT_NUDGE_META_PREFIX}{dispatch_id}"
    if normalized not in waiting_states:
        if ledger.metadata(meta_key) is not None:
            ledger.delete_metadata(meta_key)
        return None
    raw = ledger.metadata(meta_key)
    wait_since: dt.datetime | None = None
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("since"), str):
                wait_since = parse_time(parsed["since"])
        except (ValueError, json.JSONDecodeError):
            wait_since = None
    if wait_since is None:
        ledger.set_metadata(meta_key, json.dumps({"since": iso(current), "indicator": normalized}))
        return None
    wait_limit = int(config.get("interactive_wait_timeout_seconds", 180))
    waited = (current - wait_since).total_seconds()
    if waited >= wait_limit:
        return (
            f"worker stalled waiting for interactive input ({normalized}) for {int(waited)}s "
            "in unattended mode"
        )
    return None


def _check_worker_thrash_loop(
    ledger: Ledger,
    attempt: dict[str, Any],
    elapsed: float,
) -> tuple[str | None, bool]:
    """Detect edit-revert Git-tree oscillation or output-spinning without worktree edits.
    Returns (reason, force_needs_human).
    """
    wt_raw = attempt.get("worktree_path")
    if not isinstance(wt_raw, str) or not wt_raw:
        return None, False
    wt_path = Path(wt_raw)
    if not wt_path.is_dir() or not (wt_path / ".git").exists():
        return None, False
    head = _rev_sha(wt_path, "HEAD") or ""
    st = command(["git", "-C", str(wt_path), "status", "--porcelain"])
    df = command(["git", "-C", str(wt_path), "diff", "--binary"], timeout=15.0)
    if st.returncode != 0 or df.returncode != 0:
        return None, False
    tree_hash = hashlib.sha256(
        f"{head}\n{st.stdout}\n{df.stdout}".encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    meta_key = f"{THRASH_META_PREFIX}{attempt['node_id']}:{attempt['attempt_number']}"
    state: dict[str, Any] = {
        "last_hash": None,
        "history": [],
        "unchanged_heartbeats": 0,
        "oscillations": 0,
    }
    raw = ledger.metadata(meta_key)
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                state.update(loaded)
        except json.JSONDecodeError:
            pass
    last_hash = state.get("last_hash")
    history = list(state.get("history") or [])
    unchanged = int(state.get("unchanged_heartbeats") or 0)
    oscillations = int(state.get("oscillations") or 0)
    if last_hash is None:
        history = [tree_hash]
    elif tree_hash != last_hash:
        if tree_hash in history:
            oscillations += 1
        history = (history + [tree_hash])[-12:]
        unchanged = 0
    else:
        unchanged += 1
    new_state = {
        "last_hash": tree_hash,
        "history": history,
        "unchanged_heartbeats": unchanged,
        "oscillations": oscillations,
    }
    ledger.set_metadata(meta_key, json.dumps(new_state))
    if oscillations >= 3 and elapsed >= 300:
        return (
            "worker entered an edit-revert oscillation loop "
            f"(cycled across identical Git tree states {oscillations} times)",
            True,
        )
    if unchanged >= 8 and elapsed >= 900:
        return (
            f"worker emitted {unchanged} output heartbeats over {int(elapsed)}s "
            "without any Git worktree file changes",
            False,
        )
    return None, False


def reconcile_workers(
    config: dict[str, Any],
    ledger: Ledger,
    at: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    current = at or now()
    worker_timeout = int(config.get("worker_timeout_seconds", 2700))
    heartbeat_timeout = int(config.get("heartbeat_timeout_seconds", 900))
    max_attempts = int(config.get("max_attempts", ledger.max_attempts))
    policy = config.get("policy", {})
    transient_retry = bool(policy.get("transient_network_retry", False))
    max_batch_failures = int(policy.get("max_consecutive_batch_failures", 0))
    completed: list[dict[str, Any]] = []
    for attempt in ledger.active_attempts():
        dispatch_id = attempt.get("orca_dispatch_id")
        if not dispatch_id:
            continue
        try:
            show = orca_call(config, "orchestration", "worker-show", "--dispatch", dispatch_id)
        except WatcherError:
            continue
        state = worker_state(show)
        repository = next((item for item in config["repositories"]
                           if item["repository"] == attempt["repository"]), None)
        loop_meta_key = f"{THRASH_META_PREFIX}{attempt['node_id']}:{attempt['attempt_number']}"
        wait_meta_key = f"{WAIT_NUDGE_META_PREFIX}{dispatch_id}"
        if state == "running":
            last_hb_str = attempt.get("last_heartbeat") or attempt.get("lease_started_at")
            started_str = attempt.get("lease_started_at")
            elapsed = (current - parse_time(started_str)).total_seconds() if started_str else 0.0
            thrash_reason: str | None = None
            force_needs_human = False
            try:
                probe = orca_call(config, "orchestration", "worker-read", "--dispatch", dispatch_id,
                                  "--source", "auto", "--limit", "50")
                probe_text = string_content(probe)
                if probe_text:
                    digest = hashlib.sha256(probe_text.encode("utf-8")).hexdigest()
                    if digest != attempt.get("output_digest") or not attempt.get("last_heartbeat"):
                        ledger.heartbeat(attempt["node_id"], attempt["attempt_number"],
                                         at=current, output_digest=digest)
                        last_hb_str = iso(current)
                        thrash_reason, force_needs_human = _check_worker_thrash_loop(
                            ledger, attempt, elapsed,
                        )
            except WatcherError:
                pass
            silent = (current - parse_time(last_hb_str)).total_seconds() if last_hb_str else elapsed
            interactive_wait_reason = _check_worker_interactive_wait(
                config, ledger, dispatch_id, show, current,
            )
            timeout_reason: str | None = None
            if thrash_reason is not None:
                timeout_reason = thrash_reason
            elif interactive_wait_reason is not None:
                timeout_reason = interactive_wait_reason
            elif worker_timeout > 0 and elapsed > worker_timeout:
                timeout_reason = f"worker exceeded hard timeout of {worker_timeout}s ({int(elapsed)}s elapsed)"
            elif heartbeat_timeout > 0 and silent > heartbeat_timeout:
                timeout_reason = (
                    f"worker heartbeat stalled for {int(silent)}s without new output "
                    f"(limit {heartbeat_timeout}s)"
                )
            if timeout_reason is None:
                continue
            stop_failed: str | None = None
            try:
                orca_call(config, "orchestration", "worker-stop", "--dispatch", dispatch_id)
            except WatcherError as exc:
                stop_failed = str(exc)
            patch_path = (
                export_failure_patch(repository["repo_path"], ledger.path, attempt)
                if repository is not None else None
            )
            extra: dict[str, Any] = {}
            if patch_path:
                extra["failure_patch_path"] = patch_path
            if stop_failed:
                status = "needs-human"
                summary = f"{timeout_reason}; failed to stop Orca worker: {stop_failed}"
            elif force_needs_human:
                status = "needs-human"
                summary = f"{timeout_reason}; worker stopped for human review"
            elif _attempt_budget_exhausted(config, ledger, attempt, max_attempts):
                status = "needs-human"
                summary = f"{timeout_reason}; worker stopped after reaching max attempts ({max_attempts})"
            else:
                status = "failed"
                summary = f"{timeout_reason}; worker stopped"
            ledger.delete_metadata(loop_meta_key)
            ledger.delete_metadata(wait_meta_key)
            ledger.finish(attempt["node_id"], attempt["attempt_number"], status,
                          summary=summary, **extra)
            if status == "needs-human":
                ledger.record_batch_outcome(
                    attempt["node_id"], succeeded=False,
                    max_consecutive_failures=max_batch_failures, reason=summary, at=current,
                )
            if attempt.get("orca_worktree_id"):
                try:
                    orca_call(config, "worktree", "set", "--worktree", f"id:{attempt['orca_worktree_id']}",
                              "--workspace-status", "in-review", "--comment", f"{status}: {summary[:180]}")
                except WatcherError:
                    pass
            if not stop_failed:
                try:
                    orca_call(config, "orchestration", "worker-release", "--dispatch", dispatch_id)
                except WatcherError:
                    pass
            completed.append({"url": attempt["url"], "status": status, "summary": summary,
                              **({"failure_patch_path": patch_path} if patch_path else {})})
            continue
        receipt = None
        receipt_output = ""
        last_error = find_named_string(show, {"lastError", "last_error"})
        if state == "failed" and last_error == "agent_prompt_stalled":
            try:
                output = orca_call(config, "orchestration", "worker-read", "--dispatch", dispatch_id,
                                   "--source", "auto", "--limit", "600")
                receipt_output = string_content(output)
                receipt = parse_receipt(receipt_output)
                if receipt is not None and is_placeholder_receipt(receipt):
                    receipt = None
            except WatcherError:
                receipt = load_file_receipt(ledger.path, attempt.get("run_id"))
                if receipt is None:
                    continue
            if receipt is None:
                receipt = load_file_receipt(ledger.path, attempt.get("run_id"))
            if receipt is None:
                non_placeholder_lines = [
                    line.strip() for line in strip_ansi(receipt_output).splitlines()
                    if line.strip().startswith("AUTOPILOT_RESULT")
                    and "<assigned run ID>" not in line
                ]
                if not non_placeholder_lines:
                    continue
            state = "completed"
        elif state == "failed":
            try:
                output = orca_call(config, "orchestration", "worker-read", "--dispatch", dispatch_id,
                                   "--source", "auto", "--limit", "600")
                receipt_output = string_content(output)
                receipt = parse_receipt(receipt_output)
                if receipt is not None and is_placeholder_receipt(receipt):
                    receipt = None
            except WatcherError:
                receipt = None
            if receipt is None:
                receipt = load_file_receipt(ledger.path, attempt.get("run_id"))
            if receipt is not None:
                state = "completed"
        default_fail_summary = (
            f"Orca worker failed ({last_error})" if last_error else "Orca worker failed or stopped"
        )
        status, summary, evidence = "failed", default_fail_summary, {}
        conflict_ctx = ledger.conflict_context_for_attempt(
            attempt["node_id"], int(attempt["attempt_number"])
        )
        if state == "completed":
            if receipt is None and not receipt_output:
                try:
                    output = orca_call(config, "orchestration", "worker-read", "--dispatch", dispatch_id,
                                       "--source", "auto", "--limit", "600")
                    receipt_output = string_content(output)
                    receipt = parse_receipt(receipt_output)
                    if receipt is not None and is_placeholder_receipt(receipt):
                        receipt = None
                except WatcherError:
                    receipt = None
            if repository is None:
                repository = next(item for item in config["repositories"]
                                  if item["repository"] == attempt["repository"])
            if receipt is None:
                receipt = load_file_receipt(ledger.path, attempt.get("run_id"))
            if receipt is None:
                receipt = recover_receipt_from_repair_ledger(repository, attempt)
            worker_mode = policy.get("worker_mode", "standard")
            status, summary, evidence = verified_receipt(
                receipt,
                repository,
                attempt,
                output=receipt_output,
                worker_mode=worker_mode,
                require_repair_ledger=(conflict_ctx is None),
            )
        if status == "ready-for-review" and repository is not None:
            publication = policy.get("publication", "auto-merge")
            if publication in {"pr-only", "auto-merge"}:
                pre_merge_commands = list(policy.get("pre_merge_commands", []))
                worktree_path = Path(str(attempt["worktree_path"]))
                failure = (
                    run_pre_merge_commands(worktree_path, pre_merge_commands)
                    if pre_merge_commands and worktree_path.is_dir() else None
                )
                if failure is not None:
                    status = (
                        "needs-human"
                        if _attempt_budget_exhausted(config, ledger, attempt, max_attempts)
                        else "failed"
                    )
                    summary = failure
                else:
                    merged_attempt = {**attempt, **evidence}
                    try:
                        if conflict_ctx is not None:
                            pr_info = publish_conflict_resolution_pr(
                                config, repository, merged_attempt, conflict_ctx
                            )
                        else:
                            pr_info = publish_attempt_pr(config, repository, merged_attempt, summary)
                    except WatcherError as exc:
                        if transient_retry and is_transient_network_error(str(exc)):
                            status = "publish-pending"
                            summary = (
                                f"verified locally; PR publication deferred due to transient network "
                                f"error ({exc}): {summary}"
                            )
                        else:
                            status = "needs-human"
                            summary = f"automatic PR publication failed: {exc}"
                    else:
                        status = "pr-open"
                        evidence = {**evidence, **pr_info}
                        if conflict_ctx is not None:
                            summary = f"PR conflict resolved and updated ({pr_info['pr_url']}): {summary}"
                        else:
                            summary = f"PR opened ({pr_info['pr_url']}): {summary}"
        if status == "failed" and _attempt_budget_exhausted(config, ledger, attempt, max_attempts):
            status = "needs-human"
        if status in {"failed", "needs-human", "blocked"} and repository is not None:
            patch_path = export_failure_patch(repository["repo_path"], ledger.path, attempt)
            if patch_path:
                evidence = {**evidence, "failure_patch_path": patch_path}
        ledger.delete_metadata(loop_meta_key)
        ledger.delete_metadata(wait_meta_key)
        ledger.finish(attempt["node_id"], attempt["attempt_number"], status, summary=summary, **evidence)
        if status in {"ready-for-review", "pr-open", "publish-pending"}:
            ledger.record_batch_outcome(
                attempt["node_id"], succeeded=True,
                max_consecutive_failures=max_batch_failures, at=current,
            )
        elif status in {"needs-human", "blocked"}:
            ledger.record_batch_outcome(
                attempt["node_id"], succeeded=False,
                max_consecutive_failures=max_batch_failures, reason=summary, at=current,
            )
        if attempt.get("orca_worktree_id"):
            orca_call(config, "worktree", "set", "--worktree", f"id:{attempt['orca_worktree_id']}",
                      "--workspace-status", "in-review", "--comment", f"{status}: {summary[:180]}")
        orca_call(config, "orchestration", "worker-release", "--dispatch", dispatch_id)
        completed.append({"url": attempt["url"], "status": status, "summary": summary,
                          **({"pr_url": evidence["pr_url"]} if "pr_url" in evidence else {})})
    return completed


def external_dependency_checker() -> Callable[[str, int], bool]:
    cache: dict[tuple[str, int], bool] = {}

    def check(repository: str, issue_number: int) -> bool:
        key = (repository, issue_number)
        if key not in cache:
            url = f"https://github.com/{repository}/issues/{issue_number}"
            try:
                cache[key] = github_issue_state(url) == "CLOSED"
            except WatcherError:
                cache[key] = False
        return cache[key]

    return check


def work_available(config: dict[str, Any], ledger: Ledger, run_id: str) -> list[dict[str, Any]]:
    checker = external_dependency_checker()
    return [dispatch_one(config, ledger, run_id, run)
            for run in ledger.claim_many(config["max_concurrent_workers"],
                                         is_dependency_satisfied=checker)]


def _is_executable_cli(cli_path: str | Path) -> bool:
    target = Path(cli_path)
    if not target.is_file():
        return False
    if os.name == "nt":
        return target.suffix.lower() in {".exe", ".cmd", ".bat", ".com", ".ps1"}
    return os.access(target, os.X_OK)


def doctor(config: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"gh": shutil.which("gh") is not None,
        "orca": _is_executable_cli(config["orca"]["cli"]),
        "repositories": []}
    result["gh_auth"] = result["gh"] and command(
        ["gh", "api", "user", "--silent"]
    ).returncode == 0
    result["orca_runtime"] = False
    if result["orca"]:
        try:
            status = orca_call(config, "status")
            result["orca_runtime"] = nested_value(status, ("result", "runtime", "state")) == "ready"
        except WatcherError:
            pass
    for item in config["repositories"]:
        root = command(["git", "-C", str(item["repo_path"]), "rev-parse", "--show-toplevel"])
        check = {"repository": item["repository"], "repo_path": str(item["repo_path"]),
                 "git_root": root.returncode == 0 and Path(root.stdout.strip()).resolve() == item["repo_path"]}
        try:
            repository_metadata(item)
            check["github"] = True
        except WatcherError as exc:
            check["github"], check["error"] = False, str(exc)
        result["repositories"].append(check)
    result["ok"] = bool(result["gh"] and result["gh_auth"] and result["orca"] and result["orca_runtime"]
                        and all(item["git_root"] and item["github"] for item in result["repositories"]))
    return result


def scheduler_enabled(config: dict[str, Any]) -> bool:
    if config.get("schema_version") == 2:
        return True
    scheduler = config["scheduler"]
    response = orca_call(config, "automations", "show", scheduler["automation_id"])
    enabled = nested_value(
        response,
        ("result", "automation", "enabled"),
        ("result", "enabled"),
        ("automation", "enabled"),
        ("enabled",),
    )
    if not isinstance(enabled, bool):
        raise WatcherError("Orca Automation status omitted enabled state")
    return enabled


def runtime_workspace_error(config: dict[str, Any]) -> str | None:
    repository = config["repositories"][0]
    path = Path(repository["repo_path"])
    root = command(["git", "-C", str(path), "rev-parse", "--show-toplevel"])
    if root.returncode or Path(root.stdout.strip()).resolve() != path.resolve():
        return "repository path is missing or is not the configured Git root"
    status = orca_call(config, "status")
    if nested_value(status, ("result", "runtime", "state")) != "ready":
        raise WatcherError("Orca runtime is not ready")
    try:
        orca_call(config, "repo", "show", "--repo", f"path:{path}")
    except WatcherError:
        return "repository is no longer registered in Orca"
    return None


def pause_for_missing_workspace(config: dict[str, Any], reason: str) -> dict[str, Any]:
    scheduler = config.get("scheduler", {})
    identifier = scheduler.get("automation_id")
    if not identifier:
        raise WatcherError("Orca Automation ID is missing")
    orca_call(config, "automations", "edit", identifier, "--disabled")
    return {"status": "paused-missing-workspace", "reason": reason,
            "automation_id": identifier, "state_preserved": True}


def repository_for_issue(config: dict[str, Any], url: str) -> dict[str, Any]:
    repository = next((item for item in config["repositories"]
                       if url.startswith(f"https://github.com/{item['repository']}/issues/")), None)
    if repository is None:
        raise WatcherError("Issue URL does not belong to a configured repository")
    return repository


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(description=__doc__)
    commands = main.add_subparsers(dest="command_name", required=True)
    for name in ("doctor", "poll", "work", "once", "run", "status", "retry", "discard", "accept", "prune"):
        sub = commands.add_parser(name)
        sub.add_argument("--config", type=Path, required=True)
        if name in {"retry", "discard", "accept"}:
            sub.add_argument("--issue-url", required=True)
        if name == "retry":
            sub.add_argument("--discard-worktree", action="store_true")
        if name == "accept":
            sub.add_argument("--target-branch", required=True)
        if name == "prune":
            sub.add_argument("--older-than-hours", type=float, default=24.0)
            sub.add_argument("--dry-run", action="store_true")
    return main


def main() -> int:
    args = parser().parse_args()
    try:
        config = load_config(args.config)
        if args.command_name == "doctor":
            result, code = doctor(config), 0
            code = 0 if result["ok"] else 2
        else:
            ledger = Ledger(config["state_db"], config["lease_timeout_seconds"],
                            int(config.get("max_attempts", 2)))
            try:
                if args.command_name == "status":
                    result, code = ledger.snapshot(), 0
                elif args.command_name == "retry":
                    repository = repository_for_issue(config, args.issue_url)
                    number = ledger.retry(args.issue_url, repository["repo_path"], args.discard_worktree,
                                          config["orca"]["cli"])
                    result, code = {"status": "retry-pending", "url": args.issue_url,
                                    "next_attempt": number}, 0
                elif args.command_name == "discard":
                    repository = repository_for_issue(config, args.issue_url)
                    result, code = ledger.discard(args.issue_url, repository["repo_path"],
                                                  config["orca"]["cli"]), 0
                elif args.command_name == "accept":
                    repository = repository_for_issue(config, args.issue_url)
                    result, code = ledger.accept(args.issue_url, repository["repo_path"], args.target_branch,
                                                 config["orca"]["cli"]), 0
                elif args.command_name == "prune":
                    repository = config["repositories"][0]
                    result, code = ledger.prune(
                        repository["repo_path"], older_than_hours=args.older_than_hours,
                        dry_run=args.dry_run, orca_cli=config["orca"]["cli"],
                    ), 0
                elif args.command_name == "poll":
                    result, code = poll(config, ledger), 0
                elif args.command_name == "work":
                    run_id = ensure_orca_run(config, ledger)
                    result, code = {
                        "completed": reconcile_workers(config, ledger),
                        "branch_sync_completed": reconcile_branch_sync_workers(config, ledger),
                        "published_pending": reconcile_pending_publications(config, ledger),
                        "pull_requests": reconcile_pull_requests(config, ledger, run_id=run_id),
                        "started": work_available(config, ledger, run_id),
                    }, 0
                    result["restored_stashes"] = restore_idle_auto_stashes(config, ledger)
                elif args.command_name == "once":
                    run_id = ensure_orca_run(config, ledger)
                    result, code = {
                        "detection": poll(config, ledger),
                        "completed": reconcile_workers(config, ledger),
                        "branch_sync_completed": reconcile_branch_sync_workers(config, ledger),
                        "published_pending": reconcile_pending_publications(config, ledger),
                        "pull_requests": reconcile_pull_requests(config, ledger, run_id=run_id),
                    }, 0
                    result["started"] = work_available(config, ledger, run_id)
                    result["restored_stashes"] = restore_idle_auto_stashes(config, ledger)
                else:
                    with coordinator_singleton_lock(config["state_db"]) as acquired:
                        if not acquired:
                            result, code = {"status": "already-running"}, 0
                        else:
                            run_id = None
                            code = 0
                            ticks_completed = 0
                            scheduler_failures = 0
                            inhibitor = SleepInhibitor()
                            try:
                                while True:
                                    ledger.set_metadata(COORDINATOR_HEARTBEAT_KEY, iso(now()))
                                    ledger.set_metadata(COORDINATOR_PID_KEY, str(os.getpid()))
                                    missing = runtime_workspace_error(config)
                                    if missing:
                                        result = pause_for_missing_workspace(config, missing)
                                        break
                                    try:
                                        active_scheduler = scheduler_enabled(config)
                                        scheduler_failures = 0
                                    except WatcherError as exc:
                                        scheduler_failures += 1
                                        if ticks_completed == 0 or scheduler_failures >= 3:
                                            result = {"status": "scheduler-unavailable", "error": str(exc)}
                                            code = 2
                                            break
                                        active_scheduler = True
                                    if not active_scheduler:
                                        result = {"status": "scheduler-paused"}
                                        break
                                    try:
                                        run_id = run_id or ensure_orca_run(config, ledger)
                                        value = {
                                            "detection": poll(config, ledger),
                                            "completed": reconcile_workers(config, ledger),
                                            "branch_sync_completed": reconcile_branch_sync_workers(config, ledger),
                                            "published_pending": reconcile_pending_publications(config, ledger),
                                            "pull_requests": reconcile_pull_requests(config, ledger, run_id=run_id),
                                        }
                                        value["started"] = work_available(config, ledger, run_id)
                                        value["restored_stashes"] = restore_idle_auto_stashes(config, ledger)
                                        ticks_completed += 1
                                        ledger.set_metadata(COORDINATOR_HEARTBEAT_KEY, iso(now()))
                                        inhibitor.sync(active=ledger.has_pending_or_active_work())
                                        print(json.dumps(value, ensure_ascii=False), flush=True)
                                    except (WatcherError, OSError, ValueError, json.JSONDecodeError, sqlite3.Error) as exc:
                                        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False),
                                              file=sys.stderr, flush=True)
                                    poll_interval = float(config["poll_interval_seconds"])
                                    sleep_started = now()
                                    time.sleep(poll_interval)
                                    actual_sleep = (now() - sleep_started).total_seconds()
                                    if actual_sleep > poll_interval + 30.0:
                                        ledger.extend_active_timers(actual_sleep - poll_interval)
                            finally:
                                inhibitor.stop()
            finally:
                ledger.close()
    except (WatcherError, OSError, ValueError, json.JSONDecodeError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
