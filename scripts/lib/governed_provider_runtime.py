"""Shared coordinator delivery and governed-dispatch helpers (installation-local only)."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import signal
import socket
import stat
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from flow_engine.coordinator import CommandContext, RuntimeCommand, StateCoordinator
from flow_engine.domain.states import PrincipalRole, Surface
from flow_engine.persistence.transactions import transaction
from flow_engine.providers.git_workspace_evidence import (
    GitWorkspaceEvidenceError,
    resolve_git_workspace,
)
from flow_engine.providers.host_runner import (
    HostRunner,
    HostRunnerServer,
    UnixSocketClient,
    authorize_provider_packet,
    redact,
)

GOVERNED_DISPATCH_REL = ".tmp/governed-provider-dispatch"
LOCAL_LOCATOR_SUBDIR = ".local"
DEFAULT_LOCK_TTL_SEC = 24 * 3600
MONITOR_POLL_PATHS = ("monitor.json", "summary.json", "coordinator_delivery.json")
CONSERVATIVE_AF_UNIX_PATH_LIMIT = 104
_EPHEMERAL_SOCKET_DIR_PREFIX = "ogwd-"
_EPHEMERAL_SOCKET_FILE_NAME = "s.sock"
ABSOLUTE_PATH_PATTERN = re.compile(r"(?<![.\w])/(?:home|Users|tmp|srv|data|opt)/", re.IGNORECASE)


class ProfileConflictError(RuntimeError):
    """Pins-file execution profile disagrees with explicit caller profile."""


class PreflightError(RuntimeError):
    """Workspace or task preflight failed before coordinator dispatch."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class WorktreeLockHandle:
    lock_path: Path
    run_id: str
    evidence_dir: Path

    def release(self) -> None:
        try:
            if self.lock_path.is_file():
                payload = json.loads(self.lock_path.read_text(encoding="utf-8"))
                if payload.get("run_id") == self.run_id:
                    self.lock_path.unlink()
        except (OSError, json.JSONDecodeError):
            pass


def resolve_profile_authority(pins: dict[str, str], execution_profile: str) -> str:
    pins_profile = pins.get("ORCH_PROVIDER_PROFILE", "").strip()
    if pins_profile and pins_profile != execution_profile:
        raise ProfileConflictError(
            f"ORCH_PROVIDER_PROFILE={pins_profile!r} conflicts with "
            f"explicit execution_profile={execution_profile!r}"
        )
    return execution_profile


def privacy_token(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def privacy_tokens(
    installation_root: Path,
    workspace: Path,
    git_dir: Path,
) -> dict[str, str]:
    installation_root_id = privacy_token(str(installation_root.resolve()))
    workspace_token = privacy_token(f"{installation_root_id}|{workspace.resolve()}")
    git_dir_token = privacy_token(str(git_dir.resolve()))
    return {
        "installation_root_id": installation_root_id,
        "workspace_token": workspace_token,
        "git_dir_token": git_dir_token,
    }


def scan_task_for_absolute_paths(
    text: str,
    *,
    forbidden_substrings: tuple[str, ...] = (),
) -> list[str]:
    hits: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if ABSOLUTE_PATH_PATTERN.search(stripped):
            hits.append(stripped[:120])
        for token in re.findall(r"[^\s\"']+", stripped):
            if token.startswith("/") and Path(token).is_absolute():
                hits.append(token[:120])
    for fragment in forbidden_substrings:
        if fragment and fragment in text:
            hits.append(fragment[:120])
    return hits


def collect_forbidden_path_literals(
    *,
    installation_root: Path,
    workspace: Path,
    git_dir: Path,
    task_file: Path | None = None,
) -> tuple[str, ...]:
    literals: list[str] = []
    for path in (installation_root, workspace, git_dir):
        literals.append(str(path.resolve()))
        literals.append(path.resolve().as_posix())
    if task_file is not None:
        literals.append(str(task_file.resolve()))
        literals.append(task_file.resolve().as_posix())
    home = Path.home()
    literals.append(str(home))
    literals.append(home.as_posix())
    return tuple(dict.fromkeys(literals))


def assert_no_private_paths_in_value(
    value: Any,
    forbidden_literals: tuple[str, ...],
) -> None:
    if isinstance(value, str):
        for literal in forbidden_literals:
            if literal and literal in value:
                raise ValueError("durable output contains private path literal")
        return
    if isinstance(value, dict):
        for item in value.values():
            assert_no_private_paths_in_value(item, forbidden_literals)
        return
    if isinstance(value, list):
        for item in value:
            assert_no_private_paths_in_value(item, forbidden_literals)


def sanitize_durable_text(text: str, forbidden_literals: tuple[str, ...]) -> str:
    cleaned = redact(text)
    for literal in forbidden_literals:
        if literal:
            cleaned = cleaned.replace(literal, "[PATH_REDACTED]")
    return cleaned


def persist_durable_json(
    path: Path,
    payload: Any,
    forbidden_literals: tuple[str, ...],
) -> None:
    assert_no_private_paths_in_value(payload, forbidden_literals)
    atomic_write_json(path, payload)


def atomic_write_json(path: Path, payload: Any) -> None:
    from scripts.provider_live_acceptance import redact_evidence

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    body = json.dumps(redact_evidence(payload), indent=2, sort_keys=True) + "\n"
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)


def evidence_dir_rel(root: Path, evidence_dir: Path) -> str:
    return evidence_dir.resolve().relative_to(root.resolve()).as_posix()


def write_ephemeral_workspace_locator(root: Path, run_id: str, workspace: Path) -> Path:
    locator_dir = root / GOVERNED_DISPATCH_REL / LOCAL_LOCATOR_SUBDIR
    locator_dir.mkdir(parents=True, exist_ok=True)
    locator = locator_dir / f"{run_id}.workspace"
    locator.write_text(str(workspace.resolve()), encoding="utf-8")
    locator.chmod(0o600)
    return locator


def remove_ephemeral_workspace_locator(root: Path, run_id: str) -> None:
    locator = root / GOVERNED_DISPATCH_REL / LOCAL_LOCATOR_SUBDIR / f"{run_id}.workspace"
    try:
        locator.unlink(missing_ok=True)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def resolve_git_dir(workspace: Path) -> Path:
    completed = subprocess.run(
        ["git", "rev-parse", "--git-dir"],
        cwd=workspace,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise PreflightError("not_git_worktree", "git dir could not be resolved")
    git_dir_raw = completed.stdout.strip()
    if not git_dir_raw:
        raise PreflightError("not_git_worktree", "git dir empty")
    git_path = Path(git_dir_raw)
    if not git_path.is_absolute():
        git_path = (workspace / git_path).resolve()
    return git_path.resolve()


def _monitor_is_terminal(root: Path, run_id: str) -> bool:
    monitor = root / GOVERNED_DISPATCH_REL / run_id / "monitor.json"
    if not monitor.is_file():
        return False
    try:
        payload = json.loads(monitor.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    return payload.get("phase") == "terminal"


def acquire_worktree_lock(
    *,
    root: Path,
    installation_root: Path,
    workspace: Path,
    run_id: str,
    evidence_dir: Path,
    lock_ttl_sec: int = DEFAULT_LOCK_TTL_SEC,
) -> WorktreeLockHandle:
    git_dir = resolve_git_dir(workspace)
    lock_path = git_dir / "orchestrator-governed-dispatch.lock"
    payload = {
        "run_id": run_id,
        "pid": os.getpid(),
        "acquired_at": datetime.now(UTC).isoformat(),
        "hostname": socket.gethostname(),
    }
    tokens = privacy_tokens(installation_root, workspace, git_dir)

    def try_acquire() -> bool:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(lock_path), flags, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True))
        atomic_write_json(
            evidence_dir / "lock.json",
            {
                "run_id": run_id,
                "pid": payload["pid"],
                "acquired_at": payload["acquired_at"],
                "git_dir_token": tokens["git_dir_token"],
            },
        )
        return True

    if try_acquire():
        return WorktreeLockHandle(lock_path=lock_path, run_id=run_id, evidence_dir=evidence_dir)

    if not lock_path.is_file():
        raise PreflightError("worktree_locked", "worktree lock exists but unreadable")

    try:
        existing = json.loads(lock_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise PreflightError("worktree_locked", "worktree lock corrupt") from None

    existing_run_id = str(existing.get("run_id", ""))
    existing_pid = int(existing.get("pid", 0))
    acquired_at = str(existing.get("acquired_at", ""))
    stale = False
    if not _pid_alive(existing_pid):
        if _monitor_is_terminal(root, existing_run_id):
            stale = True
        elif acquired_at:
            try:
                acquired_dt = datetime.fromisoformat(acquired_at.replace("Z", "+00:00"))
                age = (datetime.now(UTC) - acquired_dt).total_seconds()
                if age >= lock_ttl_sec:
                    stale = True
            except ValueError:
                pass
    if stale:
        try:
            lock_path.unlink()
        except OSError:
            raise PreflightError("worktree_locked", "stale lock could not be removed") from None
        if try_acquire():
            return WorktreeLockHandle(lock_path=lock_path, run_id=run_id, evidence_dir=evidence_dir)

    raise PreflightError("worktree_locked", "worktree already locked by another governed dispatch")


def _ephemeral_socket_base() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime_dir) if runtime_dir else Path("/tmp")
    return base.resolve()


def _is_managed_ephemeral_socket_home(dir_path: Path) -> bool:
    try:
        resolved = dir_path.resolve(strict=True)
    except OSError:
        return False
    if not resolved.name.startswith(_EPHEMERAL_SOCKET_DIR_PREFIX):
        return False
    return resolved.parent.resolve() == _ephemeral_socket_base()


def _cleanup_ephemeral_socket_home(dir_path: Path) -> None:
    if not _is_managed_ephemeral_socket_home(dir_path):
        return
    socket_file = dir_path / _EPHEMERAL_SOCKET_FILE_NAME
    try:
        if socket_file.exists():
            mode = socket_file.lstat().st_mode
            if stat.S_ISSOCK(mode):
                socket_file.unlink()
    except OSError:
        return
    try:
        dir_path.rmdir()
    except OSError:
        pass


def ephemeral_socket_placement_valid(socket_path: Path, evidence_dir: Path) -> bool:
    """Return whether an ephemeral socket path is allowed for governed dispatch."""
    resolved_socket = socket_path.resolve()
    resolved_evidence = evidence_dir.resolve()
    if resolved_socket.is_relative_to(resolved_evidence):
        return True
    return _is_managed_ephemeral_socket_home(resolved_socket.parent)


def allocate_ephemeral_unix_socket(evidence_dir: Path) -> tuple[Path, Path | None]:
    """Allocate a per-run AF_UNIX socket path; use a short private dir when evidence is deep."""
    evidence_dir = evidence_dir.resolve()
    candidate = evidence_dir / f"s{uuid.uuid4().hex[:8]}.sock"
    if len(os.fsencode(str(candidate))) <= CONSERVATIVE_AF_UNIX_PATH_LIMIT:
        return candidate, None

    base = _ephemeral_socket_base()
    for _ in range(8):
        ephemeral_home = base / f"{_EPHEMERAL_SOCKET_DIR_PREFIX}{uuid.uuid4().hex[:12]}"
        try:
            ephemeral_home.mkdir(mode=0o700, exist_ok=False)
        except FileExistsError:
            continue
        os.chmod(ephemeral_home, 0o700)
        socket_path = ephemeral_home / _EPHEMERAL_SOCKET_FILE_NAME
        if len(os.fsencode(str(socket_path))) > CONSERVATIVE_AF_UNIX_PATH_LIMIT:
            _cleanup_ephemeral_socket_home(ephemeral_home)
            raise RuntimeError("ephemeral socket path exceeds conservative AF_UNIX limit")
        return socket_path, ephemeral_home
    raise RuntimeError("could not allocate ephemeral unix socket directory")


class _EphemeralHostRunnerServer(HostRunnerServer):
    def __init__(self, runner: HostRunner, ephemeral_socket_home: Path | None) -> None:
        super().__init__(runner)
        self._ephemeral_socket_home = ephemeral_socket_home
        self._listener: socket.socket | None = None
        self._stop_requested = threading.Event()

    def serve_forever(self) -> None:
        path = self.runner.binding.socket_path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        if path.exists():
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise RuntimeError("refusing to replace non-socket path")
            path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener = listener
        try:
            listener.bind(str(path))
            os.chmod(path, 0o600)
            listener.listen(8)
            while not self._stop_requested.is_set():
                listener.settimeout(0.25)
                try:
                    conn, _ = listener.accept()
                    threading.Thread(target=self._handle, args=(conn,), daemon=True).start()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_requested.is_set():
                        break
                    raise
        finally:
            try:
                listener.close()
            except OSError:
                pass
            self._listener = None
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            if self._ephemeral_socket_home is not None:
                _cleanup_ephemeral_socket_home(self._ephemeral_socket_home)

    def stop(self) -> None:
        self._stop_requested.set()
        listener = self._listener
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass


def release_ephemeral_host_runner(
    server: HostRunnerServer,
    thread: threading.Thread,
    *,
    join_timeout: float = 5.0,
) -> None:
    """Stop an ephemeral host-runner server thread and finish socket cleanup."""
    if isinstance(server, _EphemeralHostRunnerServer):
        server.stop()
    thread.join(timeout=join_timeout)


def start_ephemeral_host_runner(
    binding,
    evidence_dir: Path,
) -> tuple[HostRunnerServer, threading.Thread, Path, Any]:
    """Start in-process HostRunner on a fresh per-run socket with a short AF_UNIX path."""
    socket_path, ephemeral_socket_home = allocate_ephemeral_unix_socket(evidence_dir)
    binding = replace(binding, socket_path=socket_path)
    runner = HostRunner(binding)
    server = _EphemeralHostRunnerServer(runner, ephemeral_socket_home)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.2)
    return server, thread, socket_path, binding


def _worker_context(provider: str) -> CommandContext:
    return CommandContext(
        principal_id=f"worker.provider.{provider}",
        role=PrincipalRole.WORKER,
        surface=Surface.WORKER,
        grant=None,
    )


def _accept(coord: StateCoordinator, command: RuntimeCommand) -> dict[str, Any]:
    with transaction(coord.connection):
        return coord.accept(command)


def execute_coordinator_socket_delivery(
    *,
    coord: StateCoordinator,
    provider: str,
    job_id: str,
    attempt_id: str,
    socket_path: Path,
    host_token: str,
) -> dict[str, Any]:
    """Mirror production Celery socket worker using in-process coordinator."""
    ctx = _worker_context(provider)
    task_id = f"governed-{uuid.uuid4().hex[:8]}"

    claim = _accept(
        coord,
        RuntimeCommand(
            command_type="delivery.claim",
            target_id=job_id,
            payload={
                "job_id": job_id,
                "attempt_id": attempt_id,
                "celery_task_id": task_id,
            },
            idempotency_key=f"claim|{job_id}|{task_id}",
            context=ctx,
        ),
    )
    if claim.get("status") == "rejected":
        return {"stage": "delivery.claim", "envelope": claim}

    preflight_envelope = _accept(
        coord,
        RuntimeCommand(
            command_type="runtime.worker_preflight",
            target_id=attempt_id,
            payload={"attempt_id": attempt_id, "delivery_job_id": job_id},
            idempotency_key=f"preflight|{job_id}|{attempt_id}",
            context=ctx,
        ),
    )
    prepared = preflight_envelope["result"]["preflight"]
    if prepared["provider"] != provider:
        raise PermissionError("provider queue/binding mismatch")

    client = UnixSocketClient(provider, socket_path, host_token)
    authorize_provider_packet(prepared["payload"], provider)
    handshake = client.request("handshake")

    snapshot_envelope = _accept(
        coord,
        RuntimeCommand(
            command_type="runtime.worker_snapshot",
            target_id=prepared["invocation_id"],
            payload={
                "invocation_id": prepared["invocation_id"],
                "provider": provider,
                "snapshot": handshake["snapshot"],
                "snapshot_digest": handshake["snapshot_digest"],
            },
            idempotency_key=(
                f"snapshot|{prepared['invocation_id']}|{handshake['snapshot_digest']}"
            ),
            context=ctx,
        ),
    )
    if snapshot_envelope.get("status") != "applied":
        return {"stage": "runtime.worker_snapshot", "envelope": snapshot_envelope}

    pinned = snapshot_envelope["result"]["snapshot"]
    packet_request = {
        "invocation_id": prepared["invocation_id"],
        "attempt_id": prepared["attempt_id"],
        "provider": provider,
        "credit_reservation_id": pinned["binding"]["credit_reservation_id"],
        "packet_digest": pinned["binding"]["packet_digest"],
        "snapshot_digest": handshake["snapshot_digest"],
        "binding_digest": pinned["binding_digest"],
        "execution_profile": pinned["binding"]["execution_profile"],
        "task_packet": prepared["payload"],
        "cwd": ".",
    }
    client.request("validate_packet", **packet_request)

    intent_envelope = _accept(
        coord,
        RuntimeCommand(
            command_type="runtime.worker_prepare",
            target_id=attempt_id,
            payload={
                "attempt_id": attempt_id,
                "delivery_job_id": job_id,
                "lease_token": f"lease|{job_id}|{attempt_id}|{ctx.principal_id}",
            },
            idempotency_key=f"prepare|{job_id}|{attempt_id}",
            context=ctx,
        ),
    )
    prepared_delivery = intent_envelope["result"]["prepared"]
    result = client.request("invoke", **packet_request)

    provider_result = None
    if result.get("outcome") != "outcome_unknown":
        provider_result = {
            "outcome": result["outcome"],
            "evidence": {
                "provider_call_id": result.get("provider_call_id"),
                "truncated": bool(result.get("truncated")),
            },
            "anomalies": result.get("anomalies") or [],
            "delivery_id": str(result.get("provider_call_id") or prepared_delivery["invocation_id"]),
            "provider_call_id": result.get("provider_call_id"),
            "redacted_output": result.get("redacted_output", ""),
            "truncated": bool(result.get("truncated")),
            "snapshot_digest": handshake["snapshot_digest"],
            "binding_digest": result.get("binding_digest"),
        }

    settle_envelope = _accept(
        coord,
        RuntimeCommand(
            command_type="runtime.worker_settle",
            target_id=attempt_id,
            payload={"prepared": prepared_delivery, "provider_result": provider_result},
            idempotency_key=f"settle|{job_id}|{attempt_id}",
            context=ctx,
        ),
    )
    return {
        "claim": claim,
        "preflight": preflight_envelope,
        "snapshot": snapshot_envelope,
        "prepare": intent_envelope,
        "invoke_result": result,
        "settle": settle_envelope,
        "provider_result": provider_result,
    }


def run_workspace_preflight(
    *,
    root: Path,
    workspace: Path,
    installation_root: Path,
    write_set: list[str],
    task_text: str,
    pins: dict[str, str],
    execution_profile: str,
    expected_head: str | None = None,
) -> dict[str, Any]:
    checks: list[str] = []
    workspace_input = workspace
    workspace = workspace.resolve()
    installation_root = installation_root.resolve()

    if workspace_input.is_symlink():
        raise PreflightError("symlink_workspace", "workspace root must not be a symlink")

    try:
        workspace.relative_to(installation_root)
    except ValueError:
        raise PreflightError(
            "outside_installation_root",
            "workspace is outside installation root",
        ) from None
    checks.append("root_containment")

    if not workspace.is_dir():
        raise PreflightError("not_git_worktree", "workspace is not a directory")

    try:
        resolve_git_workspace(workspace, workspace)
    except GitWorkspaceEvidenceError:
        raise PreflightError("not_git_worktree", "workspace is not a git worktree") from None
    checks.append("git_worktree")

    if expected_head:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
        if head != expected_head:
            raise PreflightError("head_drift", "HEAD does not match expected-head")
        checks.append("expected_head")

    from flow_engine.providers.host_runner import validate_write_set

    try:
        validate_write_set(write_set, workspace)
    except (PermissionError, ValueError) as exc:
        raise PreflightError("invalid_write_set", "write_set validation failed") from exc
    checks.append("write_set")

    git_dir = resolve_git_dir(workspace)
    forbidden = collect_forbidden_path_literals(
        installation_root=installation_root,
        workspace=workspace,
        git_dir=git_dir,
    )
    task_hits = scan_task_for_absolute_paths(task_text, forbidden_substrings=forbidden)
    if task_hits:
        raise PreflightError("task_absolute_path", "task file contains absolute paths")

    try:
        resolve_profile_authority(pins, execution_profile)
    except ProfileConflictError as exc:
        raise PreflightError("profile_conflict", "execution profile authority conflict") from exc
    checks.append("profile")

    tokens = privacy_tokens(installation_root, workspace, git_dir)
    return {
        "status": "ok",
        "checks": checks,
        "installation_root_id": tokens["installation_root_id"],
        "workspace_token": tokens["workspace_token"],
        "git_dir_token": tokens["git_dir_token"],
    }


def register_interrupt_handler(
    lock: WorktreeLockHandle | None,
    evidence_dir: Path,
    root: Path,
    run_id: str,
) -> None:
    def _handle(signum: int, _frame: object) -> None:
        atomic_write_json(
            evidence_dir / "monitor.json",
            {
                "run_id": run_id,
                "phase": "interrupted",
                "evidence_dir_rel": evidence_dir_rel(root, evidence_dir),
                "auto_retry": False,
            },
        )
        if lock is not None:
            lock.release()
        remove_ephemeral_workspace_locator(root, run_id)
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)


def register_lock_cleanup(lock: WorktreeLockHandle, root: Path, run_id: str) -> None:
    def _cleanup() -> None:
        lock.release()
        remove_ephemeral_workspace_locator(root, run_id)

    atexit.register(_cleanup)
