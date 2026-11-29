"""Two read-only Marketplace checks: can Marketplace download, and did what it downloaded arrive.

  resources   every Lovelace resource URL answers 200                    -> exit 1 if not
  preflight   the GitHub token Marketplace holds is accepted by GitHub   -> exit 1 if not

Marketplace is what HACS became: the same thing under a new name. Its config
entry domain is `marketplace`, not `hacs`, and its websocket commands and
`.storage` files were renamed with it. These checks look for `marketplace`
first and fall back to `hacs`, so an instance that still runs HACS works too.
`hass-ops hacs` remains as an alias for `hass-ops marketplace`.

Both checks exist because of one failure. HACS updated a plugin by deleting its
folder under www/community/ and then downloading the release asset. Once the
download was refused - the token had been revoked - and a card was left with
no files while HACS went on recording it as installed. Nothing said so until
dashboards showed "Custom element doesn't exist".

HACS never noticed the token was dead either. It only started reauth when a call
through its API wrapper raised an authentication error; plugin downloads took a
different path and just logged `<Plugin ...> 401`. So `preflight` before any
Marketplace update, `resources` after it.

`preflight` runs on the instance over SSH, because that is where the token is.
The token is read and used there and never printed or sent back - only GitHub's
status code, the rate limit and the entry's domain come out.

Exit codes: 0 ok, 1 findings, 2 could not reach the instance.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import NamedTuple

from hass_ops.ha_api import HaApiError, resolve_instance
from hass_ops.ha_ws import HaWs

TIMEOUT = 15

# Config entry domains, newest first. Both keep the GitHub token in data.token.
DOMAINS = ("marketplace", "hacs")

# Runs on the instance. Prints one line of four fields: the HTTP status, the
# core rate limit remaining and total, and the domain of the entry it used.
# With no entry it prints `NO_ENTRY - - -`, still four fields.
REMOTE_PREFLIGHT = r"""
import json, urllib.request, urllib.error
DOMAINS = %r
entries = json.load(open("/config/.storage/core.config_entries"))["data"]["entries"]
found = [e for d in DOMAINS for e in entries if e["domain"] == d]
if not found:
    print("NO_ENTRY - - -"); raise SystemExit
entry = found[0]
token = entry["data"].get("token", "")
req = urllib.request.Request(
    "https://api.github.com/rate_limit",
    headers={"Authorization": "token " + token, "User-Agent": "hass-ops"},
)
try:
    with urllib.request.urlopen(req, timeout=15) as r:
        core = json.load(r)["resources"]["core"]
        print(r.status, core["remaining"], core["limit"], entry["domain"])
except urllib.error.HTTPError as exc:
    print(exc.code, 0, 0, entry["domain"])
""" % (DOMAINS,)


class Preflight(NamedTuple):
    status: str
    remaining: str
    limit: str
    domain: str


def parse_preflight(stdout: str) -> Preflight | None:
    """The remote script's one line, or None if it printed something else."""
    fields = stdout.split()
    if len(fields) != 4:
        return None
    return Preflight(*fields)


def check_resources() -> int:
    instance, base_url, _ = resolve_instance()
    with HaWs() as ws:
        resources = ws.try_command("lovelace/resources") or []
    print(f"instance={instance}  resources={len(resources)}")

    failures = 0
    for resource in resources:
        url = resource["url"]
        full = url if url.startswith(("http://", "https://")) else f"{base_url}/{url.lstrip('/')}"
        try:
            with urllib.request.urlopen(full, timeout=TIMEOUT) as response:
                status = response.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        except urllib.error.URLError as exc:
            status = f"unreachable ({exc.reason})"
        if status == 200:
            print(f"ok       {url}")
        else:
            failures += 1
            print(f"BROKEN   {url}  -> {status}")

    if failures:
        print(f"\n{failures} resource(s) do not load; every card they define renders as an error.")
        print("A Marketplace plugin here was probably half-updated - run `hass-ops marketplace preflight`,")
        print("then redownload it.")
        return 1
    return 0


def report_preflight(instance: str, stdout: str) -> int:
    """Print the outcome of the remote script and return the exit code."""
    result = parse_preflight(stdout)
    if result is None:
        print(f"error: unexpected output from the instance: {stdout.strip()!r}", file=sys.stderr)
        return 2
    if result.status == "NO_ENTRY":
        print(f"instance={instance}  no config entry for {' or '.join(DOMAINS)}")
        print("Neither Marketplace nor HACS is set up on this instance.")
        return 1

    print(
        f"instance={instance}  domain={result.domain}  github_status={result.status}"
        f"  rate_limit={result.remaining}/{result.limit}"
    )
    if result.status == "200":
        return 0
    print("GitHub rejects the Marketplace token. Any Marketplace update will fail, and a plugin")
    print("update will delete the installed files first. Re-add the integration before updating.")
    return 1


def check_preflight() -> int:
    instance, _, _ = resolve_instance()
    ssh = os.environ.get(f"HA_{instance.upper()}_SSH")
    if not ssh:
        print(f"error: HA_{instance.upper()}_SSH is not set: give the instance an `ssh` in hass-ops.toml.", file=sys.stderr)
        return 2

    result = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=10", ssh, "python3", "-"],
        input=REMOTE_PREFLIGHT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        print(f"error: ssh {ssh} failed: {result.stderr.strip()}", file=sys.stderr)
        return 2
    return report_preflight(instance, result.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("check", choices=["resources", "preflight"])
    args = parser.parse_args()
    try:
        return check_resources() if args.check == "resources" else check_preflight()
    except HaApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
