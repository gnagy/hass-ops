"""Refuse to push a checkout to an instance when it is not what the repository holds.

`deploy` rsyncs whatever is checked out, and `apply --write` reconciles toward whatever `desired/` holds on
disk. When the config repo is worked on from more than one checkout, a checkout that is behind its upstream
silently reverts the instance to older config, and uncommitted edits put state on the instance that no commit
describes. Before either writes, the checkout must be:

  clean       no modified, staged or untracked files under the paths being pushed
  not behind  its branch's upstream, after a `git fetch`

Uncommitted changes are normally allowed: a change is tested on the instance before it is committed, and the
last commit is the way back. `inspect` and `guard` take that as `allow_dirty`, which the project sets (`[guard]`
in hass-ops.toml, true by default): "clean" is then only a note, listing the files that go out with no commit
behind them. With `allow_dirty = false` they refuse instead. "Not behind" is not negotiable either way, since
that is the one that reverts the instance.

Ahead passes, so an experiment can go out without being pushed, with a note that another checkout's next
deploy will replace it. Everything else refuses with the reason and the git command that fixes it: diverged,
no upstream, a detached HEAD, a fetch that fails (offline), no repository at all. `--allow-stale` downgrades
the refusal to a warning, for emergencies. A dry run reports the same problems without refusing.

Stdlib only.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

EXIT_STALE = 4
FETCH_TIMEOUT = 60
_SHOW_DIRTY = 10


@dataclass(frozen=True)
class Problem:
    reason: str
    fix: str


@dataclass
class Report:
    problems: list[Problem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _git(cwd: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
        stdin=subprocess.DEVNULL, timeout=timeout, check=False,
    )


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "no output"


def inspect(
    start: Path, paths: Sequence[Path], fetch: bool = True, action: str = "deploy", allow_dirty: bool = False
) -> Report:
    """Check the repository holding `start`: clean under `paths` (a note when `allow_dirty`), and not behind."""
    report = Report()
    top_result = _git(start, "rev-parse", "--show-toplevel")
    if top_result.returncode != 0:
        report.problems.append(Problem(
            f"{start} is not in a git repository, so there is no telling what it holds",
            "put the project under git",
        ))
        return report
    top = Path(top_result.stdout.strip()).resolve()
    g = f"git -C {top}"

    inside = [p.resolve() for p in paths if p.resolve().is_relative_to(top)]
    for path in paths:
        if not path.resolve().is_relative_to(top):
            report.notes.append(f"{path} is outside {top}: not checked")
    if inside:
        status = _git(top, "status", "--porcelain=v1", "--untracked-files=all", "--",
                      *(str(p.relative_to(top)) for p in inside))
        if status.returncode != 0:
            report.problems.append(Problem(f"git status failed: {_last_line(status.stderr)}", f"{g} status"))
        elif dirty := status.stdout.splitlines():
            shown = "\n".join(f"      {line}" for line in dirty[:_SHOW_DIRTY])
            more = f"\n      ... and {len(dirty) - _SHOW_DIRTY} more" if len(dirty) > _SHOW_DIRTY else ""
            if allow_dirty:
                report.notes.append(
                    f"{len(dirty)} uncommitted or untracked file(s) go out that no commit holds, so the working "
                    f"tree is their only copy until committed:\n{shown}{more}"
                )
            else:
                report.problems.append(Problem(
                    f"{len(dirty)} uncommitted or untracked file(s) would go out that no commit holds:\n{shown}{more}",
                    f"commit them (or `{g} stash -u`), then run again",
                ))

    branch_result = _git(top, "symbolic-ref", "-q", "--short", "HEAD")
    if branch_result.returncode != 0:
        report.problems.append(Problem("HEAD is detached, so it has no upstream to compare with",
                                       f"{g} switch <branch>"))
        return report
    branch = branch_result.stdout.strip()

    upstream_result = _git(top, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    if upstream_result.returncode != 0:
        report.problems.append(Problem(
            f"branch {branch} has no upstream, so nothing says whether another checkout is ahead of it",
            f"{g} branch --set-upstream-to=origin/{branch}",
        ))
        return report
    upstream = upstream_result.stdout.strip()

    if fetch:
        remote = _git(top, "config", f"branch.{branch}.remote").stdout.strip() or "origin"
        try:
            fetched = _git(top, "fetch", "--quiet", remote, timeout=FETCH_TIMEOUT)
            fetch_error = _last_line(fetched.stderr) if fetched.returncode != 0 else None
        except subprocess.TimeoutExpired:
            fetch_error = f"timed out after {FETCH_TIMEOUT}s"
        if fetch_error:
            report.problems.append(Problem(
                f"`git fetch {remote}` failed ({fetch_error}), so {upstream} may be out of date "
                "and being behind cannot be ruled out",
                f"get the remote reachable and `{g} fetch {remote}`",
            ))
            return report

    counts = _git(top, "rev-list", "--left-right", "--count", f"HEAD...{upstream}")
    if counts.returncode != 0:
        report.problems.append(Problem(f"cannot compare with {upstream}: {_last_line(counts.stderr)}",
                                       f"{g} status"))
        return report
    ahead, behind = (int(n) for n in counts.stdout.split())
    if ahead and behind:
        report.problems.append(Problem(
            f"{branch} has diverged from {upstream}: {ahead} commit(s) here are not there, and {behind} there "
            "are not here. Going out as is would revert theirs",
            f"{g} pull --rebase, review the result, then run again",
        ))
    elif behind:
        report.problems.append(Problem(
            f"{branch} is {behind} commit(s) behind {upstream}: going out as is would revert them",
            f"{g} pull --ff-only",
        ))
    elif ahead:
        report.notes.append(
            f"{ahead} commit(s) on {branch} are not pushed to {upstream}: "
            f"another checkout's next {action} will replace them"
        )
    return report


def guard(
    start: Path, paths: Sequence[Path], *, action: str, enforce: bool, allow_stale: bool, allow_dirty: bool = False
) -> int:
    """Inspect, print the outcome to stderr, and return 0 to go ahead or EXIT_STALE to refuse.

    `enforce` is false for a dry run: problems are reported, never refused. `allow_dirty` is the project's
    setting that uncommitted changes may go out, with a note.
    """
    report = inspect(start, paths, action=action, allow_dirty=allow_dirty)
    for note in report.notes:
        print(f"note: {note}", file=sys.stderr)
    if not report.problems:
        return 0
    if not enforce:
        label = f"a real {action} would refuse"
    elif allow_stale:
        label = "WARNING (--allow-stale)"
    else:
        label = f"REFUSING to {action}"
    for problem in report.problems:
        print(f"{label}: {problem.reason}\n  fix: {problem.fix}", file=sys.stderr)
    if enforce and not allow_stale:
        print("In an emergency, --allow-stale goes ahead anyway.", file=sys.stderr)
        return EXIT_STALE
    return 0
