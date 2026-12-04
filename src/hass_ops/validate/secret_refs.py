"""Check every `!secret name` in the config against the local secrets files.

A reference to a secret that does not exist is valid YAML, deploys cleanly, and then fails where nothing
reports it: Home Assistant refuses the file at load, and the ESPHome Device Builder refuses to open the device.

  SECRET    referenced, but no secrets.yaml at or above the file has it   -> exit 1
  UNUSED    a secret no YAML references                                   -> a warning only
  UNCHECKED referenced, but there is no local secrets.yaml to check it in -> a warning only

A name is looked up the way Home Assistant does it: in `secrets.yaml` beside the file, then in each parent
directory up to the config root. UNUSED is never a failure: a device taken out for a while keeps its secrets.
UNCHECKED means this machine has not pulled the secrets (`hass-ops secrets pull`); the check then proves
nothing either way.

The local copies are what is checked, not the instance's. `hass-ops secrets diff` says whether they match.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

SECRETS_FILE = "secrets.yaml"
SECRET_RE = re.compile(r"!secret\s+([A-Za-z0-9_][A-Za-z0-9_\-]*)")


@dataclass
class Findings:
    missing: list[tuple[str, Path, int]] = field(default_factory=list)  # name, file, line
    unused: list[tuple[str, Path]] = field(default_factory=list)  # name, secrets file
    unchecked: list[tuple[str, Path, int]] = field(default_factory=list)
    secrets_files: list[Path] = field(default_factory=list)


def references(path: Path) -> list[tuple[str, int]]:
    """`!secret` names in a file with their line numbers, ignoring comments."""
    found = []
    for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
        code = line.split(" #", 1)[0]
        if code.lstrip().startswith("#"):
            continue
        found.extend((m.group(1), number) for m in SECRET_RE.finditer(code))
    return found


def secret_names(path: Path) -> set[str] | None:
    """The names a secrets file defines; None if it cannot be read as a map. Values are never kept."""
    try:
        loaded = yaml.safe_load(path.read_text())
    except (yaml.YAMLError, UnicodeDecodeError):
        return None
    if loaded is None:
        return set()
    return {str(k) for k in loaded} if isinstance(loaded, dict) else None


def chain(path: Path, root: Path) -> list[Path]:
    """The secrets files a file can use, nearest first: its own directory, then each parent up to root."""
    files = []
    directory = path.parent
    while True:
        candidate = directory / SECRETS_FILE
        if candidate.is_file():
            files.append(candidate)
        if directory == root or root not in directory.parents:
            break
        directory = directory.parent
    return files


def check(root: Path, files: Iterable[Path]) -> Findings:
    findings = Findings()
    names: dict[Path, set[str]] = {}
    used: set[tuple[Path, str]] = set()
    for secrets in sorted(root.rglob(SECRETS_FILE)):
        if any(part.startswith(".") for part in secrets.relative_to(root).parts):
            continue  # build caches such as esphome/.esphome/
        defined = secret_names(secrets)
        if defined is not None:
            names[secrets] = defined
            findings.secrets_files.append(secrets)
    for path in files:
        for name, line in references(path):
            candidates = [s for s in chain(path, root) if s in names]
            if not candidates:
                findings.unchecked.append((name, path, line))
                continue
            home = next((s for s in candidates if name in names[s]), None)
            if home is None:
                findings.missing.append((name, path, line))
            else:
                used.add((home, name))
    for secrets, defined in names.items():
        findings.unused.extend((name, secrets) for name in sorted(defined) if (secrets, name) not in used)
    return findings
