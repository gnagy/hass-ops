"""Sync secret files between the instance and local copies, apart from the config sync.

    hass-ops secrets pull [--force]     copy the instance's files down
    hass-ops secrets diff               what differs, by key name or by file; never a value
    hass-ops secrets push [--write]     copy local edits up; a dry run unless --write

`deploy` never touches a secrets file: they are excluded from it, and it refuses to delete one. They are
not in git either, so neither the config sync nor git can say which copy is current. This command can, by
remembering what it last saw. After every pull or push, a state file (`[secrets] state`, per machine and
never in git) records which instance the local copies came from and a fingerprint of each file on both
sides. That gives two refusals:

  pull refuses   when a local copy changed since the last pull or push and differs from the instance:
                 pulling would overwrite an edit nobody pushed. `--force` takes the instance's copy.
  push refuses   when the instance's copy changed since the last pull, from a UI editor or another
                 machine: pushing would overwrite it. Pull first, then make the edit again. It also
                 refuses with no state for that instance, so a copy pulled from one instance never goes
                 to another.

Two kinds of file, set per entry in hass-ops.toml:

  keyed    a flat YAML map, as Home Assistant's and ESPHome's secrets.yaml are. Diffed by key name;
           push refuses one that does not parse as a map.
  opaque   any file: a private key, a certificate, a token. Diffed as a whole, by fingerprint and size.

Nothing here prints a secret value: not in a diff, not in an error. A YAML parse error is reported by
line number only, because the parser's own message quotes the offending line.

Files move over ssh to the instance's `ssh` host, as `deploy` does. A local copy must be ignored by git,
or both pull and push refuse. Pull never deletes a local copy and push never deletes a file on the
instance: a file missing on one side is reported, and push refuses to remove one.

Not run through gitguard: the files are not in git, so there is no checkout to be behind. The state
file is the guard instead.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import yaml

from hass_ops.project import Project, SecretFile, current

EXIT_FINDINGS = 1
EXIT_REFUSED = 3
_MISSING = 3  # exit code the remote read script uses for "no such file"


class Transport(Protocol):
    def read(self, path: str) -> bytes | None: ...
    def write(self, path: str, data: bytes) -> None: ...


class TransportError(RuntimeError):
    pass


class Ssh:
    """Read and write files on the instance with `ssh <host> sh -c ...`."""

    def __init__(self, host: str) -> None:
        self.host = host

    def _run(self, script: str, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                ["ssh", "-o", "BatchMode=yes", self.host, script],
                input=data if data is not None else b"", capture_output=True, timeout=60, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransportError(f"ssh {self.host} timed out") from exc

    def read(self, path: str) -> bytes | None:
        p = shlex.quote(path)
        result = self._run(f"if [ -e {p} ]; then cat -- {p}; else exit {_MISSING}; fi")
        if result.returncode == _MISSING:
            return None
        if result.returncode != 0:
            raise TransportError(f"reading {path} over ssh {self.host} failed: {_stderr(result)}")
        return result.stdout

    def write(self, path: str, data: bytes) -> None:
        # Overwrite an existing file in place, so it keeps its owner and mode; create a new one 0600.
        p = shlex.quote(path)
        tmp = shlex.quote(path + ".hass-ops-tmp")
        directory = shlex.quote(str(Path(path).parent))
        script = (
            f"set -e; umask 077; mkdir -p {directory}; cat > {tmp}; "
            f"if [ -e {p} ]; then cat {tmp} > {p}; rm -f {tmp}; else mv {tmp} {p}; fi"
        )
        result = self._run(script, data)
        if result.returncode != 0:
            raise TransportError(f"writing {path} over ssh {self.host} failed: {_stderr(result)}")


def _stderr(result: subprocess.CompletedProcess[bytes]) -> str:
    lines = result.stderr.decode(errors="replace").strip().splitlines()
    return lines[-1] if lines else f"exit {result.returncode}"


# --- fingerprints and state ------------------------------------------------------------------------------------


def fingerprint(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def read_local(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


@dataclass
class State:
    """What the last pull or push saw: which instance, and each file's fingerprint on both sides."""

    instance: str | None
    files: dict[str, dict[str, str | None]]

    @classmethod
    def load(cls, path: Path) -> State:
        if not path.is_file():
            return cls(None, {})
        data = json.loads(path.read_text())
        return cls(data.get("instance"), data.get("files", {}))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({"instance": self.instance, "files": self.files}, indent=2, sort_keys=True) + "\n"
        _write_private(path, text.encode())

    def seen(self, remote: str, side: str) -> str | None:
        return self.files.get(remote, {}).get(side)

    def knows(self, remote: str) -> bool:
        return remote in self.files


def _write_private(path: Path, data: bytes) -> None:
    """Write a file readable only by its owner, replacing it atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- diffs: names and sizes, never values ----------------------------------------------------------------------


class SecretParseError(ValueError):
    """A keyed file that is not a flat YAML map. The message never quotes the file."""


def parse_keyed(data: bytes, label: str) -> dict[str, object]:
    try:
        loaded = yaml.safe_load(data.decode())
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise SecretParseError(f"{label} is not valid YAML{where}") from None
    except UnicodeDecodeError:
        raise SecretParseError(f"{label} is not UTF-8 text") from None
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise SecretParseError(f"{label} is not a YAML map of name: value")
    nested = sorted(str(k) for k, v in loaded.items() if isinstance(v, (dict, list)))
    if nested:
        raise SecretParseError(f"{label}: {', '.join(nested)} hold a map or a list, not a single value")
    return {str(k): v for k, v in loaded.items()}


def describe(entry: SecretFile, local: bytes | None, remote: bytes | None) -> list[str]:
    """How the local copy differs from the instance's, as lines to print. Empty when they are the same."""
    if local == remote:
        return []
    if local is None:
        return ["only on the instance (no local copy)"]
    if remote is None:
        return ["only here (not on the instance)"]
    if entry.kind == "opaque":
        return [f"differs: here {len(local)} bytes, on the instance {len(remote)} bytes"]
    mine = parse_keyed(local, "the local copy")
    theirs = parse_keyed(remote, "the instance's copy")
    lines = [f"+ {k}   only here" for k in sorted(mine.keys() - theirs.keys())]
    lines += [f"- {k}   only on the instance" for k in sorted(theirs.keys() - mine.keys())]
    lines += [f"~ {k}   differs" for k in sorted(k for k in mine.keys() & theirs.keys() if mine[k] != theirs[k])]
    return lines or ["same keys and values; the files differ only in comments, order or layout"]


# --- the commands ----------------------------------------------------------------------------------------------


@dataclass
class Sides:
    entry: SecretFile
    local: bytes | None
    remote: bytes | None


def _gather(proj: Project, transport: Transport) -> list[Sides]:
    return [Sides(e, read_local(e.local), transport.read(e.remote)) for e in proj.secrets]


def _unignored(proj: Project) -> list[str]:
    """Local paths git would track. Empty when the project is not in a git repository."""
    bad = []
    for entry in proj.secrets:
        result = subprocess.run(
            # Without --no-index a tracked file counts as not ignored, which is the case to refuse.
            ["git", "check-ignore", "-q", str(entry.local)],
            cwd=proj.root, capture_output=True, check=False,
        )
        if result.returncode == 1:
            bad.append(proj.relative(entry.local))
        elif result.returncode == 128 and b"not a git repository" not in result.stderr:
            bad.append(proj.relative(entry.local))
    return bad


def pull(proj: Project, instance: str, transport: Transport, force: bool = False) -> int:
    state = State.load(proj.secrets_state)
    sides = _gather(proj, transport)
    blocked = []
    for s in sides:
        if s.local is None or s.local == s.remote:
            continue
        unchanged = state.instance == instance and state.seen(s.entry.remote, "local") == fingerprint(s.local)
        if not unchanged:
            blocked.append(s)
    if blocked and not force:
        for s in blocked:
            why = (
                f"it was pulled from {state.instance}" if state.instance not in (None, instance)
                else "it changed since the last pull or push" if state.knows(s.entry.remote)
                else "no pull has recorded it"
            )
            print(f"REFUSING: {proj.relative(s.entry.local)} differs from {s.entry.remote}, and {why}.", file=sys.stderr)
            for line in describe(s.entry, s.local, s.remote):
                print(f"    {line}", file=sys.stderr)
        if state.instance == instance:
            hint = "Push it first (`hass-ops secrets push`), move it out of the repository"
        else:
            hint = "Move it out of the repository (a renamed copy beside it may not be ignored by git)"
        print(f"{hint}, or pass --force to take the instance's copy.", file=sys.stderr)
        return EXIT_REFUSED
    new = State(instance, {})
    for s in sides:
        label = f"{s.entry.remote} -> {proj.relative(s.entry.local)}"
        if s.remote is None:
            print(f"  missing  {label}: not on the instance" + ("; the local copy is kept" if s.local else ""))
            new.files[s.entry.remote] = {"remote": None, "local": fingerprint(s.local)}
            continue
        if s.local != s.remote:
            _write_private(s.entry.local, s.remote)
            print(f"  pulled   {label}")
        else:
            print(f"  same     {label}")
        new.files[s.entry.remote] = {"remote": fingerprint(s.remote), "local": fingerprint(s.remote)}
    new.save(proj.secrets_state)
    return 0


def diff(proj: Project, instance: str, transport: Transport) -> int:
    state = State.load(proj.secrets_state)
    found = False
    for s in _gather(proj, transport):
        print(f"{s.entry.remote}  <->  {proj.relative(s.entry.local)}  ({s.entry.kind})")
        if state.instance == instance and state.knows(s.entry.remote):
            if state.seen(s.entry.remote, "remote") != fingerprint(s.remote):
                print("    ! the instance's copy changed since the last pull: push would refuse")
                found = True
        else:
            print(f"    ! no pull from {instance} recorded: push would refuse")
        lines = describe(s.entry, s.local, s.remote)
        found = found or bool(lines)
        for line in lines or ["same"]:
            print(f"    {line}")
    return EXIT_FINDINGS if found else 0


def push(proj: Project, instance: str, transport: Transport, write: bool = False) -> int:
    state = State.load(proj.secrets_state)
    if state.instance != instance:
        source = f"from {state.instance}" if state.instance else "yet"
        print(f"REFUSING: the local copies were not pulled from {instance} {source}. Run `hass-ops secrets pull`.",
              file=sys.stderr)
        return EXIT_REFUSED
    sides = _gather(proj, transport)
    problems = []
    for s in sides:
        name = s.entry.remote
        if not state.knows(name):
            problems.append(f"{name} is not in the last pull: run `hass-ops secrets pull`")
        elif state.seen(name, "remote") != fingerprint(s.remote):
            problems.append(f"{name} changed on the instance since the last pull: pull, then edit again")
        if s.local is None and s.remote is not None:
            problems.append(f"{proj.relative(s.entry.local)} is missing; push never deletes a file on the instance")
        if s.local is not None and s.entry.kind == "keyed":
            try:
                parse_keyed(s.local, proj.relative(s.entry.local))
            except SecretParseError as exc:
                problems.append(str(exc))
    if problems:
        for problem in problems:
            print(f"REFUSING: {problem}", file=sys.stderr)
        return EXIT_REFUSED
    changes = [s for s in sides if s.local is not None and s.local != s.remote]
    if not changes:
        print("nothing to push: every local copy matches the instance")
        return 0
    for s in changes:
        print(f"{proj.relative(s.entry.local)}  ->  {s.entry.remote}")
        for line in describe(s.entry, s.local, s.remote):
            print(f"    {line}")
    if not write:
        print("\ndry run: nothing was written. Pass --write to push.")
        return 0
    print(f"\npushing {len(changes)} file(s) to instance={instance}", file=sys.stderr)
    for s in changes:
        assert s.local is not None
        transport.write(s.entry.remote, s.local)
        state.files[s.entry.remote] = {"remote": fingerprint(s.local), "local": fingerprint(s.local)}
        state.save(proj.secrets_state)
        print(f"  pushed   {s.entry.remote}")
    print("Secrets are read when a file using them loads: reload or restart what uses them, "
          "or rebuild the ESPHome device.")
    return 0


def main(argv: list[str] | None = None, transport: Transport | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hass-ops secrets",
        description="Sync the secret files listed under [secrets] in hass-ops.toml; never part of deploy.",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    p_pull = sub.add_parser("pull", help="copy the instance's files down")
    p_pull.add_argument("--force", action="store_true", help="overwrite local copies that have unpushed changes")
    sub.add_parser("diff", help="what differs, by key name or by file; exits 1 if anything does")
    p_push = sub.add_parser("push", help="copy local edits to the instance (dry run unless --write)")
    p_push.add_argument("--write", action="store_true", help="write to the instance")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    proj = current()
    instance = os.environ.get("HA_INSTANCE", "")
    if not proj.secrets:
        print("no [[secrets.files]] in hass-ops.toml: nothing to sync", file=sys.stderr)
        return 2
    if transport is None:
        host = os.environ.get(f"HA_{instance.upper()}_SSH")
        if not instance or not host:
            print(f"error: instance {instance or '?'} has no ssh host in hass-ops.toml", file=sys.stderr)
            return 2
        transport = Ssh(host)
    unignored = _unignored(proj)
    if unignored:
        for path in unignored:
            print(f"REFUSING: git would track {path}; add it to .gitignore before syncing a secret there",
                  file=sys.stderr)
        return EXIT_REFUSED
    try:
        if args.action == "pull":
            return pull(proj, instance, transport, force=args.force)
        if args.action == "diff":
            return diff(proj, instance, transport)
        return push(proj, instance, transport, write=args.write)
    except (TransportError, SecretParseError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
