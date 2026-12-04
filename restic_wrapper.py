"""Wrapper around restic CLI with JSON output."""
import json
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Machine:
    name: str
    bu_user: str
    ssh_cmd: str
    repo_path: str


@dataclass
class Snapshot:
    id: str
    short_id: str
    time: datetime
    paths: list[str]
    hostname: str
    username: str
    tags: list[str] = field(default_factory=list)


@dataclass
class Node:
    name: str
    type: str  # "dir" or "file"
    path: str
    size: int
    mtime: str
    permissions: str


def load_machines(clients_file: str) -> list[Machine]:
    """Parse the clients file into Machine objects."""
    machines = []
    with open(clients_file) as f:
        lines = [l.rstrip("\n") for l in f.readlines()]
    i = 0
    while i < len(lines):
        # Skip blank lines
        if not lines[i].strip():
            i += 1
            continue
        if i + 3 >= len(lines):
            break
        machines.append(Machine(
            name=lines[i].strip(),
            bu_user=lines[i + 1].strip(),
            ssh_cmd=lines[i + 2].strip(),
            repo_path=lines[i + 3].strip(),
        ))
        i += 4
    return machines


def is_repo(path: str) -> bool:
    """Cheap structural check for a restic repo: a 'config' file and a 'keys' dir.
    Needs no password. restic itself will complain if it is a false positive."""
    return os.path.isfile(os.path.join(path, "config")) and os.path.isdir(os.path.join(path, "keys"))


def _repo_label(dirname: str) -> str:
    """Friendly label for a repo folder: 'repo-pg-app' -> 'pg-app'."""
    if dirname.startswith("repo-") and len(dirname) > len("repo-"):
        return dirname[len("repo-"):]
    return dirname


def discover_repos(path: str) -> list[tuple[str, str]]:
    """Resolve a clients-file path into (label, repo_path) pairs.

    If the path is itself a repo, it is the only entry. Otherwise each immediate
    subfolder that looks like a repo is listed. A folder named 'repo' sorts first
    so it becomes the default; the rest are alphabetical.
    """
    if not path:
        return []
    if is_repo(path):
        return [(_repo_label(os.path.basename(path.rstrip("/"))), path)]
    try:
        names = sorted(n for n in os.listdir(path) if not n.startswith("."))
    except OSError:
        return []
    found = []
    for n in names:
        sub = os.path.join(path, n)
        if os.path.isdir(sub) and is_repo(sub):
            found.append((_repo_label(n), sub))
    found.sort(key=lambda r: (os.path.basename(r[1]) != "repo", r[0]))
    return found


def explain_no_repos(path: str) -> str:
    """Human-readable reason why discover_repos(path) came back empty."""
    if not os.path.exists(path):
        return "path does not exist in the container (is it mounted?)"
    if not os.path.isdir(path):
        return "path is not a directory"
    try:
        names = sorted(os.listdir(path))
    except OSError as e:
        return f"cannot read directory: {e}"
    if not names:
        return "directory is empty"
    parts = []
    for n in names[:8]:
        sub = os.path.join(path, n)
        if os.path.isdir(sub):
            cfg = "Y" if os.path.isfile(os.path.join(sub, "config")) else "N"
            keys = "Y" if os.path.isdir(os.path.join(sub, "keys")) else "N"
            parts.append(f"{n}/(config={cfg} keys={keys})")
        else:
            parts.append(n)
    more = f" +{len(names) - 8} more" if len(names) > 8 else ""
    return "saw: " + ", ".join(parts) + more


def _run(repo_path: str, password: str, args: list[str], timeout: int = 600, json_output: bool = False) -> subprocess.CompletedProcess:
    """Run a restic command against a local repo."""
    env = os.environ.copy()
    env["RESTIC_PASSWORD"] = password
    cmd = ["restic", "--repo", repo_path]
    if json_output:
        cmd.append("--json")
    cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


def list_snapshots(repo_path: str, password: str) -> list[Snapshot]:
    """List all snapshots in a repo. Returns [] on any error."""
    snaps, _ = list_snapshots_checked(repo_path, password)
    return snaps or []


def _parse_snapshots(data: list) -> list[Snapshot]:
    snapshots = []
    for s in data:
        try:
            t = datetime.fromisoformat(s["time"].replace("Z", "+00:00"))
        except (ValueError, KeyError):
            continue
        snapshots.append(Snapshot(
            id=s.get("id", ""),
            short_id=s.get("short_id", ""),
            time=t,
            paths=s.get("paths", []),
            hostname=s.get("hostname", ""),
            username=s.get("username", ""),
            tags=s.get("tags") or [],
        ))
    return snapshots


def list_snapshots_checked(repo_path: str, password: str) -> tuple[list[Snapshot] | None, str]:
    """List snapshots, returning (None, error) on failure so callers can tell
    'no snapshots' from 'could not read the repo'."""
    result = _run(repo_path, password, ["snapshots"], json_output=True)
    if result.returncode != 0:
        return None, (result.stderr or result.stdout).strip()
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        return None, f"bad JSON from restic snapshots: {e}"
    return _parse_snapshots(data or []), ""


def list_locks(repo_path: str, password: str) -> tuple[list[str] | None, str]:
    """Return lock IDs in the repo, or (None, error)."""
    r = _run(repo_path, password, ["list", "locks", "--no-lock"])
    if r.returncode != 0:
        return None, (r.stderr or r.stdout).strip()
    return [l for l in r.stdout.split() if l], ""


def check(repo_path: str, password: str) -> tuple[bool, str]:
    """Run 'restic check' (structure only, no --read-data)."""
    r = _run(repo_path, password, ["check"], timeout=3600)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def dump_file(repo_path: str, password: str, snapshot_id: str, path: str, no_lock: bool = False) -> tuple[bool, str]:
    """Read one file from a snapshot to memory ('restic dump'). Returns (ok, contents or error).
    no_lock: read without creating a lock file (for frequent interactive lookups)."""
    args = ["dump", *(["--no-lock"] if no_lock else []), snapshot_id, path]
    r = _run(repo_path, password, args, timeout=120)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip()
    return True, r.stdout


def forget_batch(repo_path: str, password: str, ids: list[str], batch_size: int = 50) -> tuple[bool, str]:
    """Forget snapshots by ID, several per restic call. Does not prune or chown."""
    out = []
    ok = True
    for i in range(0, len(ids), max(1, batch_size)):
        chunk = ids[i:i + batch_size]
        r = _run(repo_path, password, ["forget", *chunk])
        if r.returncode != 0:
            ok = False
            out.append(f"ERROR forgetting {' '.join(chunk)}: {r.stderr.strip()}")
        else:
            out.append(f"Forgot {len(chunk)} snapshot(s)")
    return ok, "\n".join(out)


def ls_snapshot(repo_path: str, password: str, snapshot_id: str) -> list[Node]:
    """List files in a snapshot."""
    result = _run(repo_path, password, ["ls", snapshot_id], json_output=True)
    if result.returncode != 0:
        return []
    nodes = []
    for line in result.stdout.strip().split("\n"):
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("struct_type") != "node":
            continue
        nodes.append(Node(
            name=obj.get("name", ""),
            type=obj.get("type", ""),
            path=obj.get("path", ""),
            size=obj.get("size", 0),
            mtime=obj.get("mtime", ""),
            permissions=obj.get("permissions", ""),
        ))
    return nodes


def _fix_repo_ownership(repo_path: str) -> str:
    """Fix ownership of repo files after root operations.
    Uses stat on the repo dir to get the correct UID/GID."""
    try:
        stat = os.stat(repo_path)
        uid = stat.st_uid
        gid = stat.st_gid
    except OSError as e:
        return f"WARNING: could not stat repo: {e}"
    r = subprocess.run(["chown", "-R", f"{uid}:{gid}", repo_path], capture_output=True, text=True)
    if r.returncode != 0:
        return f"WARNING: chown failed: {r.stderr}"
    return ""


def forget_snapshots(repo_path: str, password: str, ids: list[str]) -> str:
    """Forget (delete) snapshots by ID, then fix ownership."""
    results = []
    for sid in ids:
        r = _run(repo_path, password, ["forget", sid])
        if r.returncode != 0:
            results.append(f"ERROR forgetting {sid}: {r.stderr}")
        else:
            results.append(f"Forgot {sid}")
    warn = _fix_repo_ownership(repo_path)
    if warn:
        results.append(warn)
    return "\n".join(results)


def prune(repo_path: str, password: str) -> str:
    """Prune unreferenced data from the repo, then fix ownership."""
    r = _run(repo_path, password, ["prune"], timeout=1800)
    if r.returncode != 0:
        return f"ERROR: {r.stderr}\n{r.stdout}"
    warn = _fix_repo_ownership(repo_path)
    if warn:
        return (r.stdout or "Prune completed.") + f"\n{warn}"
    return r.stdout or "Prune completed."


def stats(repo_path: str, password: str, mode: str = "restore-size") -> dict:
    """Get repo stats. mode 'restore-size' (restic's default) sums every snapshot's full size;
    'raw-data' is what is actually stored in the repo."""
    r = _run(repo_path, password, ["stats", "--mode", mode], json_output=True)
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return {}


def restore(repo_path: str, password: str, snapshot_id: str, target: str, include: str | None = None, extra_args: list[str] | None = None) -> str:
    """Restore a snapshot or specific path."""
    args = ["restore", snapshot_id, "--target", target]
    if include:
        args.extend(["--include", include])
    if extra_args:
        args.extend(extra_args)
    r = _run(repo_path, password, args, timeout=1800)
    cmd_info = f"\nCOMMAND: restic --repo {repo_path} {' '.join(args)}"
    if r.returncode != 0:
        return f"ERROR: {r.stderr}\n{r.stdout}{cmd_info}"
    return (r.stdout or "Restore completed.") + cmd_info
    return r.stdout or "Restore completed."


def format_size(size_bytes: int) -> str:
    """Format bytes into human-readable size."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 ** 2:
        return f"{size_bytes / 1024:.1f} K"
    elif size_bytes < 1024 ** 3:
        return f"{size_bytes / 1024**2:.1f} M"
    else:
        return f"{size_bytes / 1024**3:.1f} G"


REMOTE_MOUNT_BASE = "/mnt/restic_tui/restore.remote"


def check_sshfs_installed() -> bool:
    """Check if sshfs is available."""
    r = subprocess.run(["which", "sshfs"], capture_output=True)
    return r.returncode == 0


def parse_ssh_string(ssh_cmd: str) -> tuple[str | None, str | None, str | None]:
    """Extract user@host, identity file, and port from SSH connect string.
    Uses only -p and -i; other options (and their values) are ignored. Returns (user@host, identity_file, port)."""
    parts = ssh_cmd.split()
    user_host = None
    identity_file = None
    port = None
    skip_next = False
    i = 0
    while i < len(parts):
        p = parts[i]
        if skip_next:
            skip_next = False
            i += 1
            continue
        if p == "ssh":
            i += 1
            continue
        if p == "-R":
            skip_next = True  # skip the option value
            i += 1
            continue
        if p == "-p":
            if i + 1 < len(parts):
                port = parts[i + 1]
                skip_next = True
            i += 1
            continue
        if p == "-i":
            if i + 1 < len(parts):
                identity_file = parts[i + 1]
                skip_next = True
            i += 1
            continue
        if not p.startswith("-"):
            user_host = p
        i += 1
    return user_host, identity_file, port


PUSH_KNOWN_HOSTS = "/mnt/restic_tui/push_known_hosts"


def _push_target(machine: Machine) -> tuple[str | None, str, str]:
    """(user@host, host, port) for push restores, from the clients-file SSH line."""
    user_host, _identity, port = parse_ssh_string(machine.ssh_cmd)
    if not user_host:
        return None, "", ""
    return user_host, user_host.split("@")[-1], port or "22"


def _ssh_opts(key: str, known_hosts: str) -> list[str]:
    """Options for push-restore connections: only the restore key, strict host keys from our own file."""
    return ["-o", f"IdentityFile={key}", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "ConnectTimeout=15"]


def host_key_status(machine: Machine, known_hosts: str = PUSH_KNOWN_HOSTS) -> dict:
    """Compare the target's current host keys with the saved ones.
    Returns {'state': 'known'|'new'|'changed'|'error', 'scanned': [...lines], 'fingerprints': [...],
    'saved_fingerprints': [...], 'error': str}."""
    user_host, host, port = _push_target(machine)
    if not user_host:
        return {"state": "error", "error": "could not parse user@host from the clients file"}
    r = subprocess.run(["ssh-keyscan", "-T", "10", "-p", port, host], capture_output=True, text=True, timeout=30)
    scanned = [l for l in r.stdout.splitlines() if l.strip() and not l.startswith("#")]
    if not scanned:
        return {"state": "error", "error": f"no host key from {host}:{port} ({(r.stderr or '').strip()[-200:]})"}

    def fps(lines: list[str]) -> list[str]:
        if not lines:
            return []
        f = subprocess.run(["ssh-keygen", "-lf", "-"], input="\n".join(lines) + "\n", capture_output=True, text=True)
        return [l.strip() for l in f.stdout.splitlines() if l.strip()]

    spec = host if port == "22" else f"[{host}]:{port}"
    saved = []
    if os.path.exists(known_hosts):
        f = subprocess.run(["ssh-keygen", "-F", spec, "-f", known_hosts], capture_output=True, text=True)
        saved = [l for l in f.stdout.splitlines() if l.strip() and not l.startswith("#")]
    key_of = lambda line: tuple(line.split()[1:3])  # (type, base64)
    if not saved:
        state = "new"
    elif {key_of(l) for l in saved} & {key_of(l) for l in scanned}:
        state = "known"
    else:
        state = "changed"
    return {"state": state, "scanned": scanned, "fingerprints": fps(scanned),
            "saved_fingerprints": fps(saved), "spec": spec, "error": ""}


def trust_host(status: dict, known_hosts: str = PUSH_KNOWN_HOSTS) -> None:
    """Save the scanned host keys (replacing any old ones for that host)."""
    if os.path.exists(known_hosts):
        subprocess.run(["ssh-keygen", "-R", status["spec"], "-f", known_hosts], capture_output=True)
        try:
            os.remove(known_hosts + ".old")
        except OSError:
            pass
    with open(known_hosts, "a") as f:
        f.write("\n".join(status["scanned"]) + "\n")


def _sftp_batch(machine: Machine, key: str, commands: str, known_hosts: str) -> subprocess.CompletedProcess:
    user_host, _host, port = _push_target(machine)
    return subprocess.run(["sftp", "-b", "-", "-P", port, *_ssh_opts(key, known_hosts), user_host],
                          input=commands, capture_output=True, text=True, timeout=30)


def push_key_works(machine: Machine, key: str, known_hosts: str = PUSH_KNOWN_HOSTS) -> tuple[bool, str]:
    """True if the restore key is installed on the target (an SFTP 'pwd' succeeds)."""
    r = _sftp_batch(machine, key, "pwd\n", known_hosts)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def sshfs_mount(machine: Machine, remote_path: str, key: str, known_hosts: str = PUSH_KNOWN_HOSTS) -> tuple[bool, str]:
    """Mount a remote path via SSHFS with the push-restore key. Returns (success, mount path or message)."""
    user_host, _host, port = _push_target(machine)
    if not user_host:
        return False, "Could not parse user@host from SSH string"

    local_mount = f"{REMOTE_MOUNT_BASE}/{machine.name}"
    os.makedirs(local_mount, exist_ok=True)

    r = subprocess.run(["mountpoint", "-q", local_mount])
    if r.returncode == 0:
        return True, local_mount

    # Create the remote directory over SFTP (the restore key allows SFTP only); '-' ignores "already exists"
    _sftp_batch(machine, key, f"-mkdir {remote_path}\n", known_hosts)

    r = subprocess.run(["sshfs", "-p", port, *_ssh_opts(key, known_hosts), f"{user_host}:{remote_path}", local_mount],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        return False, f"SSHFS mount failed: {r.stderr.strip()}"

    r = subprocess.run(["mountpoint", "-q", local_mount])
    if r.returncode != 0:
        return False, "Mount verification failed"
    return True, local_mount


def sshfs_unmount(machine_name: str) -> str:
    """Unmount SSHFS for a machine."""
    local_mount = f"{REMOTE_MOUNT_BASE}/{machine_name}"
    r = subprocess.run(["mountpoint", "-q", local_mount])
    if r.returncode != 0:
        return "Not mounted"
    r = subprocess.run(["fusermount", "-u", local_mount], capture_output=True, text=True)
    if r.returncode != 0:
        return f"Unmount failed: {r.stderr}"
    try:
        os.rmdir(local_mount)
    except OSError:
        pass
    return "Unmounted"


def cleanup_stale_mounts() -> list[str]:
    """Clean up any stale SSHFS mounts from previous runs."""
    results = []
    if not os.path.exists(REMOTE_MOUNT_BASE):
        return results
    for name in os.listdir(REMOTE_MOUNT_BASE):
        mount_path = f"{REMOTE_MOUNT_BASE}/{name}"
        if not os.path.isdir(mount_path):
            continue
        r = subprocess.run(["mountpoint", "-q", mount_path])
        if r.returncode == 0:
            subprocess.run(["fusermount", "-u", mount_path], capture_output=True)
            results.append(f"Unmounted stale: {mount_path}")
        try:
            os.rmdir(mount_path)
            results.append(f"Removed: {mount_path}")
        except OSError:
            pass
    return results


def check_remote_contents(local_mount: str) -> bool:
    """Check if the remote mount point has any existing files."""
    try:
        entries = os.listdir(local_mount)
        return len(entries) > 0
    except OSError:
        return False
