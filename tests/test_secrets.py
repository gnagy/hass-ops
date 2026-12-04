import subprocess
from pathlib import Path

import pytest

from hass_ops import project, secrets

TOML = """
[instances.prod]
url = "https://prod.example"
ssh = "prod-host"
default = true

[instances.test]
url = "https://test.example"
ssh = "test-host"

[[secrets.files]]
remote = "/config/secrets.yaml"
local = "cfg/secrets.yaml"

[[secrets.files]]
remote = "/ssl/key.pem"
local = "private/key.pem"
kind = "opaque"
"""

SECRET_VALUE = "hunter2-do-not-print"


class FakeInstance:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.writes: list[str] = []

    def read(self, path: str) -> bytes | None:
        return self.files.get(path)

    def write(self, path: str, data: bytes) -> None:
        self.files[path] = data
        self.writes.append(path)


@pytest.fixture
def proj(tmp_path: Path) -> project.Project:
    (tmp_path / project.FILENAME).write_text(TOML)
    (tmp_path / ".gitignore").write_text("secrets.yaml\nprivate/\n.hass-ops/\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return project.load(tmp_path / project.FILENAME)


@pytest.fixture
def remote() -> FakeInstance:
    return FakeInstance({
        "/config/secrets.yaml": f"wifi_ssid: home\nwifi_password: {SECRET_VALUE}\n".encode(),
        "/ssl/key.pem": b"-----BEGIN KEY-----\nabc\n",
    })


def local(proj: project.Project, n: int) -> Path:
    return proj.secrets[n].local


def test_config_is_parsed(proj: project.Project) -> None:
    assert [(f.remote, f.kind) for f in proj.secrets] == [("/config/secrets.yaml", "keyed"), ("/ssl/key.pem", "opaque")]
    assert proj.secrets_state == proj.root / ".hass-ops" / "secrets.json"


@pytest.mark.parametrize("entry, message", [
    ('remote = "config/x"\nlocal = "x"', "absolute"),
    ('remote = "/x"\nlocal = "/abs/x"', "relative"),
    ('remote = "/x"\nlocal = "x"\nkind = "zip"', "kind"),
])
def test_bad_entries_are_refused(tmp_path: Path, entry: str, message: str) -> None:
    path = tmp_path / project.FILENAME
    path.write_text(f"[[secrets.files]]\n{entry}\n")
    with pytest.raises(project.ProjectError, match=message):
        project.load(path)


def test_pull_writes_private_copies(proj: project.Project, remote: FakeInstance) -> None:
    assert secrets.pull(proj, "prod", remote) == 0
    assert local(proj, 0).read_bytes() == remote.files["/config/secrets.yaml"]
    assert local(proj, 1).stat().st_mode & 0o777 == 0o600
    assert secrets.State.load(proj.secrets_state).instance == "prod"


def test_pull_refuses_to_overwrite_an_unpushed_edit(proj: project.Project, remote: FakeInstance) -> None:
    secrets.pull(proj, "prod", remote)
    local(proj, 0).write_text("wifi_ssid: home\nwifi_password: changed\n")
    assert secrets.pull(proj, "prod", remote) == secrets.EXIT_REFUSED
    assert secrets.pull(proj, "prod", remote, force=True) == 0
    assert local(proj, 0).read_bytes() == remote.files["/config/secrets.yaml"]


def test_pull_refuses_an_unknown_local_copy(proj: project.Project, remote: FakeInstance) -> None:
    local(proj, 0).parent.mkdir(parents=True)
    local(proj, 0).write_text("only_mine: x\n")
    assert secrets.pull(proj, "prod", remote) == secrets.EXIT_REFUSED


def test_push_is_a_dry_run_without_write(proj: project.Project, remote: FakeInstance, capsys) -> None:
    secrets.pull(proj, "prod", remote)
    local(proj, 0).write_text(f"wifi_ssid: home\nwifi_password: {SECRET_VALUE}\nnew_key: abc\n")
    assert secrets.push(proj, "prod", remote) == 0
    assert remote.writes == []
    assert "+ new_key" in capsys.readouterr().out


def test_push_writes_and_records(proj: project.Project, remote: FakeInstance) -> None:
    secrets.pull(proj, "prod", remote)
    local(proj, 0).write_text("wifi_ssid: home\nwifi_password: new\n")
    assert secrets.push(proj, "prod", remote, write=True) == 0
    assert remote.writes == ["/config/secrets.yaml"]
    # a second push sees nothing new and is not blocked by its own write
    assert secrets.push(proj, "prod", remote, write=True) == 0
    assert remote.writes == ["/config/secrets.yaml"]


def test_push_refuses_when_the_instance_changed(proj: project.Project, remote: FakeInstance) -> None:
    secrets.pull(proj, "prod", remote)
    remote.files["/config/secrets.yaml"] += b"added_in_ui: x\n"
    local(proj, 0).write_text("wifi_ssid: other\n")
    assert secrets.push(proj, "prod", remote, write=True) == secrets.EXIT_REFUSED
    assert remote.writes == []


def test_push_refuses_another_instance(proj: project.Project, remote: FakeInstance) -> None:
    secrets.pull(proj, "test", remote)
    assert secrets.push(proj, "prod", remote, write=True) == secrets.EXIT_REFUSED


def test_push_refuses_broken_yaml_without_quoting_it(proj: project.Project, remote: FakeInstance, capsys) -> None:
    secrets.pull(proj, "prod", remote)
    local(proj, 0).write_text(f"wifi_password: {SECRET_VALUE}\n  bad: [indent\n")
    assert secrets.push(proj, "prod", remote, write=True) == secrets.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "line" in err and SECRET_VALUE not in err


def test_push_never_deletes_on_the_instance(proj: project.Project, remote: FakeInstance) -> None:
    secrets.pull(proj, "prod", remote)
    local(proj, 1).unlink()
    assert secrets.push(proj, "prod", remote, write=True) == secrets.EXIT_REFUSED


def test_diff_names_keys_and_never_values(proj: project.Project, remote: FakeInstance, capsys) -> None:
    secrets.pull(proj, "prod", remote)
    local(proj, 0).write_text("wifi_ssid: other\nextra: y\n")
    local(proj, 1).write_bytes(b"different")
    assert secrets.diff(proj, "prod", remote) == secrets.EXIT_FINDINGS
    out = capsys.readouterr().out
    assert "+ extra" in out and "- wifi_password" in out and "~ wifi_ssid" in out
    assert "here 9 bytes" in out
    assert SECRET_VALUE not in out and "other" not in out


def test_diff_is_clean_after_pull(proj: project.Project, remote: FakeInstance) -> None:
    secrets.pull(proj, "prod", remote)
    assert secrets.diff(proj, "prod", remote) == 0


def test_a_tracked_local_path_is_refused(proj: project.Project) -> None:
    (proj.root / ".gitignore").write_text("")
    assert secrets._unignored(proj) == ["cfg/secrets.yaml", "private/key.pem"]
