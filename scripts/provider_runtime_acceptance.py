#!/usr/bin/env python3
"""Provider runtime acceptance — AM-04/05/06 through coordinator/worker_delivery path.

Acceptance-only: isolated empty read-only workspace, execution_profile=acceptance.
Not for repository implementation campaigns — use governed_provider_dispatch.py.

Real Codex/Cursor/Claude calls via HostRunner socket bound into StateCoordinator
commands (preflight → snapshot pin → prepare → invoke → settle) with credit
reservation and settlement. Not host-runner-only direct invoke.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from scripts.lib.governed_provider_runtime import (  # noqa: E402
    atomic_write_json,
    ephemeral_socket_placement_valid,
    execute_coordinator_socket_delivery,
    release_ephemeral_host_runner,
    start_ephemeral_host_runner,
)
from scripts.provider_live_acceptance import (  # noqa: E402
    acceptance_checks,
    acceptance_success,
    acceptance_task_packet,
    build_binding,
    load_env_file,
)

from flow_engine.application import ensure_queue, init_project, submit_work  # noqa: E402
from flow_engine.application.credit_service import credit_usage  # noqa: E402
from flow_engine.application.runtime_service import (  # noqa: E402
    claim_attempt,
    create_run,
    dispatch_provider_call,
)
from flow_engine.control_plane.bootstrap import bootstrap_test_principals  # noqa: E402
from flow_engine.coordinator import (  # noqa: E402
    StateCoordinator,
    SystemTestGrant,
)
from flow_engine.domain.states import PrincipalRole, Surface  # noqa: E402
from flow_engine.persistence import Kernel  # noqa: E402
from flow_engine.persistence.transactions import transaction  # noqa: E402
from flow_engine.providers.cli_registry import EXECUTION_PROFILE_ACCEPTANCE  # noqa: E402
from flow_engine.providers.host_runner import redact  # noqa: E402

DEFAULT_PROVIDERS = ("codex", "cursor", "claude")
ACCEPTANCE_MATRIX = {"codex": "AM-04", "cursor": "AM-05", "claude": "AM-06"}


from flow_engine.providers.host_runner import canonical_invocation_packet  # noqa: E402


def governed_acceptance_packet(provider: str) -> dict[str, Any]:
    base = acceptance_task_packet(provider)
    return canonical_invocation_packet({
        **base,
        "sensitivity": "internal",
        "allowed_providers": [provider],
    })


@dataclass(frozen=True)
class ProviderRuntimeOutcome:
    provider: str
    matrix_id: str
    success: bool
    expected: dict[str, Any]
    actual: dict[str, Any]
    evidence_dir: Path
    error: str | None = None


def write_json(path: Path, payload: Any) -> None:
    atomic_write_json(path, payload)


def default_run_id() -> str:
    return datetime.now(UTC).strftime("runtime-%Y%m%dT%H%M%SZ")


def expected_am_bar(provider: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "matrix_id": ACCEPTANCE_MATRIX[provider],
        "coordinator_path": True,
        "credit_reserved_before_dispatch": True,
        "credit_settled_after_complete": True,
        "run_status_complete": True,
        "acceptance_checks": {
            "outcome_complete": True,
            "exit_code_zero": True,
            "not_reconciliation_required": True,
            "acceptance_token_present": True,
            "terminal_identity_present": True,
        },
    }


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


def pins_available(root: Path, provider: str) -> bool:
    return (root / ".local" / "provider" / f"{provider}.pins.env").is_file()


def run_provider_runtime_acceptance(
    provider: str,
    *,
    root: Path,
    run_dir: Path,
) -> ProviderRuntimeOutcome:
    matrix_id = ACCEPTANCE_MATRIX[provider]
    evidence_dir = run_dir / provider
    evidence_dir.mkdir(parents=True, exist_ok=True)
    expected = expected_am_bar(provider)

    pins_path = root / ".local" / "provider" / f"{provider}.pins.env"
    if not pins_path.is_file():
        actual = {"error": f"missing pins: {pins_path}", "passed": False}
        write_json(evidence_dir / "summary.json", {"provider": provider, **actual})
        return ProviderRuntimeOutcome(
            provider=provider,
            matrix_id=matrix_id,
            success=False,
            expected=expected,
            actual=actual,
            evidence_dir=evidence_dir,
            error=f"missing pins: {pins_path}",
        )

    provider_workspace = evidence_dir / "workspace"
    provider_workspace.mkdir(parents=True, exist_ok=True)
    server = None
    server_thread = None

    try:
        pins = load_env_file(pins_path)
        binding = build_binding(
            provider,
            root=provider_workspace,
            pins=pins,
            run_dir=evidence_dir,
            execution_profile=EXECUTION_PROFILE_ACCEPTANCE,
        )
        if binding.execution_profile != EXECUTION_PROFILE_ACCEPTANCE or not binding.acceptance_mode:
            raise PermissionError("acceptance harness requires execution_profile=acceptance")
        server, server_thread, socket_path, binding = start_ephemeral_host_runner(
            binding, evidence_dir
        )
        if not ephemeral_socket_placement_valid(socket_path, evidence_dir):
            raise PermissionError("acceptance socket placement is invalid")

        db_path = evidence_dir / "runtime.db"
        kernel = Kernel.init(db_path)
        try:
            with transaction(kernel.connection):
                init_project(kernel.connection, name="acceptance", actor="acceptance")
                ensure_queue(kernel.connection, name="default")
                bootstrap_test_principals(kernel.connection)
                item = submit_work(
                    kernel.connection,
                    queue_name="default",
                    payload={"acceptance_probe": True, "provider": provider},
                    actor="acceptance",
                )
                grant = SystemTestGrant(
                    grant_id=f"acceptance-{provider}",
                    principal_id=f"worker.provider.{provider}",
                    role=PrincipalRole.WORKER,
                    surfaces=(Surface.WORKER, Surface.TEST),
                    providers=(provider,),
                    budget_scope_id=f"acceptance-runtime-{provider}",
                )
                task_packet = governed_acceptance_packet(provider)
                created = create_run(
                    kernel.connection,
                    work_item_id=item["id"],
                    provider=provider,
                    grant=grant,
                    actor=f"worker.provider.{provider}",
                    packet=task_packet,
                )
                run_id = created["run"]["id"]
                claim_attempt(
                    kernel.connection,
                    run_id=run_id,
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
                kernel.connection, run_id=run_id, invocation_id=invocation_id
            )
            write_json(evidence_dir / "credit_before_dispatch.json", credit_before)

            coord = StateCoordinator(kernel.connection)
            delivery_trace = execute_coordinator_socket_delivery(
                coord=coord,
                provider=provider,
                job_id=job_id,
                attempt_id=attempt_id,
                socket_path=binding.socket_path,
                host_token=binding.auth_token,
            )
            write_json(evidence_dir / "coordinator_delivery.json", delivery_trace)

            credit_after = credit_snapshot(
                kernel.connection, run_id=run_id, invocation_id=invocation_id
            )
            write_json(evidence_dir / "credit_after_settle.json", credit_after)

            run_row = kernel.connection.execute(
                "SELECT status FROM runtime_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            invoke_result = delivery_trace.get("invoke_result") or {}
            checks = acceptance_checks(invoke_result)
            actual = {
                "provider": provider,
                "matrix_id": matrix_id,
                "coordinator_path": delivery_trace.get("settle", {}).get("status") == "applied",
                "credit_reserved_before_dispatch": credit_before["reservation_count"] >= 1,
                "credit_settled_after_complete": credit_after["settlement_count"] >= 1
                and credit_after["open_reservations"] == 0,
                "run_status_complete": run_row["status"] == "complete",
                "acceptance_checks": checks,
                "credit_before": credit_before,
                "credit_after": credit_after,
                "model": binding.model,
            }
            success = (
                actual["coordinator_path"]
                and actual["credit_reserved_before_dispatch"]
                and actual["credit_settled_after_complete"]
                and actual["run_status_complete"]
                and acceptance_success(invoke_result)
            )
            summary = {
                "provider": provider,
                "matrix_id": matrix_id,
                "expected": expected,
                "actual": actual,
                "passed": success,
                "invocation_id": invocation_id,
                "attempt_id": attempt_id,
                "captured_at": datetime.now(UTC).isoformat(),
            }
            write_json(evidence_dir / "summary.json", summary)
            return ProviderRuntimeOutcome(
                provider=provider,
                matrix_id=matrix_id,
                success=success,
                expected=expected,
                actual=actual,
                evidence_dir=evidence_dir,
            )
        finally:
            kernel.close()
    except Exception as exc:  # noqa: BLE001
        error_summary = {
            "provider": provider,
            "matrix_id": matrix_id,
            "expected": expected,
            "actual": {
                "passed": False,
                "error_type": type(exc).__name__,
                "error": redact(str(exc)),
            },
            "passed": False,
            "captured_at": datetime.now(UTC).isoformat(),
        }
        write_json(evidence_dir / "summary.json", error_summary)
        return ProviderRuntimeOutcome(
            provider=provider,
            matrix_id=matrix_id,
            success=False,
            expected=expected,
            actual=error_summary["actual"],
            evidence_dir=evidence_dir,
            error=str(exc),
        )
    finally:
        if server is not None and server_thread is not None:
            release_ephemeral_host_runner(server, server_thread)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--run-id", default=None)
    parser.add_argument(
        "--provider",
        choices=[*DEFAULT_PROVIDERS, "all"],
        default="all",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.resolve()
    run_id = args.run_id or default_run_id()
    run_dir = root / ".tmp" / "provider-runtime-acceptance" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    providers = list(DEFAULT_PROVIDERS) if args.provider == "all" else [args.provider]
    outcomes: list[ProviderRuntimeOutcome] = []
    for provider in providers:
        if not pins_available(root, provider):
            outcomes.append(
                ProviderRuntimeOutcome(
                    provider=provider,
                    matrix_id=ACCEPTANCE_MATRIX[provider],
                    success=False,
                    expected=expected_am_bar(provider),
                    actual={"passed": False, "error": "pins unavailable"},
                    evidence_dir=run_dir / provider,
                    error="pins unavailable",
                )
            )
            continue
        outcomes.append(
            run_provider_runtime_acceptance(provider, root=root, run_dir=run_dir)
        )

    acceptance_matrix = {
        outcome.matrix_id: {
            "provider": outcome.provider,
            "expected": outcome.expected,
            "actual": outcome.actual,
            "passed": outcome.success,
            "evidence_dir": str(outcome.evidence_dir),
            "error": redact(outcome.error) if outcome.error else None,
        }
        for outcome in outcomes
    }
    run_summary = {
        "run_id": run_id,
        "root": str(root),
        "providers": {
            outcome.provider: {
                "matrix_id": outcome.matrix_id,
                "success": outcome.success,
                "evidence_dir": str(outcome.evidence_dir),
            }
            for outcome in outcomes
        },
        "acceptance_matrix": acceptance_matrix,
        "captured_at": datetime.now(UTC).isoformat(),
    }
    write_json(run_dir / "run_summary.json", run_summary)
    print(json.dumps(run_summary, indent=2))
    return 0 if all(o.success for o in outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
