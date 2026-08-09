"""Acceptance runtime harness guards (ephemeral workspace, profile authority)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from scripts.lib.governed_provider_runtime import start_ephemeral_host_runner
from scripts.provider_live_acceptance import build_binding
from scripts.provider_runtime_acceptance import run_provider_runtime_acceptance
from tests.unit.test_provider_host_runner import _fake_cli

from flow_engine.providers.cli_registry import EXECUTION_PROFILE_ACCEPTANCE


def _codex_pins() -> dict[str, str]:
    return {
        "ORCH_PROVIDER_MODEL": "gpt-5.6-sol",
        "ORCH_PROVIDER_ALLOWED_MODELS": "gpt-5.6-sol",
        "ORCH_PROVIDER_CLI_VERSION": "0.146.0",
        "ORCH_PROVIDER_PROFILE": EXECUTION_PROFILE_ACCEPTANCE,
    }


def test_runtime_acceptance_binding_is_acceptance_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path("/tmp") / f"ogwd-runtime-{os.getpid()}"
    root.mkdir(parents=True, exist_ok=True)
    pins_path = root / ".local" / "provider" / "codex.pins.env"
    pins_path.parent.mkdir(parents=True)
    pins_path.write_text(
        "\n".join(f"{k}={v}" for k, v in _codex_pins().items()) + "\n",
        encoding="utf-8",
    )
    codex_bin = _fake_cli(tmp_path, "codex")
    monkeypatch.setenv("ORCH_PROVIDER_EXECUTABLE_CODEX", str(codex_bin))

    class FakeRunner:
        def handshake(self) -> dict[str, object]:
            return {
                "snapshot": {
                    "resolved_model": "gpt-5.6-sol",
                    "adapter_version": "0.1",
                    "execution_profile": EXECUTION_PROFILE_ACCEPTANCE,
                },
                "snapshot_digest": "digest-acceptance",
            }

        def invoke(self, packet: dict[str, object]) -> dict[str, object]:
            return {
                "outcome": "complete",
                "exit_code": 0,
                "provider_call_id": "call-1",
                "redacted_output": '{"type":"result","result":"ACCEPTANCE_OK"}',
            }

    monkeypatch.setattr(
        "flow_engine.providers.host_runner.HostRunner",
        lambda binding: FakeRunner(),
    )
    monkeypatch.setattr(
        "scripts.provider_runtime_acceptance.execute_coordinator_socket_delivery",
        lambda **kwargs: {
            "invoke_result": {
                "outcome": "complete",
                "exit_code": 0,
                "provider_call_id": "call-1",
                "redacted_output": '{"type":"result","result":"ACCEPTANCE_OK"}',
            },
            "settle": {"status": "applied"},
        },
    )

    outcome = run_provider_runtime_acceptance(
        "codex",
        root=root,
        run_dir=root / ".tmp" / "runtime-test",
    )
    workspace = outcome.evidence_dir / "workspace"
    assert workspace.is_dir()
    assert str(workspace.resolve()).startswith(
        str((root / ".tmp" / "runtime-test" / "codex").resolve())
    )
    summary = json.loads((outcome.evidence_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["actual"]["acceptance_checks"]["outcome_complete"] is True


def test_ephemeral_socket_lives_under_evidence_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_bin = _fake_cli(tmp_path, "codex")
    monkeypatch.setenv("ORCH_PROVIDER_EXECUTABLE_CODEX", str(codex_bin))
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binding = build_binding(
        "codex",
        root=workspace,
        pins=_codex_pins(),
        run_dir=evidence,
        execution_profile=EXECUTION_PROFILE_ACCEPTANCE,
    )
    _, thread, socket_path, _ = start_ephemeral_host_runner(binding, evidence)
    assert str(socket_path.resolve()).startswith(str(evidence.resolve()))
    thread.join(timeout=1)
