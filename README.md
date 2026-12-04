# Restic TUI

A terminal UI for managing [Restic](https://restic.net/) backup snapshots across multiple machines. Built with Python/Textual, runs in Docker.

## What it does

- **List snapshots** for any machine with date range filtering
- **Browse snapshot contents** — full file tree with size, modified date, sortable
- **Restore locally** — to a staging directory on the backup server
- **Push restore to client** — SSHFS mount to remote machine, restore directly, unmount
- **Forget** (delete) snapshots in bulk with confirmation
- **Prune** unreferenced data from repos
- **Stats** — repo size, file count, snapshot count

## Architecture

The TUI runs on the backup server with direct filesystem access to all restic repositories. No network access needed for browse/list/delete/prune. For push-to-client restores, it uses SSHFS to mount the target machine's filesystem.

```
┌──────────────────────────────────────────────┐
│  restic-tui container (privileged)           │
│  Python/Textual TUI                          │
│  ├── Reads machine list from clients file    │
│  ├── Calls restic CLI directly               │
│  ├── Accesses repos via mounted volumes      │
│  └── SSHFS to clients for push restores      │
└──────────────────────────────────────────────┘
        │               │              │
   Repo volumes    SSH keys (ro)   SSHFS to clients
        │                              │
   /mnt/BACKUPS/<area>/           user@<machine>:/mnt/restic.restore
```

## Requirements

- Docker + Docker Compose
- Restic (included in container image)
- SSHFS (included in container image)
- SSH key access to client machines (for push restores)
- Direct filesystem access to restic repositories

## Quick Start

On the backup server:

```bash
# Pull deploy script from NAS and run it
scp user@nas:/home/user/restic-tui/deploy_from_nas.sh .
sh deploy_from_nas.sh

# Edit config and clients
vi /mnt/restic_tui/config.yaml
vi /mnt/restic_tui/clients

# Run
cd ~/restic-tui
docker compose run --rm restic-tui
```

## File Layout

```
~/restic-tui/                  # Build files
  ├── Dockerfile
  ├── docker-compose.yaml
  ├── app.py                   # TUI application
  ├── restic_wrapper.py        # Restic CLI wrapper
  ├── requirements.txt
  └── deploy_from_nas.sh       # Deployment script

/mnt/restic_tui/               # Runtime data (mounted rw)
  ├── config.yaml              # Config
  ├── clients                  # Machine list
  ├── restores/                # Local restore staging
  ├── restore.remote/          # SSHFS mount points (auto-managed)
  └── last_output.log          # Last command output
```

## Configuration

`/mnt/restic_tui/config.yaml`:

```yaml
clients_file: /mnt/restic_tui/clients
restic_password: ""
restore_dir: /mnt/restic_tui/restores
delete_batch_size: 50
```

## Clients File

Four lines per machine, blank line separator:

```
CLIENT1
bu_client1
ssh -i /path/to/key user@client1.example
/mnt/BACKUPS/<area>/bu_client1/repo

CLIENT2
bu_client2
ssh -p 2222 -i /path/to/key user@client2.example
/mnt/BACKUPS/<area>/bu_client2/repo
```

Fields: friendly name, backup username, SSH connect command, repo path.

The repo path can be either a repo itself or a **parent folder holding several repos**. If the path contains `config` and `keys/` it is used as the repo. Otherwise each immediate subfolder with `config` and `keys/` is offered in a Repo dropdown (hidden when only one is found). Other folders are ignored. The label is the folder name with a `repo-` prefix removed (`repo-pg-app` shows as `pg-app`), and a folder named `repo` is the default.

```
CLIENT3
bu_client3
ssh -i /path/to/key user@client3.example
/mnt/BACKUPS/<area>/bu_client3
```

Repos are rescanned each time a machine is selected, so a new repo appears without a restart. All repos currently share the one `restic_password`.

The SSH connect command is used for push-to-client restores. Only its user, host, port (`-p`) and key (`-i`) are used for the SSHFS mount; other options are ignored.

## Docker Mounts

| Host | Container | Mode | Purpose |
|------|-----------|------|---------|
| `/mnt/restic_tui` | `/mnt/restic_tui` | rw | Config, restores, mount points |
| `/mnt/BACKUPS` | `/mnt/BACKUPS` | rw | Restic repositories |
| `/home/user/.ssh` | `/home/user/.ssh` | ro | SSH keys for push restores |

Container runs as root (required for accessing repos owned by different `bu_*` users) and privileged (required for FUSE/SSHFS).

## Keybindings

### Main screen

| Key | Action |
|-----|--------|
| `l` | Load snapshots |
| `s` | Toggle sort (newest/oldest first) |
| `m` | Mark/unmark snapshot (advances cursor) |
| `a` | Mark all visible |
| `u` | Unmark all |
| `d` | Forget marked snapshots (with confirmation) |
| `p` | Prune repo (with confirmation) |
| `b` | Browse snapshot contents |
| `i` | Show repo stats: stored on disk, and the total of all snapshots |
| `q` | Quit |

**Small screens.** On a terminal narrower than the screen's content, the main screen pans sideways instead of cutting off controls: Left/Right (or Ctrl+Left/Right) move 10 columns per press, from any control except the date fields, which keep the arrows for the text cursor. The top bar, the list, the status line and the key help line all pan together. A wide terminal looks the same as before. `TUI_MIN_WIDTH` sets the width: unset or `auto` fits the widest of the top bar, the list and the key help line (about 125 columns); a number fixes it; `0` turns panning off. Set it in the shell that runs `docker compose`; the compose file passes it into the container.

**Canary column.** When a row is highlighted (on load, click, or up/down), the TUI reads that snapshot's `.backup_canary` with `restic dump --no-lock` and shows how long before the snapshot it was written: `0.1m`, `Stale 24.0h`, `Missing`, `Bad` (wrong path or unreadable), `1.0m Host?` (host differs), or `–` for paths with no canary configured. The full line is in the status bar. Rules and settings come from the `canary:` entry of the matching policy in the `prune:` config, so the TUI agrees with the morning report. While a lookup runs, row changes are ignored; results are cached until the TUI exits; moving down with `m` skips the lookup. A lookup takes from under a second on a small repo to a little longer on a large one.

### Browse screen

| Key | Action |
|-----|--------|
| `r` | Restore selected file/folder |
| `1` | Sort by name |
| `2` | Sort by size |
| `3` | Sort by modified date |
| `Esc` | Back to snapshot list |

### Restore options

- **Local Restore** — restore to staging directory on backup server
- **Push to Client** — SSHFS mount remote machine, restore directly, unmount
- **Overwrite policy** — always (default), if-changed, if-newer, never
- **Dry run** — preview what would be restored without writing

## Push-to-Client Restore Flow

Push restores use a dedicated key (`push_restore_key` in `config.yaml`), never the backup key, and connect with strict host-key checking against their own known-hosts file (`/mnt/restic_tui/push_known_hosts`).

1. **Host key.** If the target is new or its host key changed (for example after a rebuild), the screen shows the fingerprint(s) and waits for **Trust key** or **Cancel**. Compare with `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the target's console.
2. **Restore key.** If the key isn't installed on the target, the screen says where the `.pub` file is and to add it to the target's `/root/.ssh/authorized_keys`, then waits for **Continue** (test again) or **Cancel**. Install it only for the restore; suggested prefix: `restrict,from="<backup server>",command="/usr/lib/openssh/sftp-server"`.
3. Creates `/mnt/restic.restore` on the target over SFTP, mounts it via SSHFS, checks for existing files and waits for **Proceed**.
4. Runs restic restore with the selected overwrite policy, unmounts, reminds you to remove the key from the target, and writes the full log to `last_output.log`.

Stale SSHFS mounts from previous runs are automatically cleaned up on app startup.

## Scheduled Prune

`prune_job.py` runs daily from cron. It applies retention policies to every discovered repo, checks that backups are fresh, prunes, and emails a report. It doubles as an early warning when a machine stops backing up. Full design: [PRUNE_SPEC.md](PRUNE_SPEC.md). Config: the `prune:` section of `config.yaml` (see `config.sample.yaml`). SMTP settings: `/mnt/restic_tui/.env`.

```bash
# Preview, change nothing
docker compose run --rm --entrypoint python restic-tui /app/prune_job.py --dry-run
# One machine; lift the deletion cap for a one-time backlog cleanup
docker compose run --rm --entrypoint python restic-tui /app/prune_job.py --no-cap --machine WEB2
```

Cron on the backup server (`-T` because cron has no terminal):

```
0 6 * * * cd /home/user/restic-tui && /usr/bin/docker compose run --rm -T --entrypoint python restic-tui /app/prune_job.py >> /mnt/restic_tui/prune_cron.log 2>&1
```

Reports go to `/mnt/restic_tui/prune_reports/`. Tests (no restic needed): `python3 tests/test_prune_plan.py`.

## Disaster Recovery Workflow

1. Fresh Linux install on replacement machine
2. Paste SSH public key into `/root/.ssh/authorized_keys`
3. From backup server TUI: select machine, browse latest snapshot
4. Push restore `/root`, `/home`, `/mnt` to the new machine
5. SSH in, follow the restored build sheet to reconfigure services

## Platform

- Raspberry Pi (aarch64), Debian
- Docker + Docker Compose
- Python 3.12, Textual 1.0.0, Restic 0.18.0
