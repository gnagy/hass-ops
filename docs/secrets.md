# Sync secrets

`secrets.yaml` files are not in git, and `deploy` never sends or deletes them. So neither git nor the
config sync can tell you which copy of a secret is current: the one on the instance, edited in a UI such
as the ESPHome Device Builder, or the one on your machine, used to validate and build locally.
`hass-ops secrets` syncs those files on their own, and refuses whenever a sync could lose an edit.

```shell
hass-ops secrets pull           # copy the instance's files down
hass-ops secrets diff           # what differs, by key name; never a value
hass-ops secrets push           # what a push would change; nothing is written
hass-ops secrets push --write   # write it
```

## Which files

List them in `hass-ops.toml`, one `[[secrets.files]]` table each:

```toml
[[secrets.files]]
remote = "/config/secrets.yaml"
local = "ha-config/secrets.yaml"
kind = "keyed"

[[secrets.files]]
remote = "/config/esphome/secrets.yaml"
local = "ha-config/esphome/secrets.yaml"
kind = "keyed"
```

`remote` is an absolute path on the instance, and doesn't have to be under `/config`. `local` is relative
to `hass-ops.toml` and **must be ignored by git**: both commands refuse otherwise.

| `kind`   | For                                                                     | `diff` shows                               |
|----------|-------------------------------------------------------------------------|--------------------------------------------|
| `keyed`  | A flat YAML map of `name: value`, as Home Assistant's and ESPHome's are | each key only here, only there, or differs |
| `opaque` | Any other file: a private key, a certificate, a token                   | whether the file differs, and both sizes   |

## What makes it safe

After every pull or push, hass-ops records which instance the local copies came from and a fingerprint of
each file on both sides. It keeps that in `[secrets] state`, `.hass-ops/secrets.json` by default, per
machine; ignore it in git. That record is what the refusals check:

- **`push` refuses if a file changed on the instance since your last pull**: someone edited it in a UI, or
  pushed from another machine. Pull, make your edit again, then push.
- **`pull` refuses if a local copy changed since your last pull or push** and differs from the instance:
  that is an edit nobody pushed. Push it, move it aside, or pass `--force` to take the instance's copy.
- **A copy pulled from one instance is never pushed to another.** `push -i test` after a pull from prod
  refuses until you pull from test.
- **Nothing is deleted.** A file missing on one side is reported. Push refuses to remove a file from the
  instance.
- **A keyed file that isn't a flat YAML map is never pushed.** It would break whatever loads it.
- **No value is printed**, not even in an error: a YAML error gives the line number only.

The first pull on a machine that already has local copies refuses for any file that differs from the
instance, because nothing recorded where it came from. Compare with `diff`, then move the local file out of
the repository, pull, and copy your additions back in. Don't just rename it beside the original: git may
ignore `secrets.yaml` but not `secrets.local.yaml`.

## Checking references

`hass-ops check`, which `deploy` runs first, also checks every `!secret` in the config against the local
secrets files, looking in the file's own directory and then each parent, as Home Assistant does. A name no
secrets file has fails the check, so a yaml whose secret is missing does not deploy. A secret nothing uses
is only a warning: a device taken out for a while keeps its secrets. With no local secrets file at all, the
names are reported as unchecked: pull first.

## After a push

Home Assistant and ESPHome read secrets when a file that uses them loads. Reload what uses the changed
secret, restart if it is in `configuration.yaml` itself, or rebuild the ESPHome device.

Files go over ssh to the instance's `ssh` host, as `deploy`'s do. An existing file on the instance is
overwritten in place, so it keeps its owner and mode; a new one is created readable only by its owner.
