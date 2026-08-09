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
    CONSERVATIVE_AF_UNIX_PATH_LIMIT,
    GOVERNED_DISPATCH_REL,
    PreflightError,
    ProfileConflictError,
    _cleanup_ephemeral_socket_home,
    acquire_worktree_lock,
    allocate_ephemeral_unix_socket,
    assert_no_private_paths_in_value,
    atomic_write_json,
    collect_forbidden_path_literals,
    ephemeral_socket_placement_valid,
    persist_durable_json,
    release_ephemeral_host_runner,
    resolve_git_dir,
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
from flow_engine.providers.git_workspace_evidence import capture_git_baseline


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


def test_preflight_allows_undeclared_dirty_for_dispatch_gate(tmp_path: Path) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    (repo / "dirty.txt").write_text("x", encoding="utf-8")
    result = run_workspace_preflight(
        root=tmp_path,
        workspace=repo,
        installation_root=install,
        write_set=["src/foo.py"],
        task_text="do work",
        pins=_cursor_pins(),
        execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
    )
    assert result["status"] == "ok"
    assert "clean_tree" not in result["checks"]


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


def _managed_socket_homes() -> set[Path]:
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp").resolve()
    return {p.resolve() for p in base.glob("ogwd-*") if p.is_dir()}


def test_ephemeral_socket_placement_uses_path_containment_not_prefix(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    decoy = tmp_path / "evidence_backup"
    decoy.mkdir()
    decoy_socket = decoy / "s.sock"
    decoy_socket.touch()
    assert not ephemeral_socket_placement_valid(decoy_socket, evidence)
    nested = evidence / "nested"
    nested.mkdir()
    nested_socket = nested / "s.sock"
    nested_socket.touch()
    assert ephemeral_socket_placement_valid(nested_socket, evidence)


def test_release_ephemeral_host_runner_stops_thread_and_cleans_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_cursor_executable(tmp_path, monkeypatch)
    evidence = tmp_path / ("deep-" * 50) / "evidence"
    evidence.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binding = build_binding(
        "cursor",
        root=workspace,
        pins=_cursor_pins(),
        run_dir=evidence,
        execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
    )
    server, thread, socket_path, _ = start_ephemeral_host_runner(binding, evidence)
    ephemeral_home = socket_path.parent
    assert ephemeral_home.name.startswith("ogwd-")
    release_ephemeral_host_runner(server, thread)
    assert not thread.is_alive()
    assert not ephemeral_home.exists()


def test_ephemeral_unix_socket_short_under_deep_evidence_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_cursor_executable(tmp_path, monkeypatch)
    evidence = tmp_path / ("deep-" * 50) / "evidence"
    evidence.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binding = build_binding(
        "cursor",
        root=workspace,
        pins=_cursor_pins(),
        run_dir=evidence,
        execution_profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
    )
    server, thread, socket_path, _ = start_ephemeral_host_runner(binding, evidence)
    assert len(os.fsencode(str(socket_path))) <= CONSERVATIVE_AF_UNIX_PATH_LIMIT
    assert not str(socket_path.resolve()).startswith(str(evidence.resolve()))
    assert ephemeral_socket_placement_valid(socket_path, evidence)
    release_ephemeral_host_runner(server, thread)


def test_ephemeral_unix_socket_cleanup_removes_private_home(tmp_path: Path) -> None:
    evidence = tmp_path / ("deep-" * 50) / "evidence"
    evidence.mkdir(parents=True)
    socket_path, ephemeral_home = allocate_ephemeral_unix_socket(evidence)
    assert ephemeral_home is not None
    assert socket_path.parent == ephemeral_home
    assert ephemeral_home.is_dir()
    _cleanup_ephemeral_socket_home(ephemeral_home)
    assert not ephemeral_home.exists()


def test_ephemeral_unix_socket_keeps_shallow_evidence_placement(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    socket_path, ephemeral_home = allocate_ephemeral_unix_socket(evidence)
    assert ephemeral_home is None
    assert str(socket_path.resolve()).startswith(str(evidence.resolve()))


def test_governed_dispatch_allows_managed_short_socket_deep_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    install.mkdir()
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = Path("/tmp") / f"ogwd-socket-gov-{os.getpid()}"
    orch_root.mkdir(parents=True, exist_ok=True)
    long_run_id = "test-deep-socket-" + ("x" * 120)
    result = run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/foo.py"],
        task_text="task",
        run_id=long_run_id,
        pins=_cursor_pins(),
        dispatch_hook=_mock_dispatch_complete(repo, []),
    )
    assert result.outcome == "complete"


def test_governed_dispatch_terminal_cleanup_removes_managed_socket_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    install.mkdir()
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = Path("/tmp") / f"ogwd-socket-term-{os.getpid()}"
    orch_root.mkdir(parents=True, exist_ok=True)
    before = _managed_socket_homes()
    long_run_id = "test-terminal-cleanup-" + ("x" * 120)
    run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/foo.py"],
        task_text="task",
        run_id=long_run_id,
        pins=_cursor_pins(),
        dispatch_hook=_mock_dispatch_complete(repo, []),
    )
    after = _managed_socket_homes()
    assert after == before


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


def _assert_evidence_path_private(evidence_dir: Path, forbidden: tuple[str, ...]) -> None:
    for artifact in evidence_dir.glob("*.json"):
        payload = json.loads(artifact.read_text(encoding="utf-8"))
        assert_no_private_paths_in_value(payload, forbidden)


def test_governed_dispatch_rejects_symlink_workspace_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    link = install / "link"
    link.symlink_to(repo, target_is_directory=True)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("symlink-int")
    forbidden = collect_forbidden_path_literals(
        installation_root=install,
        workspace=install,
        git_dir=install,
    )
    with pytest.raises(PreflightError) as exc:
        run_governed_dispatch(
            root=orch_root,
            workspace=link,
            installation_root=install,
            provider="cursor",
            profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
            write_set=["src/foo.py"],
            task_text="task",
            run_id="test-symlink-int",
            pins=_cursor_pins(),
            dispatch_hook=_mock_dispatch_complete(repo, []),
        )
    assert exc.value.code == "symlink_workspace"
    evidence_dir = orch_root / GOVERNED_DISPATCH_REL / "test-symlink-int"
    _assert_evidence_path_private(evidence_dir, forbidden)
    preflight = json.loads((evidence_dir / "preflight.json").read_text(encoding="utf-8"))
    assert preflight["code"] == "symlink_workspace"
    assert install.as_posix() not in preflight["error"]


def test_governed_dispatch_expected_head_drift_t11(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("head-drift")
    create_calls = 0

    def _no_create(*args: object, **kwargs: object) -> dict[str, object]:
        nonlocal create_calls
        create_calls += 1
        raise AssertionError("create_run should not run")

    monkeypatch.setattr("scripts.governed_provider_dispatch.create_run", _no_create)
    forbidden = collect_forbidden_path_literals(
        installation_root=install,
        workspace=repo,
        git_dir=repo,
    )
    with pytest.raises(PreflightError) as exc:
        run_governed_dispatch(
            root=orch_root,
            workspace=repo,
            installation_root=install,
            provider="cursor",
            profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
            write_set=["src/foo.py"],
            task_text="task",
            run_id="test-head-drift",
            expected_head="deadbeef0000000000000000000000000000000000",
            pins=_cursor_pins(),
            dispatch_hook=_mock_dispatch_complete(repo, []),
        )
    assert exc.value.code == "head_drift"
    assert create_calls == 0
    evidence_dir = orch_root / GOVERNED_DISPATCH_REL / "test-head-drift"
    _assert_evidence_path_private(evidence_dir, forbidden)


def test_governed_dispatch_invalid_write_set_t10(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("invalid-ws")
    with pytest.raises(PreflightError) as exc:
        run_governed_dispatch(
            root=orch_root,
            workspace=repo,
            installation_root=install,
            provider="cursor",
            profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
            write_set=[],
            task_text="task",
            run_id="test-invalid-ws",
            pins=_cursor_pins(),
            dispatch_hook=_mock_dispatch_complete(repo, []),
        )
    assert exc.value.code == "invalid_write_set"


def test_governed_dispatch_staged_undeclared_t03(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "allowed.py").write_text("a=1\n", encoding="utf-8")
    _git(repo, "add", "src/allowed.py")
    _git(repo, "-c", "user.email=t@test", "-c", "user.name=t", "commit", "-m", "seed")
    (repo / "staged-outside.py").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "staged-outside.py")
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("staged-t03")
    result = run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/allowed.py"],
        task_text="task",
        run_id="test-staged-t03",
        pins=_cursor_pins(),
        dispatch_hook=_mock_dispatch_complete(repo, []),
    )
    assert result.outcome == "write_set_fail"
    assert result.summary["write_set_validation"] == "fail"


def test_governed_dispatch_unstaged_undeclared_t04(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    (repo / "src").mkdir()
    (repo / "src" / "allowed.py").write_text("a=1\n", encoding="utf-8")
    _git(repo, "add", "src/allowed.py")
    _git(repo, "-c", "user.email=t@test", "-c", "user.name=t", "commit", "-m", "seed")
    (repo / "unstaged-outside.py").write_text("x\n", encoding="utf-8")
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("unstaged-t04")
    result = run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/allowed.py"],
        task_text="task",
        run_id="test-unstaged-t04",
        pins=_cursor_pins(),
        dispatch_hook=_mock_dispatch_complete(repo, []),
    )
    assert result.outcome == "write_set_fail"


def test_linked_worktrees_both_acquire_locks_t17(tmp_path: Path) -> None:
    install = tmp_path / "install"
    main = install / "main"
    _init_clean_repo(main)
    linked1 = install / "linked1"
    linked2 = install / "linked2"
    _git(main, "worktree", "add", str(linked1), "-b", "slice-one")
    _git(main, "worktree", "add", str(linked2), "-b", "slice-two")
    orch_root = _short_orch_root("linked-t17")
    ev1 = orch_root / GOVERNED_DISPATCH_REL / "run-l1"
    ev2 = orch_root / GOVERNED_DISPATCH_REL / "run-l2"
    ev1.mkdir(parents=True)
    ev2.mkdir(parents=True)
    first = acquire_worktree_lock(
        root=orch_root,
        installation_root=install,
        workspace=linked1,
        run_id="run-l1",
        evidence_dir=ev1,
    )
    second = acquire_worktree_lock(
        root=orch_root,
        installation_root=install,
        workspace=linked2,
        run_id="run-l2",
        evidence_dir=ev2,
    )
    assert first.lock_path != second.lock_path
    first.release()
    second.release()


def test_stale_lock_terminal_monitor_recovery_t18(tmp_path: Path) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    orch_root = _short_orch_root("stale-t18")
    stale_run = "stale-terminal"
    stale_ev = orch_root / GOVERNED_DISPATCH_REL / stale_run
    stale_ev.mkdir(parents=True)
    persist_durable_json(
        stale_ev / "monitor.json",
        {"run_id": stale_run, "phase": "terminal"},
        (),
    )
    git_dir = resolve_git_dir(repo)
    lock_path = git_dir / "orchestrator-governed-dispatch.lock"
    lock_path.write_text(
        json.dumps({"run_id": stale_run, "pid": 999999, "acquired_at": "2020-01-01T00:00:00+00:00"}),
        encoding="utf-8",
    )
    new_ev = orch_root / GOVERNED_DISPATCH_REL / "run-new"
    new_ev.mkdir(parents=True)
    handle = acquire_worktree_lock(
        root=orch_root,
        installation_root=install,
        workspace=repo,
        run_id="run-new",
        evidence_dir=new_ev,
    )
    handle.release()


def test_stale_lock_ttl_recovery_t19(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    orch_root = _short_orch_root("stale-t19")
    stale_run = "stale-fresh"
    stale_ev = orch_root / GOVERNED_DISPATCH_REL / stale_run
    stale_ev.mkdir(parents=True)
    persist_durable_json(
        stale_ev / "monitor.json",
        {"run_id": stale_run, "phase": "provider_running"},
        (),
    )
    git_dir = resolve_git_dir(repo)
    lock_path = git_dir / "orchestrator-governed-dispatch.lock"
    lock_path.write_text(
        json.dumps({"run_id": stale_run, "pid": 999999, "acquired_at": "2020-01-01T00:00:00+00:00"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "scripts.lib.governed_provider_runtime.DEFAULT_LOCK_TTL_SEC",
        0,
    )
    new_ev = orch_root / GOVERNED_DISPATCH_REL / "run-new-ttl"
    new_ev.mkdir(parents=True)
    handle = acquire_worktree_lock(
        root=orch_root,
        installation_root=install,
        workspace=repo,
        run_id="run-new-ttl",
        evidence_dir=new_ev,
        lock_ttl_sec=0,
    )
    handle.release()


def test_invoke_time_baseline_fresh_t23(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("baseline-t23")
    calls: list[tuple[str, str]] = []
    real_capture = capture_git_baseline

    def counting_capture(cwd: Path, workspace_root: Path):
        calls.append((str(cwd), str(workspace_root)))
        return real_capture(cwd, workspace_root)

    monkeypatch.setattr(
        "scripts.governed_provider_dispatch.capture_git_baseline",
        counting_capture,
    )
    monkeypatch.setattr(
        "flow_engine.providers.host_runner.capture_git_baseline",
        counting_capture,
    )
    run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/foo.py"],
        task_text="task",
        run_id="test-baseline-t23",
        pins=_cursor_pins(),
        dispatch_hook=None,
    )
    assert len(calls) >= 2


def test_credit_settlement_once_t28(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / "install"
    repo = install / "repo"
    _init_clean_repo(repo)
    _install_cursor_executable(tmp_path, monkeypatch)
    orch_root = _short_orch_root("credit-t28")
    settle_calls = 0

    def _count_settle(coord, **kwargs: object) -> dict[str, object]:
        nonlocal settle_calls
        settle_calls += 1
        from scripts.lib.governed_provider_runtime import execute_coordinator_socket_delivery

        return execute_coordinator_socket_delivery(coord=coord, **kwargs)

    monkeypatch.setattr(
        "scripts.governed_provider_dispatch.execute_coordinator_socket_delivery",
        _count_settle,
    )
    result = run_governed_dispatch(
        root=orch_root,
        workspace=repo,
        installation_root=install,
        provider="cursor",
        profile=EXECUTION_PROFILE_CURSOR_IMPLEMENTATION,
        write_set=["src/foo.py"],
        task_text="task",
        run_id="test-credit-t28",
        pins=_cursor_pins(),
        dispatch_hook=None,
    )
    assert settle_calls == 1
    assert result.summary["credit_settlement"]["settlement_count"] == 1
    assert result.summary["credit_settlement"]["open_reservations"] == 0


def test_governed_dispatch_does_not_use_host_runner_main_entry() -> None:
    import scripts.governed_provider_dispatch as gpd

    source = Path(gpd.__file__).read_text(encoding="utf-8")
    assert "host_runner_main" not in source
    assert "ORCH_PROVIDER_PROFILE" not in source or "os.environ" not in source
