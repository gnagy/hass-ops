"""Marketplace (formerly HACS): the preflight's remote script and its parsing, and the pull exporter."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from hass_ops import cli, project
from hass_ops.validate import marketplace


def run_remote(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], entries: list[dict],
               status: int = 200) -> str:
    """Run REMOTE_PREFLIGHT locally, with a fake core.config_entries and a fake GitHub."""
    storage = json.dumps({"data": {"entries": entries}})
    seen: dict[str, str] = {}

    def fake_urlopen(req: urllib.request.Request, timeout: int) -> io.BytesIO:
        seen["auth"] = req.get_header("Authorization")
        if status != 200:
            raise urllib.error.HTTPError(req.full_url, status, "nope", {}, None)
        body = io.BytesIO(json.dumps({"resources": {"core": {"remaining": 4999, "limit": 5000}}}).encode())
        body.status = 200
        body.__enter__ = lambda: body  # type: ignore[method-assign]
        return body

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    def fake_open(path: str) -> io.StringIO:
        assert path == "/config/.storage/core.config_entries"
        return io.StringIO(storage)

    try:
        exec(marketplace.REMOTE_PREFLIGHT, {"open": fake_open, "__name__": "__remote__"})
    except SystemExit:
        pass
    out = capsys.readouterr().out
    run_remote.auth = seen.get("auth")  # type: ignore[attr-defined]
    return out


def test_remote_finds_the_marketplace_entry(monkeypatch, capsys) -> None:
    out = run_remote(monkeypatch, capsys, [
        {"domain": "zha", "data": {}},
        {"domain": "marketplace", "data": {"token": "tok-m"}},
    ])
    assert out.split() == ["200", "4999", "5000", "marketplace"]
    assert run_remote.auth == "token tok-m"  # type: ignore[attr-defined]


def test_remote_prefers_marketplace_over_a_leftover_hacs_entry(monkeypatch, capsys) -> None:
    out = run_remote(monkeypatch, capsys, [
        {"domain": "hacs", "data": {"token": "tok-h"}},
        {"domain": "marketplace", "data": {"token": "tok-m"}},
    ])
    assert out.split()[-1] == "marketplace"
    assert run_remote.auth == "token tok-m"  # type: ignore[attr-defined]


def test_remote_falls_back_to_hacs(monkeypatch, capsys) -> None:
    out = run_remote(monkeypatch, capsys, [{"domain": "hacs", "data": {"token": "tok-h"}}])
    assert out.split() == ["200", "4999", "5000", "hacs"]


def test_remote_reports_a_rejected_token(monkeypatch, capsys) -> None:
    out = run_remote(monkeypatch, capsys, [{"domain": "marketplace", "data": {"token": "x"}}], status=401)
    assert out.split() == ["401", "0", "0", "marketplace"]


def test_remote_without_an_entry_still_prints_four_fields(monkeypatch, capsys) -> None:
    out = run_remote(monkeypatch, capsys, [{"domain": "zha", "data": {}}])
    assert len(out.split()) == 4
    assert marketplace.parse_preflight(out).status == "NO_ENTRY"


def test_report_ok(capsys) -> None:
    assert marketplace.report_preflight("prod", "200 4999 5000 marketplace\n") == 0
    assert "domain=marketplace  github_status=200  rate_limit=4999/5000" in capsys.readouterr().out


def test_report_rejected_token(capsys) -> None:
    assert marketplace.report_preflight("prod", "401 0 0 marketplace\n") == 1
    assert "rejects" in capsys.readouterr().out


def test_report_no_entry_does_not_crash(capsys) -> None:
    assert marketplace.report_preflight("prod", "NO_ENTRY - - -\n") == 1
    assert "no config entry for marketplace or hacs" in capsys.readouterr().out


@pytest.mark.parametrize("stdout", ["", "NO_ENTRY 0", "200 1 2", "Traceback (most recent call last): ..."])
def test_report_unexpected_output_is_an_error_not_a_crash(stdout: str, capsys) -> None:
    assert marketplace.report_preflight("prod", stdout) == 2
    assert "unexpected output" in capsys.readouterr().err


def test_hacs_is_an_alias_for_marketplace() -> None:
    assert cli.COMMANDS["hacs"][0] == cli.COMMANDS["marketplace"][0] == "hass_ops.validate.marketplace"


class FakeWs:
    def __init__(self, commands: dict[str, list[dict]]) -> None:
        self.commands = commands

    def try_command(self, command_type: str, **_: object):
        return self.commands.get(command_type)


CATALOGUE = [
    {"full_name": "b/card", "name": "Card", "category": "plugin", "installed": True,
     "installed_version": "v1", "available_version": "v2", "stars": 9},
    {"full_name": "a/int", "name": "Int", "category": "integration", "domain": "int", "installed": True,
     "installed_version": "1.0"},
    {"full_name": "c/other", "name": "Other", "category": "plugin", "installed": False},
]


@pytest.fixture
def pull_mod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """pull reads project paths at import, so a project has to be active first."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / project.FILENAME).write_text('[instances.test]\nurl = "https://test.example"\ndefault = true\n')
    for var in ("HA_INSTANCE", "HASS_OPS_PROJECT", "HA_TEST_URL", "HA_TEST_SSH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HA_TEST_TOKEN", "tok")
    project.activate(proj)
    from hass_ops import pull
    return pull


def test_pull_uses_marketplace_commands_and_removes_the_old_file(pull_mod, tmp_path: Path) -> None:
    (tmp_path / "hacs.yaml").write_text("- stale\n")
    message = pull_mod.pull_marketplace(FakeWs({"marketplace/repositories/list": CATALOGUE}), tmp_path)
    assert "2 installed of 3" in message and "via marketplace/" in message
    assert not (tmp_path / "hacs.yaml").exists()
    rows = yaml.safe_load((tmp_path / "marketplace.yaml").read_text())
    assert [r["full_name"] for r in rows] == ["a/int", "b/card"]
    assert "available_version" not in rows[1] and "stars" not in rows[1]


def test_pull_falls_back_to_hacs_commands(pull_mod, tmp_path: Path) -> None:
    message = pull_mod.pull_marketplace(FakeWs({"hacs/repositories/list": CATALOGUE}), tmp_path)
    assert "via hacs/" in message


def test_pull_skips_without_either(pull_mod, tmp_path: Path) -> None:
    assert "skipped" in pull_mod.pull_marketplace(FakeWs({}), tmp_path)
    assert not (tmp_path / "marketplace.yaml").exists()
