import os
import subprocess
from pathlib import Path

import pytest

from hass_ops import cli, gitguard, project


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def commit(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(repo, "add", rel)
    git(repo, "commit", "-qm", f"edit {rel}")


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example")
    for var in ("HA_INSTANCE", "HASS_OPS_PROJECT", "HA_TEST_TOKEN"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def machines(tmp_path: Path) -> tuple[Path, Path]:
    """A bare origin and two clones of it, `here` and `there`, both in sync on master."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    here = tmp_path / "here"
    git(tmp_path, "clone", "-q", str(origin), str(here))
    (here / project.FILENAME).write_text(
        '[instances.test]\nurl = "https://test.example"\nssh = "test-host"\n'
        'token_command = "printf tok"\ndefault = true\n'
    )
    git(here, "add", project.FILENAME)
    commit(here, "ha-config/configuration.yaml", "a: 1\n")
    commit(here, "desired/entity-map.yaml", "{}\n")
    commit(here, ".rsyncignore", ".storage/\n")
    git(here, "push", "-q", "-u", "origin", "master")
    there = tmp_path / "there"
    git(tmp_path, "clone", "-q", str(origin), str(there))
    return here, there


def deployed(repo: Path) -> list[Path]:
    return [repo / "ha-config", repo / ".rsyncignore"]


def reasons(report: gitguard.Report) -> str:
    return "\n".join(p.reason for p in report.problems)


def strict_in_project(repo: Path) -> None:
    """The project asks for a clean tree: `[guard] allow_dirty = false`."""
    toml = repo / project.FILENAME
    toml.write_text(toml.read_text() + "\n[guard]\nallow_dirty = false\n")


def test_clean_and_in_sync_passes(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    report = gitguard.inspect(here, deployed(here))
    assert report.problems == [] and report.notes == []


def test_modified_file_refuses(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    (here / "ha-config" / "configuration.yaml").write_text("a: 2\n")
    report = gitguard.inspect(here, deployed(here))
    assert "ha-config/configuration.yaml" in reasons(report)
    assert "stash -u" in report.problems[0].fix


def test_untracked_file_under_deployed_paths_refuses(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    (here / "ha-config" / "packages").mkdir()
    (here / "ha-config" / "packages" / "new.yaml").write_text("b: 1\n")
    assert "ha-config/packages/new.yaml" in reasons(gitguard.inspect(here, deployed(here)))


def test_changes_outside_deployed_paths_pass(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    (here / "desired" / "entity-map.yaml").write_text("{x: 1}\n")
    (here / "notes.md").write_text("scratch\n")
    assert gitguard.inspect(here, deployed(here)).problems == []
    assert gitguard.inspect(here, [here / "desired"]).problems


def test_ignored_files_pass(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    commit(here, ".gitignore", "secrets.yaml\n")
    git(here, "push", "-q")
    (here / "ha-config" / "secrets.yaml").write_text("pw: x\n")
    assert gitguard.inspect(here, deployed(here)).problems == []


def test_behind_refuses_with_pull(machines: tuple[Path, Path]) -> None:
    here, there = machines
    commit(there, "ha-config/configuration.yaml", "a: 3\n")
    git(there, "push", "-q")
    report = gitguard.inspect(here, deployed(here))
    assert "1 commit(s) behind origin/master" in reasons(report)
    assert report.problems[0].fix.endswith("pull --ff-only")


def test_behind_is_found_by_fetching(machines: tuple[Path, Path]) -> None:
    here, there = machines
    commit(there, "ha-config/configuration.yaml", "a: 3\n")
    git(there, "push", "-q")
    assert gitguard.inspect(here, deployed(here), fetch=False).problems == []
    assert gitguard.inspect(here, deployed(here)).problems


def test_ahead_passes_with_a_note(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    commit(here, "ha-config/configuration.yaml", "a: 4\n")
    report = gitguard.inspect(here, deployed(here))
    assert report.problems == []
    assert report.notes == [
        "1 commit(s) on master are not pushed to origin/master: another checkout's next deploy will replace them"
    ]


def test_diverged_refuses(machines: tuple[Path, Path]) -> None:
    here, there = machines
    commit(there, "ha-config/configuration.yaml", "a: 3\n")
    git(there, "push", "-q")
    commit(here, "ha-config/other.yaml", "c: 1\n")
    report = gitguard.inspect(here, deployed(here))
    assert "diverged from origin/master: 1 commit(s) here" in reasons(report)
    assert "pull --rebase" in report.problems[0].fix


def test_no_upstream_refuses(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    git(here, "switch", "-q", "-c", "experiment")
    report = gitguard.inspect(here, deployed(here))
    assert "branch experiment has no upstream" in reasons(report)
    assert "--set-upstream-to=origin/experiment" in report.problems[0].fix


def test_detached_head_refuses(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    git(here, "switch", "-q", "--detach")
    assert "HEAD is detached" in reasons(gitguard.inspect(here, deployed(here)))


def test_failed_fetch_refuses(machines: tuple[Path, Path], tmp_path: Path) -> None:
    here, _ = machines
    git(here, "remote", "set-url", "origin", str(tmp_path / "unreachable.git"))
    report = gitguard.inspect(here, deployed(here))
    assert "`git fetch origin` failed" in reasons(report)
    assert "being behind cannot be ruled out" in reasons(report)


def test_not_a_repository_refuses(tmp_path: Path) -> None:
    (tmp_path / "ha-config").mkdir()
    assert "not in a git repository" in reasons(gitguard.inspect(tmp_path, [tmp_path / "ha-config"]))


def test_paths_outside_the_repository_are_noted(machines: tuple[Path, Path], tmp_path: Path) -> None:
    here, _ = machines
    outside = tmp_path / "one-off.yaml"
    outside.write_text("{}\n")
    report = gitguard.inspect(here, [here / "desired", outside])
    assert report.problems == []
    assert report.notes == [f"{outside} is outside {here.resolve()}: not checked"]


def test_guard_refuses_warns_or_reports(machines: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    here, _ = machines
    (here / "ha-config" / "configuration.yaml").write_text("a: 2\n")

    assert gitguard.guard(here, deployed(here), action="deploy", enforce=True, allow_stale=False) == 4
    err = capsys.readouterr().err
    assert "REFUSING to deploy" in err and "fix: commit them" in err and "--allow-stale" in err

    assert gitguard.guard(here, deployed(here), action="deploy", enforce=True, allow_stale=True) == 0
    assert "WARNING (--allow-stale)" in capsys.readouterr().err

    assert gitguard.guard(here, deployed(here), action="deploy", enforce=False, allow_stale=False) == 0
    assert "a real deploy would refuse" in capsys.readouterr().err


def test_deploy_refuses_before_anything_runs(
    machines: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    here, _ = machines
    strict_in_project(here)
    (here / ".rsyncignore").write_text("")

    def no_call(*args: object, **kwargs: object) -> int:
        raise AssertionError("deploy went past the guard")

    monkeypatch.setattr(cli, "_run_module", no_call)
    monkeypatch.setattr(cli.subprocess, "call", no_call)
    assert cli.main(["-C", str(here), "deploy", "--yes"]) == gitguard.EXIT_STALE


def test_apply_write_refuses_before_connecting(
    machines: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    here, _ = machines
    strict_in_project(here)
    (here / "desired" / "entity-map.yaml").write_text("{x: 1}\n")
    monkeypatch.setenv("HASS_OPS_PROJECT", str(here))  # apply reads the project's paths at import
    from hass_ops import apply

    def no_connect(*args: object, **kwargs: object) -> None:
        raise AssertionError("apply connected past the guard")

    monkeypatch.setattr(apply, "HaWs", no_connect)
    monkeypatch.setattr(apply, "ENTITY_MAP", here / "desired" / "entity-map.yaml")
    assert cli.main(["-C", str(here), "apply", "--write"]) == gitguard.EXIT_STALE


def test_allow_dirty_is_the_default_and_the_project_can_turn_it_off(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    assert project.load(here / project.FILENAME).allow_dirty is True
    strict_in_project(here)
    assert project.load(here / project.FILENAME).allow_dirty is False


def test_allow_dirty_turns_modified_and_untracked_files_into_a_note(machines: tuple[Path, Path]) -> None:
    here, _ = machines
    (here / "ha-config" / "configuration.yaml").write_text("a: 2\n")
    (here / "ha-config" / "packages").mkdir()
    (here / "ha-config" / "packages" / "new.yaml").write_text("b: 1\n")
    report = gitguard.inspect(here, deployed(here), allow_dirty=True)
    assert report.problems == []
    assert len(report.notes) == 1
    assert "2 uncommitted or untracked file(s) go out that no commit holds" in report.notes[0]
    assert "ha-config/configuration.yaml" in report.notes[0] and "ha-config/packages/new.yaml" in report.notes[0]


def test_allow_dirty_does_not_excuse_being_behind(machines: tuple[Path, Path]) -> None:
    here, there = machines
    commit(there, "ha-config/configuration.yaml", "a: 3\n")
    git(there, "push", "-q")
    (here / "ha-config" / "other.yaml").write_text("c: 1\n")
    report = gitguard.inspect(here, deployed(here), allow_dirty=True)
    assert "1 commit(s) behind origin/master" in reasons(report)
    assert any("uncommitted" in n for n in report.notes)


def test_guard_goes_ahead_with_a_dirty_note_when_allowed(
    machines: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    here, _ = machines
    (here / "ha-config" / "configuration.yaml").write_text("a: 2\n")
    assert gitguard.guard(here, deployed(here), action="deploy", enforce=True, allow_stale=False, allow_dirty=True) == 0
    err = capsys.readouterr().err
    assert "note: 1 uncommitted or untracked file(s) go out" in err and "REFUSING" not in err


def test_deploy_goes_past_the_guard_for_a_dirty_tree_by_default(
    machines: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    here, _ = machines
    (here / ".rsyncignore").write_text("")
    calls: list[str] = []

    def record(*args: object, **kwargs: object) -> int:
        calls.append("called")
        return 0

    monkeypatch.setattr(cli, "_run_module", record)
    monkeypatch.setattr(cli.subprocess, "call", record)
    assert cli.main(["-C", str(here), "deploy", "--yes"]) == 0
    assert calls, "deploy never got past the guard"
