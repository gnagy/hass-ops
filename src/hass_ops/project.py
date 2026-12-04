"""The project a command runs against: `hass-ops.toml`, found by walking up from the working directory.

A project is one Home Assistant configuration kept as code. The file says where its parts are and which
instances it deploys to:

    [paths]                     # relative to hass-ops.toml; these are the defaults
    config = "ha-config"        # tier 1, rsynced to /config
    desired = "desired"         # tier 2, what apply reconciles toward
    exports = "exports"         # tier 2, what pull records
    rsyncignore = ".rsyncignore"

    [check]
    skip_dirs = ["www"]         # directories under config/ that hold no HA YAML

    [guard]
    allow_dirty = true          # the default: uncommitted changes are deployed with a note; false refuses them.
                                # Behind its upstream always refuses

    [instances.prod]
    url = "https://homeassistant.example"
    ssh = "homeassistant"       # ssh host for deploys and `ha core check`
    token_command = "security find-generic-password -s hass-ops -a prod -w"
    default = true

    [instances.test]
    url = "https://ha-test.example"
    ssh = "ha-test"

    [ha_mcp]                    # optional: what `hass-ops ha-mcp` runs, and settings for every instance
    package = "ha-mcp==8.5.0"
    [ha_mcp.env]
    ENABLE_TOOL_SEARCH = "true"

    [instances.test.ha_mcp]     # optional, per instance; read_only defaults to true
    read_only = false

    [secrets]                   # optional: files `hass-ops secrets` syncs, outside the config sync
    state = ".hass-ops/secrets.json"   # the default; per machine, keep it out of git
    [[secrets.files]]
    remote = "/config/secrets.yaml"    # absolute path on the instance
    local = "ha-config/secrets.yaml"   # relative to hass-ops.toml; must be ignored by git
    kind = "keyed"                     # keyed: a flat YAML map, diffed by key; opaque: any file, diffed whole

Tokens are never in the file. An instance's token is `HA_<NAME>_TOKEN` from the environment when that is set,
otherwise the output of its `token_command`, run through the shell: a keychain or password-manager lookup
such as `security find-generic-password ... -w` (macOS), `op read op://...`, `pass show ...` or
`secret-tool lookup ...`. The command is only run for the instance a command targets.

Which instance a command targets is decided once, here, in this order: `--instance`, then `HA_INSTANCE`,
then the instance marked `default`. The choice is printed before anything connects.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

FILENAME = "hass-ops.toml"


class ProjectError(RuntimeError):
    """The project or the instance could not be resolved."""


@dataclass(frozen=True)
class McpSettings:
    """An instance's settings for `hass-ops ha-mcp`. Read-only unless the file says otherwise."""

    read_only: bool = True
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Instance:
    name: str
    url: str
    ssh: str | None = None
    default: bool = False
    token_command: str | None = None
    ha_mcp: McpSettings = field(default_factory=McpSettings)


@dataclass(frozen=True)
class HaMcp:
    """The `[ha_mcp]` table: the package `hass-ops ha-mcp` runs and environment shared by every instance."""

    package: str
    env: dict[str, str] = field(default_factory=dict)


SECRET_KINDS = ("keyed", "opaque")


@dataclass(frozen=True)
class SecretFile:
    """One file `hass-ops secrets` syncs: where it is on the instance, where its local copy is, and its kind."""

    remote: str
    local: Path
    kind: str


@dataclass(frozen=True)
class Project:
    root: Path
    config: Path
    desired: Path
    exports: Path
    rsyncignore: Path
    skip_dirs: frozenset[str] = frozenset()
    allow_dirty: bool = True
    instances: dict[str, Instance] = field(default_factory=dict)
    ha_mcp: HaMcp | None = None
    secrets: tuple[SecretFile, ...] = ()
    secrets_state: Path | None = None

    def relative(self, path: Path) -> str:
        """A path as shown to the user: relative to the project root when it is inside it."""
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def instance(self, name: str | None = None) -> Instance:
        """Resolve the target instance: explicit name, then HA_INSTANCE, then the default."""
        chosen = name or os.environ.get("HA_INSTANCE")
        if not chosen:
            defaults = [i for i in self.instances.values() if i.default]
            if len(defaults) != 1:
                raise ProjectError(
                    f"no instance given and {FILENAME} marks {len(defaults)} as default; pass --instance"
                )
            return defaults[0]
        if chosen not in self.instances:
            known = ", ".join(sorted(self.instances)) or "none"
            raise ProjectError(f"unknown instance {chosen!r}; {FILENAME} defines: {known}")
        return self.instances[chosen]


def find(start: Path | None = None) -> Path:
    """The nearest hass-ops.toml at or above `start` (default: the working directory)."""
    override = os.environ.get("HASS_OPS_PROJECT")
    if override:
        path = Path(override).expanduser()
        candidate = path / FILENAME if path.is_dir() else path
        if not candidate.is_file():
            raise ProjectError(f"HASS_OPS_PROJECT={override} has no {FILENAME}")
        return candidate.resolve()
    here = (start or Path.cwd()).resolve()
    for directory in (here, *here.parents):
        candidate = directory / FILENAME
        if candidate.is_file():
            return candidate
    raise ProjectError(f"no {FILENAME} in {here} or above it; run inside a project or pass --project")


def load(path: Path) -> Project:
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ProjectError(f"{path}: {exc}") from exc
    root = path.parent
    paths = data.get("paths", {})

    def at(key: str, default: str) -> Path:
        return (root / paths.get(key, default)).resolve()

    instances = {
        name: Instance(
            name=name,
            url=spec["url"].rstrip("/"),
            ssh=spec.get("ssh"),
            default=bool(spec.get("default")),
            token_command=spec.get("token_command"),
            ha_mcp=_mcp_settings(f"instances.{name}.ha_mcp", spec.get("ha_mcp", {})),
        )
        for name, spec in data.get("instances", {}).items()
    }
    ha_mcp = None
    if "ha_mcp" in data:
        table = data["ha_mcp"]
        if not isinstance(table.get("package"), str) or not table["package"]:
            raise ProjectError(f"{path}: [ha_mcp] needs package, e.g. package = \"ha-mcp==8.5.0\"")
        ha_mcp = HaMcp(package=table["package"], env=_env_table("ha_mcp.env", table.get("env", {})))
    secrets_table = data.get("secrets", {})
    secrets = _secret_files(path, root, secrets_table)
    return Project(
        root=root,
        config=at("config", "ha-config"),
        desired=at("desired", "desired"),
        exports=at("exports", "exports"),
        rsyncignore=at("rsyncignore", ".rsyncignore"),
        skip_dirs=frozenset(data.get("check", {}).get("skip_dirs", ["www"])),
        allow_dirty=bool(data.get("guard", {}).get("allow_dirty", True)),
        instances=instances,
        ha_mcp=ha_mcp,
        secrets=secrets,
        secrets_state=(root / secrets_table.get("state", ".hass-ops/secrets.json")).resolve(),
    )


def _secret_files(path: Path, root: Path, table: object) -> tuple[SecretFile, ...]:
    if not isinstance(table, dict):
        raise ProjectError(f"{path}: [secrets] must be a table")
    entries = table.get("files", [])
    if not isinstance(entries, list):
        raise ProjectError(f"{path}: secrets.files must be an array of tables, [[secrets.files]]")
    files: list[SecretFile] = []
    for n, entry in enumerate(entries, 1):
        where = f"{path}: [[secrets.files]] #{n}"
        if not isinstance(entry, dict):
            raise ProjectError(f"{where} must be a table")
        remote, local, kind = entry.get("remote"), entry.get("local"), entry.get("kind", "keyed")
        if not isinstance(remote, str) or not remote.startswith("/"):
            raise ProjectError(f"{where}: remote must be an absolute path on the instance")
        if not isinstance(local, str) or not local or Path(local).is_absolute():
            raise ProjectError(f"{where}: local must be a path relative to {FILENAME}")
        if kind not in SECRET_KINDS:
            raise ProjectError(f"{where}: kind must be one of {', '.join(SECRET_KINDS)}")
        files.append(SecretFile(remote=remote, local=(root / local).resolve(), kind=kind))
    remotes = [f.remote for f in files]
    if len(set(remotes)) != len(remotes):
        raise ProjectError(f"{path}: two [[secrets.files]] entries name the same remote path")
    return tuple(files)


# Set by `hass-ops ha-mcp` from the instance itself; a table that tried to set them would be ignored or would
# undo the read_only setting, so it is refused instead.
RESERVED_MCP_ENV = frozenset({"HOMEASSISTANT_URL", "HOMEASSISTANT_TOKEN", "READ_ONLY_MODE"})


def _env_table(where: str, table: object) -> dict[str, str]:
    if not isinstance(table, dict):
        raise ProjectError(f"[{where}] must be a table of NAME = \"value\"")
    env: dict[str, str] = {}
    for key, value in table.items():
        if key in RESERVED_MCP_ENV:
            hint = "use read_only in [instances.<name>.ha_mcp]" if key == "READ_ONLY_MODE" else "hass-ops sets it"
            raise ProjectError(f"[{where}] may not set {key}: {hint}")
        if isinstance(value, bool):
            value = "true" if value else "false"
        if not isinstance(value, (str, int)):
            raise ProjectError(f"[{where}] {key} must be a string, number or boolean")
        env[key] = str(value)
    return env


def _mcp_settings(where: str, table: object) -> McpSettings:
    if not isinstance(table, dict):
        raise ProjectError(f"[{where}] must be a table")
    read_only = table.get("read_only", True)
    if not isinstance(read_only, bool):
        raise ProjectError(f"[{where}] read_only must be true or false")
    return McpSettings(read_only=read_only, env=_env_table(f"{where}.env", table.get("env", {})))


_current: Project | None = None


def activate(project_dir: Path | None = None, instance: str | None = None) -> tuple[Project, Instance]:
    """Load the project and select the instance for this process.

    The chosen instance is published to the environment (HA_INSTANCE, HA_<NAME>_URL, HA_<NAME>_SSH and, when
    it was not already set, HA_<NAME>_TOKEN from token_command) so the clients and deploy.sh read one answer.
    The file wins over anything already set for URL and ssh host; the environment wins for the token.
    """
    global _current
    _current = load(find(project_dir))
    target = _current.instance(instance)
    prefix = f"HA_{target.name.upper()}"
    os.environ["HA_INSTANCE"] = target.name
    os.environ[f"{prefix}_URL"] = target.url
    if target.ssh:
        os.environ[f"{prefix}_SSH"] = target.ssh
    if not os.environ.get(f"{prefix}_TOKEN") and target.token_command:
        os.environ[f"{prefix}_TOKEN"] = run_token_command(target)
    print(f"project={_current.root}  instance={target.name}  url={target.url}", file=sys.stderr)
    return _current, target


def run_token_command(target: Instance) -> str:
    """Run an instance's token_command and return its first line. The token is never printed."""
    assert target.token_command
    try:
        result = subprocess.run(
            target.token_command, shell=True, capture_output=True, text=True, timeout=60, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise ProjectError(f"token_command for {target.name!r} timed out") from exc
    token = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
    if result.returncode != 0 or not token:
        detail = (result.stderr.strip().splitlines() or ["no output"])[-1].rstrip(".")
        raise ProjectError(
            f"token_command for {target.name!r} failed (exit {result.returncode}): {detail}. "
            f"Set HA_{target.name.upper()}_TOKEN instead, or fix the command in {FILENAME}."
        )
    return token


def current() -> Project:
    """The project activated for this process; loads it from the working directory if none was."""
    global _current
    if _current is None:
        _current = load(find())
    return _current
