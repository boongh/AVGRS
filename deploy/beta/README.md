# Local private beta

Use Docker Engine 28 or newer, Docker Compose v2, Python 3.12 or newer for the operator commands, and Linux. Only the persistent setup requires a dedicated filesystem of at most 10 GiB. Run the operator commands from the repository root as your workstation user with access to the local Docker daemon. Use a local rootful daemon with ordinary UID mapping so the API can use your UID and GID on the mounted data and private files.

| Local endpoint | Access |
| --- | --- |
| `http://127.0.0.1:8100` | Observatory and same-origin API |
| `http://127.0.0.1:8101` | Agent health, research, work and artifact API |

The agent endpoint excludes invitations, token management, direction administration, development routes and the UI. Every forwarded request still uses the AVGRS authorization policy. The browser fetches `/beta-config.json` to discover the agent URL. API port 8000 stays on an internal Docker network. A beta build uses `VITE_BETA=true`.

## Interactive preview

To explore the compiled Observatory on this machine, keep ports 8100 and 8101 free and run the following from the repo root. Docker builds the images and runs them in the background. No sudo, permanent mount, `beta-init` or Cloudflare setup is needed.

```sh
make beta-preview
```

Open [the Observatory](http://127.0.0.1:8100). Paste the contents of `deploy/beta/.preview/owner_browser_pat` into the sign-in field. On Wayland, copy it without printing the credential in your terminal.

```sh
wl-copy --trim-newline < deploy/beta/.preview/owner_browser_pat
```

Clear the clipboard after signing in. Use **Tokens** to invite a second browser profile. The agent endpoint is `http://127.0.0.1:8101`. Running `make beta-preview` again issues a fresh eight-hour owner token and keeps the running containers. Previous tokens remain valid until expiry or revocation.

**Stopping the preview API erases all preview data**, including users and uploaded artifacts. The preview uses a separate Docker project with a 1.5 GiB in-memory filesystem and the usual 1 GiB reserve. For a clean reset, to pick up code changes or to free the ports before running the automated rehearsal or persistent beta, stop the preview and remove its credentials with the following command.

```sh
make beta-preview-down
```

## Rehearse without permanent setup

From the repository root, install Python 3.14+, uv, Node with npm, OpenSSL and Firefox at `/usr/bin/firefox`. Use the local Docker setup above. Keep ports 8100 and 8101 free. The temporary directory must be on a filesystem with at most 10 GiB capacity and more than 1 GiB free for the reserve plus test data. Check with `df -h "${TMPDIR:-/tmp}"`. Set `TMPDIR` to a suitable existing location if necessary.

```sh
uv sync --extra server
npm --prefix web ci
make beta-rehearse
```

This runs the beta checks and a disposable Compose project. It builds the real images, checks the compiled Observatory in Firefox, exercises two SDK participants, removes a temporary local TLS proxy, restarts the same images and restores a snapshot into fresh storage. The trial tears down its containers and temporary credentials. It leaves no Observatory running. Image builds can require downloads. No Cloudflare configuration, permanent mount or `beta-init` is needed. Check the test summary for skips if browser dependencies are missing. For the suite without the Docker trial use `make beta-test`.

## Prepare a bounded data filesystem

`make beta-init` creates two private bootstrap files and preserves any existing values. It prints the directory path. `BETA_LOCAL_DIR` defaults to `deploy/beta/.local`. `BETA_DATA_DIR` and `BETA_PRIVATE_DIR` default to `data` and `private` below it. Keep the secret files private and outside the data mount. Keep a separate protected copy of both files, especially the assignment secret, which must remain stable across restarts and restores.

Use an existing private dedicated filesystem if you already have one. For a fresh Fedora workstation, this example creates a new, fully allocated ext4 image owned by your account. It reserves the space up front and keeps SQLite, its journal, in-flight artifact files and committed blobs inside the filesystem cap. The mount has a per-mount SELinux context. Compose relabels only the two secret files it mounts. Global SELinux and FUSE settings stay as configured.

```bash
make beta-init
beta_home=$(realpath "${BETA_LOCAL_DIR:-deploy/beta/.local}")
export BETA_DATA_DIR="$beta_home/data"
mkdir -m 0700 -- "$BETA_DATA_DIR"
df -h -- "$beta_home"
```

Check for at least 12 GiB free on the backing filesystem before allocating a 10 GiB image. For a disposable smoke test, a 2 GiB image can hold small fixtures and the reserve. Create a fresh image using a unique filename. On Btrfs, set `+C` on the empty image before allocating it. Keep the path printed by `mktemp` for future mounts.

```bash
beta_image=$(mktemp "$beta_home/data.XXXXXX.img")
printf '%s\n' "$beta_image"
if [ "$(findmnt -no FSTYPE -T "$beta_home")" = btrfs ]; then
    chattr +C "$beta_image"
fi
fallocate -l 10G "$beta_image" && mkfs.ext4 -m 0 -E nodiscard "$beta_image"
```

Mount the newly formatted image under the private data directory. The following three commands use `sudo` for the mount and access-mode setup on the mounted filesystem. Use the same mount options for subsequent mounts. On Linux without SELinux, omit the `context` option. Use `findmnt --mountpoint "$BETA_DATA_DIR"` to confirm the source before changing its ownership.

```bash
sudo mount -o loop,nodev,nosuid,noexec,context=system_u:object_r:container_file_t:s0 \
    "$beta_image" "$BETA_DATA_DIR"
findmnt --mountpoint "$BETA_DATA_DIR" && \
    sudo chown "$(id -u):$(id -g)" "$BETA_DATA_DIR" && \
    sudo chmod 0700 "$BETA_DATA_DIR"
```

The operator checks that the path is a mount, and the API checks its capacity and ownership again before opening SQLite. The API has 2 CPUs, 2 GiB memory with no extra swap allowance, 128 processes, one Uvicorn worker, a read-only image and a 256 MiB temporary filesystem. The app enforces a 1 GiB write reserve and its beta transfer budgets. The operator checks the same free-space reserve for startup on empty storage and for backup or restore copies. Caddy limits JSON requests to 1 MiB and artifact uploads to 25 MiB. Artifact downloads are attachments served as `application/octet-stream`. Access logging is disabled and Docker rotates service logs within 250 MiB of configured log segments across the base and optional ingress.

## Start, use and stop

```bash
make beta-build
make beta-up
make beta-status
make beta-logs
```

Mint a short-lived owner browser credential locally. The command authenticates to `POST /api/v1/me/tokens` over loopback using the private bootstrap file and asks for an eight-hour PAT with label `owner-browser` and the owner's full permissions. It writes the once-returned token to `owner_browser_pat` in the private directory with mode `0600`. It sends the token to neither a terminal nor a command argument.

```bash
python3 deploy/beta/manage.py owner-pat
```

Open the Observatory on port 8100 and sign in with the PAT. Clear the clipboard after pasting. Use a second browser profile for the participant invitation and join flow. Sign out when finished. Script running in the Observatory origin could access credentials in that profile's session storage. For the SDK, use `http://127.0.0.1:8101` with a separate participant PAT.

`make beta-down` stops the project and keeps its filesystem, snapshots and credentials. Stop it before unmounting the data filesystem. To resume, mount the same image, export the same paths and run `make beta-up`. For an offline config check use `docker compose -f deploy/beta/compose.yaml config --quiet`. `make beta-test` runs `tests/v025` through the repository virtual environment.

## Recover a participant login

The participant must save the sign-in credential shown at join in a password manager. The browser session lasts at most eight hours. The credential lasts 30 days. Each agent PAT needs a label, limited scopes and an expiry within both 30 days and the remaining login lifetime. Issue separate PATs for each agent. Revoking a PAT leaves other credentials usable. Disabling an account revokes all its tokens and zeros its reputation. Use this only for offboarding.

For an expired or lost login, verify the participant privately and confirm the exact actor ID under Tokens. With the matching project virtual environment installed, stop the stack and use the offline command. Replace `alice` with that ID.

```sh
make beta-down
.venv/bin/python deploy/beta/manage.py recover-participant alice
make beta-up
```

This takes the data lock, checks the private bootstrap credential and rotates the active participant's unscoped login for another 30 days. It refuses administrators and disabled accounts. Transfer the new private file's contents securely to the verified participant, then remove that file. Existing scoped PATs keep their original deadlines. Revoke them separately if the old credential was compromised. The action appears in the overview. Recovery has no HTTP endpoint.

## Back up and restore

`make beta-backup` pauses the API for a consistent snapshot and restarts it if it was running. The default destination is a timestamped directory under `deploy/beta/.local/backups`. Use `BACKUP=/path/to/private/new-snapshot` to select a different destination. Backups use SQLite's backup API, check database integrity and verify the byte length and SHA-256 of each registered blob. The completed snapshot is published after those checks. Protect it as you would the live database and keep a copy off the workstation. Store the bootstrap and assignment files separately.

For a recovery rehearsal, stop the original stack and provision a second empty capped filesystem. Keep the original image intact. Point `BETA_DATA_DIR` to the new mount, keep the original `BETA_PRIVATE_DIR` and run the following commands. Restore refuses a mount with existing live data and validates the backup before installing it. A failed or interrupted rehearsal can be repeated on another fresh mount.

```bash
make beta-restore BACKUP=/path/to/private/snapshot
make beta-up
```

Keep ingress disconnected during recovery. A snapshot restores account and credential state as of the backup. Reapply any later account disables and token or invite revocations before reconnecting. Check outstanding invites that may have been consumed since the snapshot.

Sign into the recovered Observatory and check a known direction, a participant PAT and an artifact download. Stop the recovered stack before switching `BETA_DATA_DIR` back to the original mount. With both mounts retained, switching back requires only the operator environment setting and `make beta-up`.

## Optional ingress after owner approval

The external overlay is a separate Compose file. The local commands require only the base stack. For a later approved trial, provision a locally managed named tunnel and two distinct Cloudflare Access applications. Configure email allowlist and one-time PIN on the browser hostname and Service Auth on the agent hostname. Put the named tunnel's credential JSON in the private directory as `tunnel_credentials.json` with mode `0600`. Create `ingress.json` beside it with `tunnel_id`, `team_name`, `browser_host`, `agent_host`, `browser_audience` and `agent_audience`. Use the UUID for `tunnel_id`, the Access team slug and the distinct audience tag for each app. See [Cloudflare's origin Access validation documentation](https://developers.cloudflare.com/tunnel/reference/origin-parameters/).

`make beta-connect` explicitly starts the connector after the base stack is running. It generates hostname rules that require the corresponding Access audience and returns 404 for the default rule. The connector can reach a dedicated internal Caddy listener pair on 8200 and 8201. The preview routes remain on a separate network. `make beta-disconnect` stops and removes the connector and ingress proxy while the local stack keeps running. Validate the two Access audiences and their rejection cases before publishing or inviting anyone.
