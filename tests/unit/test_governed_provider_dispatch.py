"""Governed workspace dispatch operator surface tests (deterministic, no paid providers)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Callable

import pytest
from scripts.governed_provider_dispatch import run_governed_dispatch
from scripts.lib.governed_provider_runtime import (
    GOVERNED_DISPATCH_REL,
    PreflightError,
    ProfileConflictError,
    acquire_worktree_lock,
    assert_no_private_paths_in_value,
    atomic_write_json,
    collect_forbidden_path_literals,
    resolve_profile_authority,
    run_workspace_preflight,
    scan_task_for_absolute_paths,
    start_ephemeral_host_runner,
)
from scripts.provider_live_acceptance import build_binding
from tests.unit.test_provider_host_runner import _fake_cli

from flow_engine.providers.cli_registry import (
    EXECUTION_PROFILE_ACCEPTANCE,
    EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _init_clean_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "-c", "user.email=t@test", "-c", "user.name=t", "commit", "--allow-empty", "-m", "init")
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _cursor_pins(profile: str = EXECUTION_PROFILE_CURSOR_IMPLEMENTATION) -> dict[str, str]:
    return {
        "ORCH_PROVIDER_MODEL": "composer-2.5",
        "ORCH_PROVIDER_ALLOWED_MODELS": "composer-2.5",
        "ORCH_PROVIDER_CLI_VERSION": "2026.08.04-aaa8809",
        "ORCH_PROVIDER_PROFILE": profile,
    }


def _install_cursor_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    exe = _fake_cli(tmp_path, "cursor")
    monkeypatch.setenv("ORCH_PROVIDER_EXECUTABLE_CURSOR", str(exe))
    return exe


def test_profile_authority_rejects_pins_mismatch() -> None:
    with pytest.raises(ProfileConflictError):
        resolve_profile_authority(
            {"ORCH_PROVIDER_PROFILE": EXECUTION_PROFILE_CURSOR_IMPLEMENTATION},
            EXECUTION_PROFILE_ACCEPTANCE,
        )
    with pytest.raises(ProfileConflictError):
        resolve_profile_authority(
            {"ORCH_PROVIDER_PROFILE": EXECUTION_PROFILE_ACCEPTANCE},
            EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        )


def test_profile_authority_accepts_matching_or_absent_pins() -> None:
    assert resolve_profile_authority({}, EXECUTION_PROFILE_ACCEPTANCE) == EXECUTION_PROFILE_ACCEPTANCE
    assert resolve_profile_authority(
        {"ORCH_PROVIDER_PROFILE": EXECUTION_PROFILE_ACCEPTANCE},
        EXECUTION_PROFILE_ACCEPTANCE,
    ) == EXECUTION_PROFILE_ACCEPTANCE


def _short_orch_root(name: str) -> Path:
    root = Path("/tmp") / f"ogwd-{name}-{os.getpid()}"
    root.mkdir(parents=True, exist_ok=True)
    return root


def test_preflight_rejects_non_git_directory(tmp_path: Path) -> None:
    install = tmp_path / "install"
    install.mkdir()
    nogit = install / "nogit"
    nogit.mkdir()
    with pytest.raises(PreflightError) as exc:
        run_workspace_preflight(
            root=tmp_path,
            workspace=nogit,
            installation_root=install,
            write_set=["src/foo.py"],
            task_text="do work",
            pins=_cursor_pins(),
            execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        )
    assert exc.value.code == "not_git_worktree"


def test_preflight_rejects_dirty_worktree(tmp_path: Path) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    (repo / "dirty.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PreflightError) as exc:
        run_workspace_preflight(
            root=tmp_path,
            workspace=repo,
            installation_root=install,
            write_set=["src/foo.py"],
            task_text="do work",
            pins=_cursor_pins(),
            execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        )
    assert exc.value.code == "dirty_worktree"


def test_preflight_rejects_outside_installation_root(tmp_path: Path) -> None:
    install = tmp_path / "install"
    install.mkdir()
    outside = tmp_path / "outside"
    _init_clean_repo(outside)
    with pytest.raises(PreflightError) as exc:
        run_workspace_preflight(
            root=tmp_path,
            workspace=outside,
            installation_root=install,
            write_set=["src/foo.py"],
            task_text="do work",
            pins=_cursor_pins(),
            execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        )
    assert exc.value.code == "outside_installation_root"


def test_preflight_rejects_symlink_workspace_root(tmp_path: Path) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    link = install / "link"
    link.symlink_to(repo, target_is_directory=True)
    with pytest.raises(PreflightError) as exc:
        run_workspace_preflight(
            root=tmp_path,
            workspace=link,
            installation_root=install,
            write_set=["src/foo.py"],
            task_text="do work",
            pins=_cursor_pins(),
            execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        )
    assert exc.value.code == "symlink_workspace"


def test_preflight_rejects_task_absolute_path(tmp_path: Path) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    with pytest.raises(PreflightError) as exc:
        run_workspace_preflight(
            root=tmp_path,
            workspace=repo,
            installation_root=install,
            write_set=["src/foo.py"],
            task_text=f"edit {repo}/secret.py",
            pins=_cursor_pins(),
            execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        )
    assert exc.value.code == "task_absolute_path"


def test_worktree_lock_blocks_second_dispatch(tmp_path: Path) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    root = tmp_path / "orch"
    root.mkdir()
    ev1 = root / GOVERNED_DISPATCH_REL / "run-a"
    ev1.mkdir(parents=True)
    ev2 = root / GOVERNED_DISPATCH_REL / "run-b"
    ev2.mkdir(parents=True)
    first = acquire_worktree_lock(
        root=root,
        installation_root=install,
        workspace=repo,
        run_id="run-a",
        evidence_dir=ev1,
    )
    with pytest.raises(PreflightError) as exc:
        acquire_worktree_lock(
            root=root,
            installation_root=install,
            workspace=repo,
            run_id="run-b",
            evidence_dir=ev2,
        )
    assert exc.value.code == "worktree_locked"
    first.release()


def test_ephemeral_host_runner_socket_under_evidence_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_cursor_executable(tmp_path, monkeypatch)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binding = build_binding(
        "cursor",
        root=workspace,
        pins=_cursor_pins(),
        run_dir=evidence,
        execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
    )
    _, thread, socket_path, _ = start_ephemeral_host_runner(binding, evidence)
    assert str(socket_path.resolve()).startswith(str(evidence.resolve()))
    thread.join(timeout=1)


def test_atomic_write_json_no_partial_file(tmp_path: Path) -> None:
    target = tmp_path / "monitor.json"
    atomic_write_json(target, {"phase": "preflight", "run_id": "x"})
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["phase"] == "preflight"
    assert not (tmp_path / "monitor.json.tmp").exists()


def test_scan_task_uses_fixture_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    forbidden = collect_forbidden_path_literals(
        installation_root=tmp_path,
        workspace=workspace,
        git_dir=workspace,
    )
    hits = scan_task_for_absolute_paths(
        f"open {workspace}/file.py",
        forbidden_substrings=forbidden,
    )
    assert hits


def test_no_private_paths_in_durable_json(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    forbidden = collect_forbidden_path_literals(
        installation_root=tmp_path,
        workspace=workspace,
        git_dir=workspace,
    )
    safe = {"run_id": "test", "evidence_dir_rel": ".tmp/governed-provider-dispatch/test"}
    assert_no_private_paths_in_value(safe, forbidden)
    with pytest.raises(ValueError, match="private path"):
        assert_no_private_paths_in_value({"bad": str(workspace)}, forbidden)


def _mock_dispatch_complete(
    workspace: Path,
    write_paths: list[str],
) -> Callable[..., dict[str, object]]:
    def _hook(**kwargs: object) -> dict[str, object]:
        for rel in write_paths:
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("changed\n", encoding="utf-8")
        return {
            "invoke_result": {
                "outcome": "complete",
                "exit_code": 0,
                "provider_call_id": "call-mock-1",
                "write_set_validation": "pass",
            },
            "settle": {"status": "applied"},
        }

    return _hook


def test_governed_dispatch_declared_write_set_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "allowed.py").write_text("a=1\n", encoding="utf-8")
    _git(repo, "add", "src/allowed.py")
    _git(repo, "-c", "user.email=t@test", "-c", "user.name=t", "commit", "-m", "seed")
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("declared")

    result = run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/allowed.py"],
        task_text="update allowed file",
        run_id="test-declared-pass",
        pins=_cursor_pins(),
        dispatch_hook=_mock_dispatch_complete(repo, ["src/allowed.py"]),
    )
    assert result.summary["write_set_validation"] == "pass"
    assert result.summary["workspace_mutations_detected"] is True


def test_governed_dispatch_undeclared_mutation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("undeclared")

    result = run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/allowed.py"],
        task_text="sneaky edit",
        run_id="test-undeclared-fail",
        pins=_cursor_pins(),
        dispatch_hook=_mock_dispatch_complete(repo, ["other.py"]),
    )
    assert result.outcome == "write_set_fail"
    assert result.summary["write_set_validation"] == "fail"


def test_monitor_json_before_coordinator_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("monitor")
    seen: list[str] = []

    def _track_create_run(conn, **kwargs: object) -> dict[str, object]:
        monitor = orch_root / GOVERNED_DISPATCH_REL / "test-monitor-order" / "monitor.json"
        assert monitor.is_file()
        seen.append(json.loads(monitor.read_text(encoding="utf-8"))["phase"])
        from flow_engine.application.runtime_service import create_run as real_create_run

        return real_create_run(conn, **kwargs)

    monkeypatch.setattr(
        "scripts.governed_provider_dispatch.create_run",
        _track_create_run,
    )
    run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/foo.py"],
        task_text="task",
        run_id="test-monitor-order",
        pins=_cursor_pins(),
        dispatch_hook=_mock_dispatch_complete(repo, []),
    )
    assert seen[0] == "dispatching"


def test_no_auto_redispatch_on_outcome_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("noretry")
    dispatch_calls = 0

    def _hook(**kwargs: object) -> dict[str, object]:
        return {
            "invoke_result": {"outcome": "outcome_unknown"},
            "settle": {"status": "applied"},
        }

    def _count_dispatch(conn, **kwargs: object) -> dict[str, object]:
        nonlocal dispatch_calls
        dispatch_calls += 1
        from flow_engine.application.runtime_service import dispatch_provider_call as real

        return real(conn, **kwargs)

    monkeypatch.setattr(
        "scripts.governed_provider_dispatch.dispatch_provider_call",
        _count_dispatch,
    )
    result = run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/foo.py"],
        task_text="task",
        run_id="test-no-retry",
        pins=_cursor_pins(),
        dispatch_hook=_hook,
    )
    assert dispatch_calls == 1
    monitor = json.loads(
        (result.evidence_dir / "monitor.json").read_text(encoding="utf-8")
    )
    assert monitor["auto_retry"] is False


def test_durable_artifacts_exclude_fixture_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("t24")
    forbidden = collect_forbidden_path_literals(
        installation_root=install,
        workspace=repo,
        git_dir=repo,
    )
    result = run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/foo.py"],
        task_text="task",
        run_id="test-t24",
        pins=_cursor_pins(),
        dispatch_hook=_mock_dispatch_complete(repo, []),
    )
    for path in result.evidence_dir.glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert_no_private_paths_in_value(payload, forbidden)


def test_governed_dispatch_does_not_use_host_runner_main_entry() -> None:
    import scripts.governed_provider_dispatch as gpd

    source = Path(gpd.__file__).read_text(encoding="utf-8")
    assert "host_runner_main" not in source
    assert "ORCH_PROVIDER_PROFILE" not in source or "os.environ" not in source
