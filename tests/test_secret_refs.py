from pathlib import Path

from hass_ops.validate import secret_refs


def make(root: Path, files: dict[str, str]) -> list[Path]:
    paths = []
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if path.name != "secrets.yaml":
            paths.append(path)
    return paths


def test_a_missing_secret_is_reported_with_its_line(tmp_path: Path) -> None:
    files = make(tmp_path, {
        "esphome/secrets.yaml": "wifi_ssid: x\n",
        "esphome/plug.yaml": "wifi:\n  ssid: !secret wifi_ssid\n  password: !secret wifi_password\n",
    })
    found = secret_refs.check(tmp_path, files)
    assert [(n, p.name, line) for n, p, line in found.missing] == [("wifi_password", "plug.yaml", 3)]


def test_names_resolve_in_parent_directories(tmp_path: Path) -> None:
    files = make(tmp_path, {
        "secrets.yaml": "shared: x\n",
        "esphome/secrets.yaml": "plug_api_key: y\n",
        "esphome/archive/old.yaml": "a: !secret shared\nb: !secret plug_api_key\n",
    })
    found = secret_refs.check(tmp_path, files)
    assert found.missing == [] and found.unused == []


def test_unused_secrets_are_listed_per_file(tmp_path: Path) -> None:
    files = make(tmp_path, {
        "esphome/secrets.yaml": "used: x\nretired_device_api_key: y\n",
        "esphome/plug.yaml": "k: !secret used\n",
    })
    found = secret_refs.check(tmp_path, files)
    assert [(n, p.parent.name) for n, p in found.unused] == [("retired_device_api_key", "esphome")]


def test_without_a_secrets_file_nothing_is_missing_only_unchecked(tmp_path: Path) -> None:
    files = make(tmp_path, {"esphome/plug.yaml": "k: !secret anything\n"})
    found = secret_refs.check(tmp_path, files)
    assert found.missing == [] and [n for n, _, _ in found.unchecked] == ["anything"]


def test_comments_are_ignored(tmp_path: Path) -> None:
    files = make(tmp_path, {
        "esphome/secrets.yaml": "",
        "esphome/plug.yaml": "# key: !secret gone\nk: 1  # was !secret gone\n",
    })
    assert secret_refs.check(tmp_path, files).missing == []


def test_build_caches_are_not_secrets_files(tmp_path: Path) -> None:
    files = make(tmp_path, {
        "esphome/.esphome/secrets.yaml": "stale: x\n",
        "esphome/plug.yaml": "k: 1\n",
    })
    found = secret_refs.check(tmp_path, files)
    assert found.secrets_files == [] and found.unused == []
