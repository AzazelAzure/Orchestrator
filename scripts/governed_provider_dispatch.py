#!/usr/bin/env python3
"""Governed repository-workspace provider dispatch (installation-local operator surface).

Selects an existing clean Git worktree, binds ProviderBinding.workspace_root to it,
runs coordinator lifecycle + credit reservation/settlement + ephemeral in-process
HostRunner socket delivery. Not for acceptance probes — use
provider_runtime_acceptance.py for AM-04/05/06 acceptance-only runs.

Absolute workspace and task-file paths never enter durable packets or evidence JSON.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from scripts.lib.governed_provider_runtime import (  # noqa: E402
    GOVERNED_DISPATCH_REL,
    MONITOR_POLL_PATHS,
    PreflightError,
    WorktreeLockHandle,
    acquire_worktree_lock,
    assert_no_private_paths_in_value,
    collect_forbidden_path_literals,
    ephemeral_socket_placement_valid,
    evidence_dir_rel,
    execute_coordinator_socket_delivery,
    persist_durable_json,
    register_interrupt_handler,
    register_lock_cleanup,
    release_ephemeral_host_runner,
    remove_ephemeral_workspace_locator,
    resolve_git_dir,
    run_workspace_preflight,
    sanitize_durable_text,
    start_ephemeral_host_runner,
    write_ephemeral_workspace_locator,
)
from scripts.provider_live_acceptance import build_binding, load_env_file  # noqa: E402

from flow_engine.application import ensure_queue, init_project, submit_work  # noqa: E402
from flow_engine.application.credit_service import credit_usage  # noqa: E402
from flow_engine.application.runtime_service import (  # noqa: E402
    claim_attempt,
    create_run,
    dispatch_provider_call,
)
from flow_engine.control_plane.bootstrap import bootstrap_test_principals  # noqa: E402
from flow_engine.coordinator import StateCoordinator, SystemTestGrant  # noqa: E402
from flow_engine.domain.states import PrincipalRole, Surface  # noqa: E402
from flow_engine.persistence import Kernel  # noqa: E402
from flow_engine.persistence.transactions import transaction  # noqa: E402
from flow_engine.providers.cli_registry import EXECUTION_PROFILE_CURSOR_IMPLEMENTATION  # noqa: E402
from flow_engine.providers.git_workspace_evidence import (  # noqa: E402
    capture_git_baseline,
    diff_against_git_baseline,
    validate_paths_against_write_set,
)
from flow_engine.providers.host_runner import (  # noqa: E402
    HostRunnerServer,
    canonical_invocation_packet,
    validate_write_set,
)

V1_IMPLEMENTATION_PROFILES = frozenset({EXECUTION_PROFILE_CURSOR_IMPLEMENTATION})


@dataclass(frozen=True)
class GovernedDispatchResult:
    run_id: str
    evidence_dir: Path
    outcome: str
    summary: dict[str, Any]


def default_run_id() -> str:
    return datetime.now(UTC).strftime("governed-%Y%m%dT%H%M%SZ")


def build_task_packet(task_text: str, write_set: list[str], provider: str) -> dict[str, Any]:
    return canonical_invocation_packet({
        "objective": task_text.strip(),
        "write_set": write_set,
        "sensitivity": "internal",
        "allowed_providers": [provider],
    })


def credit_snapshot(conn, *, run_id: str, invocation_id: str) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT kind, units, provider, created_at
        FROM credit_entries
        WHERE invocation_id = ?
        ORDER BY created_at
        """,
        (invocation_id,),
    ).fetchall()
    usage = credit_usage(conn, run_id)
    provider = rows[0]["provider"] if rows else None
    provider_usage = usage["by_provider"].get(
        provider or "",
        {"consumed": 0, "open_reservations": 0},
    )
    return {
        "entries": [dict(row) for row in rows],
        "reservation_count": sum(1 for row in rows if row["kind"] == "reservation"),
        "settlement_count": sum(1 for row in rows if row["kind"] == "settlement"),
        "open_reservations": provider_usage.get("open_reservations", 0),
        "consumed": provider_usage.get("consumed", 0),
    }


def _record_preflight_failure(
    evidence_dir: Path,
    forbidden_literals: tuple[str, ...],
    *,
    code: str,
    message: str,
    run_id: str,
) -> None:
    preflight_payload = {
        "status": "failed",
        "code": code,
        "error": sanitize_durable_text(message, forbidden_literals),
    }
    summary_payload = {
        "run_id": run_id,
        "outcome": "preflight_failed",
        "error_code": code,
        "detached_safe": True,
        "auto_retry": False,
    }
    persist_durable_json(evidence_dir / "preflight.json", preflight_payload, forbidden_literals)
    persist_durable_json(evidence_dir / "summary.json", summary_payload, forbidden_literals)


def run_governed_dispatch(
    *,
    root: Path,
    workspace: Path,
    installation_root: Path,
    provider: str,
    profile: str,
    write_set: list[str],
    task_text: str,
    run_id: str,
    expected_head: str | None = None,
    pins: dict[str, str],
    dispatch_hook: Callable[..., dict[str, Any]] | None = None,
) -> GovernedDispatchResult:
    workspace_input = workspace
    installation_root = installation_root.resolve()
    evidence_dir = root / GOVERNED_DISPATCH_REL / run_id
    evidence_dir.mkdir(parents=True, exist_ok=True)
    early_forbidden = collect_forbidden_path_literals(
        installation_root=installation_root,
        workspace=installation_root,
        git_dir=installation_root,
    )

    monitor_payload = {
        "run_id": run_id,
        "phase": "preflight",
        "evidence_dir_rel": evidence_dir_rel(root, evidence_dir),
        "poll_paths": list(MONITOR_POLL_PATHS),
        "detached_client_note": (
            "Client disconnect is not provider failure; poll monitor.json in evidence_dir."
        ),
        "auto_retry": False,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    persist_durable_json(evidence_dir / "monitor.json", monitor_payload, early_forbidden)
    stdout_line = {
        "run_id": run_id,
        "evidence_dir_rel": evidence_dir_rel(root, evidence_dir),
        "monitor_rel": f"{evidence_dir_rel(root, evidence_dir)}/monitor.json",
    }
    assert_no_private_paths_in_value(stdout_line, early_forbidden)
    print(json.dumps(stdout_line, sort_keys=True))

    if workspace_input.is_symlink():
        _record_preflight_failure(
            evidence_dir,
            early_forbidden,
            code="symlink_workspace",
            message="workspace root must not be a symlink",
            run_id=run_id,
        )
        raise PreflightError("symlink_workspace", "workspace root must not be a symlink")

    workspace = workspace_input.resolve()
    forbidden_literals = early_forbidden
    lock: WorktreeLockHandle | None = None
    server: HostRunnerServer | None = None
    server_thread: threading.Thread | None = None

    try:
        forbidden_literals = collect_forbidden_path_literals(
            installation_root=installation_root,
            workspace=workspace,
            git_dir=resolve_git_dir(workspace),
        )

        write_ephemeral_workspace_locator(root, run_id, workspace)
        preflight = run_workspace_preflight(
            root=root,
            workspace=workspace,
            installation_root=installation_root,
            write_set=write_set,
            task_text=task_text,
            pins=pins,
            execution_profile=profile,
            expected_head=expected_head,
        )
        persist_durable_json(evidence_dir / "preflight.json", preflight, forbidden_literals)

        if profile not in V1_IMPLEMENTATION_PROFILES:
            raise PreflightError("invalid_profile", f"profile {profile!r} not supported in v1")

        task_packet = build_task_packet(task_text, write_set, provider)
        lock = acquire_worktree_lock(
            root=root,
            installation_root=installation_root,
            workspace=workspace,
            run_id=run_id,
            evidence_dir=evidence_dir,
        )
        register_lock_cleanup(lock, root, run_id)
        register_interrupt_handler(lock, evidence_dir, root, run_id)

        baseline = capture_git_baseline(workspace, workspace)
        persist_durable_json(
            evidence_dir / "baseline.json",
            {
                "baseline_digest": baseline.baseline_digest,
                "baseline_head": baseline.baseline_head,
                "baseline_untracked_count": len(baseline.baseline_untracked),
            },
            forbidden_literals,
        )

        binding = build_binding(
            provider,
            root=workspace,
            pins=pins,
            run_dir=evidence_dir,
            execution_profile=profile,
        )
        if binding.execution_profile != profile or binding.acceptance_mode:
            raise PreflightError(
                "profile_conflict",
                "effective binding profile mismatch",
            )

        persist_durable_json(
            evidence_dir / "monitor.json",
            {
                **monitor_payload,
                "phase": "dispatching",
                "lock_owner_run_id": run_id,
                "updated_at": datetime.now(UTC).isoformat(),
            },
            forbidden_literals,
        )

        server, server_thread, socket_path, binding = start_ephemeral_host_runner(binding, evidence_dir)
        if not ephemeral_socket_placement_valid(socket_path, evidence_dir):
            raise RuntimeError("ephemeral socket path placement is invalid")

        db_path = evidence_dir / "runtime.db"
        kernel = Kernel.init(db_path)
        try:
            with transaction(kernel.connection):
                init_project(kernel.connection, name="governed-dispatch", actor="governed")
                ensure_queue(kernel.connection, name="default")
                bootstrap_test_principals(kernel.connection)
                item = submit_work(
                    kernel.connection,
                    queue_name="default",
                    payload={"governed_dispatch": True, "provider": provider},
                    actor="governed",
                )
                grant = SystemTestGrant(
                    grant_id=f"governed-{provider}-{run_id[:16]}",
                    principal_id=f"worker.provider.{provider}",
                    role=PrincipalRole.WORKER,
                    surfaces=(Surface.WORKER, Surface.TEST),
                    providers=(provider,),
                    budget_scope_id=f"governed-{run_id}",
                )
                created = create_run(
                    kernel.connection,
                    work_item_id=item["id"],
                    provider=provider,
                    grant=grant,
                    actor=f"worker.provider.{provider}",
                    packet=task_packet,
                )
                run_row_id = created["run"]["id"]
                claim_attempt(
                    kernel.connection,
                    run_id=run_row_id,
                    actor=f"worker.provider.{provider}",
                )
                dispatched = dispatch_provider_call(
                    kernel.connection,
                    attempt_id=created["attempt"]["id"],
                    actor=f"worker.provider.{provider}",
                    payload=task_packet,
                    delivery_mode="async",
                )

            invocation_id = dispatched["invocation"]["id"]
            attempt_id = dispatched["attempt"]["id"]
            job_id = dispatched["delivery"]["delivery_job_id"]
            credit_before = credit_snapshot(
                kernel.connection, run_id=run_row_id, invocation_id=invocation_id
            )
            persist_durable_json(
                evidence_dir / "credit_before_dispatch.json", credit_before, forbidden_literals
            )

            persist_durable_json(
                evidence_dir / "monitor.json",
                {
                    **monitor_payload,
                    "phase": "provider_running",
                    "lock_owner_run_id": run_id,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
                forbidden_literals,
            )

            coord = StateCoordinator(kernel.connection)
            if dispatch_hook is not None:
                delivery_trace = dispatch_hook(
                    coord=coord,
                    provider=provider,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    socket_path=socket_path,
                    host_token=binding.auth_token,
                )
            else:
                delivery_trace = execute_coordinator_socket_delivery(
                    coord=coord,
                    provider=provider,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    socket_path=socket_path,
                    host_token=binding.auth_token,
                )
            persist_durable_json(
                evidence_dir / "coordinator_delivery.json", delivery_trace, forbidden_literals
            )

            persist_durable_json(
                evidence_dir / "monitor.json",
                {
                    **monitor_payload,
                    "phase": "settling",
                    "lock_owner_run_id": run_id,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
                forbidden_literals,
            )

            credit_after = credit_snapshot(
                kernel.connection, run_id=run_row_id, invocation_id=invocation_id
            )
            persist_durable_json(
                evidence_dir / "credit_after_settle.json", credit_after, forbidden_literals
            )

            invoke_result = delivery_trace.get("invoke_result") or {}
            write_evidence = invoke_result.get("write_evidence") or {}
            normalized_write_set = validate_write_set(write_set, workspace)
            post_diff = diff_against_git_baseline(baseline, workspace)
            launcher_validation = validate_paths_against_write_set(
                post_diff["changed_paths"],
                normalized_write_set,
                outside_workspace_paths=post_diff["outside_workspace_paths"],
            )
            write_set_validation = launcher_validation["write_set_validation"]
            if write_evidence.get("write_set_validation") == "fail":
                write_set_validation = "fail"
            outcome = str(invoke_result.get("outcome") or "error")
            if write_set_validation == "fail":
                outcome = "write_set_fail"

            summary = {
                "run_id": run_id,
                "outcome": outcome,
                "execution_profile": profile,
                "write_set_validation": write_set_validation,
                "changed_paths": post_diff["changed_paths"],
                "outside_workspace_paths": post_diff["outside_workspace_paths"],
                "workspace_mutations_detected": bool(post_diff["changed_paths"]),
                "credit_settlement": {
                    "reservation_count": credit_after["reservation_count"],
                    "settlement_count": credit_after["settlement_count"],
                    "open_reservations": credit_after["open_reservations"],
                },
                "detached_safe": True,
                "auto_retry": False,
            }
            persist_durable_json(evidence_dir / "summary.json", summary, forbidden_literals)
            persist_durable_json(
                evidence_dir / "monitor.json",
                {
                    **monitor_payload,
                    "phase": "terminal",
                    "lock_owner_run_id": run_id,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
                forbidden_literals,
            )

            return GovernedDispatchResult(
                run_id=run_id,
                evidence_dir=evidence_dir,
                outcome=outcome,
                summary=summary,
            )
        finally:
            kernel.close()
    except PreflightError as exc:
        _record_preflight_failure(
            evidence_dir,
            forbidden_literals,
            code=exc.code,
            message=str(exc),
            run_id=run_id,
        )
        raise
    except Exception as exc:  # noqa: BLE001
        error_summary = {
            "run_id": run_id,
            "outcome": "error",
            "error_type": type(exc).__name__,
            "error": sanitize_durable_text(str(exc), forbidden_literals),
            "detached_safe": True,
            "auto_retry": False,
        }
        persist_durable_json(evidence_dir / "summary.json", error_summary, forbidden_literals)
        raise
    finally:
        if lock is not None:
            lock.release()
        remove_ephemeral_workspace_locator(root, run_id)
        if server is not None and server_thread is not None:
            release_ephemeral_host_runner(server, server_thread)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Repository implementation campaigns use this script, not "
            "provider_runtime_acceptance.py (acceptance-only AM probes)."
        ),
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--installation-root", type=Path, required=True)
    parser.add_argument("--provider", default="cursor", choices=("cursor",))
    parser.add_argument(
        "--profile",
        default=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
    )
    parser.add_argument("--write-set", nargs="+", required=True)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--expected-head", default=None)
    parser.add_argument("--task-file", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.resolve()
    run_id = args.run_id or default_run_id()
    pins_path = root / ".local" / "provider" / f"{args.provider}.pins.env"
    pins = load_env_file(pins_path)
    task_text = args.task_file.read_text(encoding="utf-8")
    try:
        result = run_governed_dispatch(
            root=root,
            workspace=args.workspace,
            installation_root=args.installation_root,
            provider=args.provider,
            profile=args.profile,
            write_set=list(args.write_set),
            task_text=task_text,
            run_id=run_id,
            expected_head=args.expected_head,
            pins=pins,
        )
        print(json.dumps({"outcome": result.outcome, "run_id": result.run_id}, sort_keys=True))
        return 0 if result.outcome == "complete" else 1
    except PreflightError:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
