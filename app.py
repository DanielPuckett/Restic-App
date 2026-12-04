"""Restic Backup Manager TUI."""
from __future__ import annotations

import asyncio
import os
import subprocess
import yaml
from datetime import datetime, timedelta, timezone
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (
    DataTable, Footer, Header, Label, Select, Input, Button, Tree, Static, TextArea,
)

import restic_wrapper as restic
import prune_job

CONFIG_PATH = Path("/mnt/restic_tui/config.yaml")
PAN_STEP = 10  # columns per Left/Right press when panning


def min_width_setting() -> int | None:
    """TUI_MIN_WIDTH: the main screen is never narrower than this; a narrower terminal pans
    sideways instead (Left/Right, Ctrl+Left/Right). Unset or 'auto' = as wide as the widest of
    the top bar, the snapshot list and the key help line. A number = that width. 0 = off.
    Returns None for auto."""
    raw = os.environ.get("TUI_MIN_WIDTH", "auto").strip().lower()
    if raw in ("", "auto"):
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


class SnapshotTable(DataTable):
    """Row-cursor table. Left/Right pan the screen when it is wider than the terminal;
    otherwise they keep DataTable's behaviour (scroll the table's own columns)."""

    def action_cursor_left(self) -> None:
        if not self.app.pan(-1):
            super().action_cursor_left()

    def action_cursor_right(self) -> None:
        if not self.app.pan(1):
            super().action_cursor_right()


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


# ── Confirmation dialog ──────────────────────────────────────────────────────

class ConfirmScreen(ModalScreen[bool]):
    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-dialog"):
            yield Label(self.message, id="confirm-msg")
            with Horizontal(id="confirm-buttons"):
                yield Button("Yes", variant="error", id="yes")
                yield Button("No", variant="primary", id="no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


# ── Output screen ────────────────────────────────────────────────────────────

class OutputScreen(ModalScreen):
    BINDINGS = [Binding("escape", "dismiss", "Close")]

    def __init__(self, title: str, text: str) -> None:
        super().__init__()
        self.title_text = title
        self.output_text = text
        self.log_path = Path("/mnt/restic_tui/last_output.log")
        self.log_path.write_text(f"{title}\n{'=' * len(title)}\n{text}\n")

    def compose(self) -> ComposeResult:
        with Vertical(id="output-dialog"):
            yield Label(self.title_text, id="output-title")
            yield TextArea(self.output_text, read_only=True, id="output-body")
            yield Label(f"Saved to {self.log_path}", id="output-path")
            yield Button("Close", id="close-output")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss()

    def action_dismiss(self) -> None:
        self.app.pop_screen()


# ── Restore options screen ───────────────────────────────────────────────────

class RestoreScreen(ModalScreen):
    REMOTE_PATH = "/mnt/restic.restore"

    def __init__(self, repo_path: str, password: str, snapshot_id: str, item_path: str | None, machine: restic.Machine | None, all_machines: list[restic.Machine] | None = None) -> None:
        super().__init__()
        self.repo_path = repo_path
        self.password = password
        self.snapshot_id = snapshot_id
        self.item_path = item_path
        self.machine = machine
        self.all_machines = all_machines or ([machine] if machine else [])

    def compose(self) -> ComposeResult:
        what = self.item_path or "Full snapshot"
        with Vertical(id="re-dialog"):
            yield Label(f"Restore: {what}", id="re-title")
            yield Label("Target directory:")
            yield Input(value="/mnt/restic_tui/restores", id="target")
            yield Label("Overwrite policy:")
            yield Select(
                [("always (default)", "always"), ("if-changed", "if-changed"), ("if-newer", "if-newer"), ("never", "never")],
                value="always", id="overwrite",
            )
            yield Label("Options:")
            yield Select(
                [("none", "none"), ("dry-run (preview only)", "dry-run")],
                value="none", id="extra-opts",
            )
            if self.machine:
                yield Label("Push target client:")
                yield Select(
                    [(m.name, m.name) for m in self.all_machines],
                    value=self.machine.name, id="target-machine",
                )
            with Horizontal(id="re-buttons"):
                yield Button("Local Restore", variant="warning", id="local")
                if self.machine:
                    yield Button("Push to Client", variant="error", id="push")
                yield Button("Cancel", id="cancel")

    def _build_restore_args(self, target: str) -> tuple[list[str], str]:
        """Build restic restore args. Returns (extra_args, target)."""
        args = []
        overwrite = self.query_one("#overwrite", Select).value
        args.extend(["--overwrite", overwrite])
        extra = self.query_one("#extra-opts", Select).value
        if extra == "dry-run":
            args.append("--dry-run")
        return args, target

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss()
            return

        if event.button.id == "local":
            target = self.query_one("#target", Input).value.strip()
            if not target:
                return
            extra_args, target = self._build_restore_args(target)
            output = restic.restore(self.repo_path, self.password, self.snapshot_id, target, self.item_path, extra_args)
            self.dismiss()
            self.app.push_screen(OutputScreen("Restore Result", output))

        elif event.button.id == "push":
            # Get the selected target machine
            target_name = self.query_one("#target-machine", Select).value
            target_machine = next((m for m in self.all_machines if m.name == target_name), self.machine)
            self.dismiss()
            self.app.push_screen(PushRestoreScreen(
                self.repo_path, self.password, self.snapshot_id,
                self.item_path, target_machine,
                self.query_one("#overwrite", Select).value,
                self.query_one("#extra-opts", Select).value,
            ))


# ── Push restore screen ──────────────────────────────────────────────────────

class PushRestoreScreen(ModalScreen):
    BINDINGS = [Binding("escape", "dismiss", "Close")]
    REMOTE_PATH = "/mnt/restic.restore"

    def __init__(self, repo_path, password, snapshot_id, item_path, machine, overwrite, extra_opt) -> None:
        super().__init__()
        self.repo_path = repo_path
        self.password = password
        self.snapshot_id = snapshot_id
        self.item_path = item_path
        self.machine = machine
        self.overwrite = overwrite
        self.extra_opt = extra_opt

    def compose(self) -> ComposeResult:
        with Vertical(id="output-dialog"):
            yield Label(f"Push restore to {self.machine.name}", id="output-title")
            yield TextArea("", read_only=True, id="push-log")
            with Horizontal(id="re-buttons"):
                yield Button("Trust key", variant="warning", id="trust")
                yield Button("Continue", variant="primary", id="continue")
                yield Button("Proceed", variant="warning", id="proceed", disabled=True)
                yield Button("Cancel", id="cancel-push")
                yield Button("Close", id="close-push", disabled=True)

    def on_mount(self) -> None:
        self.query_one("#trust", Button).display = False
        self.query_one("#continue", Button).display = False
        self.host = restic._push_target(self.machine)[1] or self.machine.name
        self.key = self.app.cfg.get("push_restore_key", "")
        self.host_status: dict = {}
        self.run_worker(self._check_host())

    def _show(self, button_id: str, on: bool) -> None:
        self.query_one(f"#{button_id}", Button).display = on

    def _fail(self, msg: str) -> None:
        self._log(f"ERROR: {msg}")
        self.query_one("#close-push", Button).disabled = False

    # Step 1: the target's host key must match the saved one, or be trusted now
    async def _check_host(self) -> None:
        if not self.key:
            return self._fail("push_restore_key is not set in config.yaml")
        if not (os.path.exists(self.key) and os.path.exists(self.key + ".pub")):
            return self._fail(f"restore key not found: {self.key} (and {self.key}.pub)")
        if not restic.check_sshfs_installed():
            return self._fail("sshfs is not installed in the container")
        self._log(f"⏳ Checking the host key of {self.host}...")
        st = await asyncio.to_thread(restic.host_key_status, self.machine)
        self.host_status = st
        if st["state"] == "error":
            return self._fail(st["error"])
        if st["state"] == "known":
            self._log("✓ Host key matches the saved one.")
            return await self._check_key()
        if st["state"] == "new":
            self._log(f"New host: no saved host key for {self.host}. It presents:")
        else:
            self._log(f"⚠ HOST KEY CHANGED for {self.host}. Expected if the machine was rebuilt; otherwise stop.")
            self._log("  Saved:")
            for f in st["saved_fingerprints"]:
                self._log(f"    {f}")
            self._log("  Now presents:")
        for f in st["fingerprints"]:
            self._log(f"    {f}")
        self._log(f"  Compare on {self.host}'s console: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub")
        self._log("  Tap [Trust key] to save it and continue, or [Cancel].")
        self._show("trust", True)

    # Step 2: the restore key must be installed on the target
    async def _check_key(self) -> None:
        self._show("continue", False)
        self._log(f"⏳ Testing the restore key on {self.host}...")
        ok, err = await asyncio.to_thread(restic.push_key_works, self.machine, self.key)
        if ok:
            self._log("✓ Restore key accepted.")
            return await self._mount_and_check()
        self._log(f"Missing key at {self.host}: install the key at {self.key}.pub into "
                  f"{self.host}:/root/.ssh/authorized_keys, then tap [Continue], or [Cancel].")
        self._show("continue", True)

    def _remind(self) -> None:
        self._log(f"Reminder: remove the restore key from {self.host}:/root/.ssh/authorized_keys "
                  f"(the line ending in the key's comment, e.g. restic-tui-push-restore).")

    def _log(self, msg: str) -> None:
        ta = self.query_one("#push-log", TextArea)
        ta.insert(msg + "\n")

    # Step 3: mount and look at the target folder
    async def _mount_and_check(self) -> None:
        self._log(f"⏳ Mounting {self.machine.name}:{self.REMOTE_PATH}...")
        ok, msg = await asyncio.to_thread(restic.sshfs_mount, self.machine, self.REMOTE_PATH, self.key)
        if not ok:
            self._log(f"ERROR: {msg}")
            self.query_one("#close-push", Button).disabled = False
            return
        self._log(f"✓ Mounted at {msg}")

        local_mount = f"{restic.REMOTE_MOUNT_BASE}/{self.machine.name}"
        has_files = await asyncio.to_thread(restic.check_remote_contents, local_mount)
        if has_files:
            self._log(f"⚠ Target {self.REMOTE_PATH} on {self.machine.name} has existing files.")
            self._log(f"  Overwrite policy: {self.overwrite}")
            self._log("  Press [Proceed] to restore or [Cancel] to abort (unmounts).")
        else:
            self._log("✓ Target is empty.")
            self._log("  Press [Proceed] to restore or [Cancel] to abort (unmounts).")

        self.query_one("#proceed", Button).disabled = False

    async def _do_restore(self) -> None:
        local_mount = f"{restic.REMOTE_MOUNT_BASE}/{self.machine.name}"

        # Verify mount is still up
        r = subprocess.run(["mountpoint", "-q", local_mount])
        if r.returncode != 0:
            self._log("ERROR: Mount is no longer active. Aborting.")
            self.query_one("#close-push", Button).disabled = False
            return

        extra_args = []
        extra_args.extend(["--overwrite", self.overwrite])
        if self.extra_opt == "dry-run":
            extra_args.append("--dry-run")

        self._log(f"⏳ Restoring to {local_mount}...")
        output = await asyncio.to_thread(
            restic.restore, self.repo_path, self.password,
            self.snapshot_id, local_mount, self.item_path, extra_args,
        )
        self._log(output)

        self._log(f"⏳ Unmounting {self.machine.name}...")
        umsg = await asyncio.to_thread(restic.sshfs_unmount, self.machine.name)
        self._log(f"✓ {umsg}")
        self._remind()
        self._log("\nDone.")
        # Write full log to file
        ta = self.query_one("#push-log", TextArea)
        Path("/mnt/restic_tui/last_output.log").write_text(ta.text)
        self.query_one("#proceed", Button).disabled = True
        self.query_one("#cancel-push", Button).disabled = True
        self.query_one("#close-push", Button).disabled = False

    async def _do_cancel(self) -> None:
        self._log(f"⏳ Unmounting {self.machine.name}...")
        umsg = await asyncio.to_thread(restic.sshfs_unmount, self.machine.name)
        self._log(f"✓ {umsg}")
        self._remind()
        self._log("Cancelled.")
        ta = self.query_one("#push-log", TextArea)
        Path("/mnt/restic_tui/last_output.log").write_text(ta.text)
        self.query_one("#proceed", Button).disabled = True
        self.query_one("#cancel-push", Button).disabled = True
        self.query_one("#close-push", Button).disabled = False

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "trust":
            self._show("trust", False)
            restic.trust_host(self.host_status)
            self._log(f"✓ Host key for {self.host} saved.")
            self.run_worker(self._check_key())
        elif event.button.id == "continue":
            self.run_worker(self._check_key())
        elif event.button.id == "proceed":
            self.query_one("#proceed", Button).disabled = True
            self.query_one("#cancel-push", Button).disabled = True
            self.run_worker(self._do_restore())
        elif event.button.id == "cancel-push":
            self._show("trust", False)
            self._show("continue", False)
            self.query_one("#proceed", Button).disabled = True
            self.query_one("#cancel-push", Button).disabled = True
            self.run_worker(self._do_cancel())
        elif event.button.id == "close-push":
            self.dismiss()

    def action_dismiss(self) -> None:
        self.app.pop_screen()


# ── Detail browser screen ────────────────────────────────────────────────────

class DetailScreen(ModalScreen):
    BINDINGS = [
        Binding("escape", "go_back", "Back"),
        Binding("r", "restore_item", "Restore"),
        Binding("1", "sort_by_1", "Sort:Name"),
        Binding("2", "sort_by_2", "Sort:Size"),
        Binding("3", "sort_by_3", "Sort:Modified"),
    ]

    def __init__(self, repo_path: str, password: str, snapshot_id: str, machine: restic.Machine | None = None, all_machines: list[restic.Machine] | None = None) -> None:
        super().__init__()
        self.repo_path = repo_path
        self.password = password
        self.snapshot_id = snapshot_id
        self.machine = machine
        self.all_machines = all_machines or []
        self.nodes: list[restic.Node] = []
        self.sort_key = "default"

    def compose(self) -> ComposeResult:
        with Vertical(id="detail-screen"):
            yield Label(f"Snapshot: {self.snapshot_id} | \\[r]estore  \\[1]name \\[2]size \\[3]modified  \\[esc]back", id="detail-header")
            yield Label("⏳ Loading snapshot contents...", id="detail-status")
            yield Tree("Contents", id="detail-tree")

    def on_mount(self) -> None:
        self.run_worker(self._load())

    async def _load(self) -> None:
        self.nodes = await asyncio.to_thread(restic.ls_snapshot, self.repo_path, self.password, self.snapshot_id)
        tree = self.query_one("#detail-tree", Tree)
        tree.clear()
        tree.root.expand()
        self._build_tree(tree)
        self.query_one("#detail-status", Label).update(f"✓ {len(self.nodes)} items loaded")

    def _build_tree(self, tree: Tree) -> None:
        dir_nodes: dict[str, any] = {}

        for node in self.nodes:
            # Find or create parent
            parts = [p for p in node.path.split("/") if p]
            if node.type == "dir":
                current = tree.root
                built = ""
                for part in parts:
                    built = f"/{part}" if not built else f"{built}/{part}"
                    if built not in dir_nodes:
                        tn = current.add(f"📁 {part}")
                        tn.data = built
                        dir_nodes[built] = tn
                    current = dir_nodes[built]
            else:
                # File — attach to parent dir
                parent_path = "/".join(parts[:-1])
                parent_path = f"/{parent_path}" if parent_path else "/"
                parent = dir_nodes.get(parent_path, tree.root)
                size = restic.format_size(node.size)
                mtime = node.mtime[:10] if node.mtime else ""
                label = f"📄 {node.name:<50s}  {size:>8s}  {mtime}"
                leaf = parent.add_leaf(label)
                leaf.data = node

        self._sort_tree(tree.root)

    def _sort_tree(self, node) -> None:
        if not node.children:
            return
        folders = [c for c in node.children if c.allow_expand]
        leaves = [c for c in node.children if not c.allow_expand]
        folders.sort(key=lambda n: n.label.plain.lower())

        if self.sort_key == "2":  # Size
            leaves.sort(key=lambda n: n.data.size if isinstance(n.data, restic.Node) else 0, reverse=True)
        elif self.sort_key == "3":  # Modified
            leaves.sort(key=lambda n: n.data.mtime if isinstance(n.data, restic.Node) else "", reverse=True)
        else:  # default / "1" = name
            leaves.sort(key=lambda n: n.label.plain.lower())

        node._children.clear()
        for child in folders + leaves:
            child._parent = node
            node._children.append(child)
        for child in folders:
            self._sort_tree(child)

    def _rebuild_sorted(self) -> None:
        tree = self.query_one("#detail-tree", Tree)
        tree.clear()
        tree.root.expand()
        self._build_tree(tree)
        labels = {"1": "Name", "2": "Size", "3": "Modified", "default": "Name"}
        self.query_one("#detail-status", Label).update(f"✓ {len(self.nodes)} items | sorted by {labels.get(self.sort_key, 'Name')}")

    def action_sort_by_1(self) -> None:
        self.sort_key = "1"
        self._rebuild_sorted()

    def action_sort_by_2(self) -> None:
        self.sort_key = "2"
        self._rebuild_sorted()

    def action_sort_by_3(self) -> None:
        self.sort_key = "3"
        self._rebuild_sorted()

    def _get_selected_path(self) -> str | None:
        tree = self.query_one("#detail-tree", Tree)
        node = tree.cursor_node
        if node is None or node.data is None:
            return None
        if isinstance(node.data, restic.Node):
            return node.data.path
        elif isinstance(node.data, str):
            return node.data
        return None

    def action_restore_item(self) -> None:
        path = self._get_selected_path()
        if path:
            self.app.push_screen(RestoreScreen(self.repo_path, self.password, self.snapshot_id, path, self.machine, self.all_machines))

    def action_go_back(self) -> None:
        self.app.pop_screen()


# ── Main app ──────────────────────────────────────────────────────────────────

class ResticApp(App):
    CSS = """
    #top-bar { height: 3; padding: 0 1; }
    #top-bar Select { width: 24; }
    #top-bar Input { width: 16; }
    #top-bar Button { margin-left: 1; }
    #snapshot-table { height: 1fr; }
    #status-bar { height: 1; padding: 0 1; }
    #confirm-dialog { width: 60; max-width: 100%; height: 12; max-height: 100%; overflow-y: auto; border: thick $accent; padding: 1 2; align: center middle; }
    #confirm-buttons { height: 3; align: center middle; }
    #confirm-buttons Button { min-width: 8; margin: 0 1; }
    #output-dialog { width: 80%; min-width: 46; max-width: 100%; height: 80%; border: thick $accent; padding: 1 2; }
    #output-body { height: 1fr; }
    #re-dialog { width: 70; max-width: 100%; height: 26; max-height: 100%; overflow-y: auto; border: thick $accent; padding: 1 2; align: center middle; }
    #re-buttons { height: 3; align: center middle; }
    #re-title { width: 100%; height: auto; }
    #re-buttons Button { min-width: 8; margin: 0 1 0 0; }
    #detail-screen { width: 100%; height: 100%; }
    #detail-tree { height: 1fr; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("l", "load_snapshots", "Load"),
        Binding("m", "toggle_mark", "Mark/Unmark"),
        Binding("d", "delete_marked", "Delete Marked"),
        Binding("p", "prune_repo", "Prune"),
        Binding("b", "browse_snapshot", "Browse"),
        Binding("a", "mark_all_visible", "Mark All"),
        Binding("u", "unmark_all", "Unmark All"),
        Binding("s", "toggle_sort", "Sort ↑↓"),
        Binding("i", "show_stats", "Stats"),
        Binding("ctrl+left", "pan_left", "Pan left", show=False),
        Binding("ctrl+right", "pan_right", "Pan right", show=False),
        # Plain Left/Right pan too, unless the focused control uses them (the date fields do)
        Binding("left", "pan_left", "Pan left", show=False),
        Binding("right", "pan_right", "Pan right", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.cfg = load_config()
        self.machines = restic.load_machines(self.cfg.get("clients_file", ""))
        self.snapshots: list[restic.Snapshot] = []
        self.marked: set[str] = set()
        self.sort_newest_first = True
        self.current_machine: restic.Machine | None = None
        self.current_repo_path: str = ""
        self.current_repo_label: str = ""
        # Canary lookup on row highlight: results cached per (repo, snapshot id); while a lookup
        # runs, row changes are undone; a move caused by marking skips the lookup.
        self.prune_cfg = prune_job.load_prune_config(self.cfg)
        self._canary_cache: dict[tuple[str, str], tuple[str, str]] = {}
        self._canary_busy_row: int | None = None
        self._skip_canary_once = False

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="top-bar"):
            yield Select(
                [(m.name, m.name) for m in self.machines],
                prompt="Machine", id="machine-select",
            )
            yield Select([], prompt="Repo", id="repo-select")
            yield Input(placeholder="From YYYY-MM-DD", id="date-from")
            yield Input(placeholder="To YYYY-MM-DD", id="date-to")
            yield Button("Load", id="load-btn")
        yield SnapshotTable(id="snapshot-table")
        yield Label("Ready. Select a machine and press Load.", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        self.main_screen = self.screen  # sizing and panning always act on this screen, not on dialogs
        setting = min_width_setting()
        self.min_width_auto = setting is None
        self.min_width = 1 if setting is None else setting  # auto: real value set by _fit_width()
        if self.min_width:
            self.screen.styles.overflow_x = "auto"
            # The status line follows the screen width (long text is cut off rather than widening the screen)
            self.query_one("#status-bar").styles.width = "100%"
            # Unpin the key help line so it pans with the rest of the screen
            self.query_one(Footer).styles.dock = "none"
            self._apply_min_width(self.min_width)
            if self.min_width_auto:
                self.call_after_refresh(self._fit_width)
                # The key help line lays out its keys a moment after mount (longer on a slow machine)
                for delay in (0.3, 1.0, 2.5):
                    self.set_timer(delay, self._fit_width)
        table = self.query_one("#snapshot-table", DataTable)
        table.cursor_type = "row"
        table.add_column("✓", key="mark", width=3)
        table.add_column("ID", key="id")
        table.add_column("Time", key="time")
        table.add_column("Canary", key="canary", width=11)  # fits "Stale 24.0h"
        table.add_column("Hostname", key="hostname")
        table.add_column("Paths", key="paths")
        self.query_one("#repo-select", Select).display = False
        now = datetime.now(timezone.utc)
        self.query_one("#date-from", Input).value = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        self.query_one("#date-to", Input).value = now.strftime("%Y-%m-%d")
        # Cleanup stale SSHFS mounts from previous runs
        stale = restic.cleanup_stale_mounts()
        if stale:
            self._status(f"Cleaned up {len(stale)} stale mount(s).")

    def _apply_min_width(self, width: int) -> None:
        main = self.main_screen
        for w in (main.query_one("#top-bar"), main.query_one("#snapshot-table"),
                  main.query_one("#status-bar"), main.query_one(Footer)):
            w.styles.min_width = width

    def _fit_width(self) -> None:
        """Auto width: the widest of the top bar's controls, the snapshot list and the key help line."""
        if not getattr(self, "min_width_auto", False) or self.screen is not self.main_screen:
            return  # only measure while the main screen is showing (a dialog or Browse may be open)
        main = self.main_screen
        top = main.query_one("#top-bar")
        top_w = sum(c.outer_size.width for c in top.children if c.display) + top.styles.padding.left + top.styles.padding.right
        foot_w = sum(c.outer_size.width for c in main.query_one(Footer).children)
        table = main.query_one("#snapshot-table")
        # + room for the list's own vertical scrollbar, so a long list doesn't add a horizontal one
        table_w = table.virtual_size.width + table.styles.scrollbar_size_vertical
        # Grow only: the key help line changes with focus and is rebuilt while focus moves, so a
        # measurement taken mid-redraw can be too small. Never shrink below what was needed before.
        new = max(self.min_width, top_w, foot_w, table_w, 40)
        if new != self.min_width:
            self.min_width = new
            self._apply_min_width(new)

    def pan(self, direction: int) -> bool:
        """Scroll the main screen sideways by PAN_STEP columns. False if there is nothing to pan."""
        scr = self.screen
        if scr is not getattr(self, "main_screen", None) or not getattr(self, "min_width", 0) or scr.max_scroll_x <= 0:
            return False
        scr.scroll_to(x=max(0, min(scr.max_scroll_x, scr.scroll_x + direction * PAN_STEP)), animate=False)
        return True

    def on_descendant_focus(self, event) -> None:
        # The key help line is rebuilt for the newly focused control; measure again once it has been
        self.call_after_refresh(self._fit_width)

    def action_pan_left(self) -> None:
        self.pan(-1)

    def action_pan_right(self) -> None:
        self.pan(1)

    def _status(self, msg: str) -> None:
        try:
            self.query_one("#status-bar", Label).update(msg)
        except Exception:
            pass

    def _repo_name(self) -> str:
        """Display name like 'WEB3 / pg-app' for the loaded machine and repo."""
        name = self.current_machine.name if self.current_machine else ""
        return f"{name} / {self.current_repo_label}" if self.current_repo_label else name

    def _get_machine(self) -> restic.Machine | None:
        sel = self.query_one("#machine-select", Select).value
        if sel is Select.BLANK:
            return None
        return next((m for m in self.machines if m.name == sel), None)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "machine-select":
            return
        machine = self._get_machine()
        repo_select = self.query_one("#repo-select", Select)
        if not machine:
            repo_select.display = False
            return
        repos = restic.discover_repos(machine.repo_path)
        repo_select.set_options([(label, path) for label, path in repos])
        if repos:
            repo_select.value = repos[0][1]
            self._status(f"{machine.name}: {len(repos)} repo(s) found.")
        else:
            self._status(f"No repos found under {machine.repo_path}: {restic.explain_no_repos(machine.repo_path)}")
        repo_select.display = len(repos) > 1
        self.call_after_refresh(self._fit_width)

    def action_load_snapshots(self) -> None:
        self._do_load()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "load-btn":
            self._do_load()

    def _do_load(self) -> None:
        machine = self._get_machine()
        if not machine:
            self._status("Select a machine first.")
            return

        date_from = self.query_one("#date-from", Input).value.strip()
        date_to = self.query_one("#date-to", Input).value.strip()
        for label, val in [("From", date_from), ("To", date_to)]:
            if val:
                try:
                    datetime.strptime(val, "%Y-%m-%d")
                except ValueError:
                    self._status(f"Invalid {label} date: {val} (use YYYY-MM-DD)")
                    return

        repo_path = self.query_one("#repo-select", Select).value
        if repo_path is Select.BLANK:
            self._status(f"No repos found under {machine.repo_path}: {restic.explain_no_repos(machine.repo_path)}")
            return
        label = next((l for l, p in restic.discover_repos(machine.repo_path) if p == repo_path), "")
        self.current_machine = machine
        self.current_repo_path = repo_path
        self.current_repo_label = label
        self._status(f"⏳ Loading snapshots for {self._repo_name()}...")
        self.marked.clear()
        table = self.query_one("#snapshot-table", DataTable)
        table.clear()
        self.run_worker(self._load(machine, date_from, date_to))

    async def _load(self, machine: restic.Machine, date_from: str, date_to: str) -> None:
        password = self.cfg.get("restic_password", "")
        try:
            all_snaps = await asyncio.to_thread(restic.list_snapshots, self.current_repo_path, password)
        except Exception as e:
            self._status(f"Error: {e}")
            return

        self._status(f"⏳ Filtering {len(all_snaps)} snapshots...")

        try:
            d_from = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=timezone.utc) if date_from else None
        except ValueError:
            d_from = None
        try:
            d_to = datetime.strptime(date_to, "%Y-%m-%d").replace(tzinfo=timezone.utc, hour=23, minute=59, second=59) if date_to else None
        except ValueError:
            d_to = None

        filtered = []
        for s in all_snaps:
            if d_from and s.time < d_from:
                continue
            if d_to and s.time > d_to:
                continue
            filtered.append(s)

        self.snapshots = sorted(filtered, key=lambda s: s.time, reverse=self.sort_newest_first)
        self._populate_table()
        self._status(f"Loaded {len(self.snapshots)} snapshots (filtered from {len(all_snaps)} total).")

    def _populate_table(self) -> None:
        table = self.query_one("#snapshot-table", DataTable)
        table.clear(columns=True)
        table.add_column("✓", key="mark", width=3)
        table.add_column("ID", key="id")
        table.add_column("Time", key="time")
        table.add_column("Canary", key="canary", width=11)  # fits "Stale 24.0h"
        table.add_column("Hostname", key="hostname")
        table.add_column("Paths", key="paths")
        for s in self.snapshots:
            mark = "✓" if s.short_id in self.marked else ""
            cached = self._canary_cache.get((self.current_repo_path, s.id))
            table.add_row(
                mark, s.short_id,
                s.time.strftime("%Y-%m-%d %H:%M"),
                cached[0] if cached else "",
                s.hostname,
                ", ".join(s.paths),
                key=s.short_id,
            )
        if self.snapshots:
            self._start_canary(0)
        self.call_after_refresh(self._fit_width)

    def action_toggle_mark(self) -> None:
        table = self.query_one("#snapshot-table", DataTable)
        if table.row_count == 0:
            return
        row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
        sid = row_key.value
        if sid in self.marked:
            self.marked.discard(sid)
            table.update_cell(row_key, "mark", "")
        else:
            self.marked.add(sid)
            table.update_cell(row_key, "mark", "✓")
        if self._canary_busy_row is None and table.cursor_coordinate.row < table.row_count - 1:
            self._skip_canary_once = True
            table.move_cursor(row=table.cursor_coordinate.row + 1)
        self._status(f"{len(self.marked)} snapshots marked.")

    # ── Canary lookup on the highlighted row ─────────────────────────────────

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id != "snapshot-table":
            return
        if self._canary_busy_row is not None:
            if event.cursor_row != self._canary_busy_row:
                event.data_table.move_cursor(row=self._canary_busy_row)  # navigation frozen: undo the move
            return
        if self._skip_canary_once:
            self._skip_canary_once = False
            return
        self._start_canary(event.cursor_row)

    def _start_canary(self, row: int) -> None:
        if self._canary_busy_row is not None or not (0 <= row < len(self.snapshots)):
            return
        table = self.main_screen.query_one("#snapshot-table", DataTable)
        try:
            sid = table.coordinate_to_cell_key((row, 0))[0].value
        except Exception:
            return
        snap = next((s for s in self.snapshots if s.short_id == sid), None)
        if snap is None:
            return
        key = (self.current_repo_path, snap.id)
        if key in self._canary_cache:
            self._show_canary(snap, *self._canary_cache[key])
            return
        can = prune_job.canary_for_path(snap.paths[0], self.prune_cfg) if len(snap.paths) == 1 else None
        if not can:
            self._canary_cache[key] = ("–", "no canary configured for this path")
            self._show_canary(snap, *self._canary_cache[key])
            return
        self._canary_busy_row = row
        self._status(f"⏳ reading canary for {snap.short_id}…")
        self.run_worker(self._lookup_canary(snap, can, key))

    async def _lookup_canary(self, snap, can: dict, key: tuple[str, str]) -> None:
        try:
            path = snap.paths[0]
            fpath = path.rstrip("/") + "/" + can.get("file", ".backup_canary")
            ok, out = await asyncio.to_thread(
                restic.dump_file, key[0], self.cfg.get("restic_password", ""), snap.id, fpath, True)
            result = prune_job.canary_display(ok, out, snap, path, can)
            self._canary_cache[key] = result
            if key[0] == self.current_repo_path:
                self._show_canary(snap, *result)
        except Exception as e:
            self._status(f"canary lookup failed: {e}")
        finally:
            self._canary_busy_row = None
            if key[0] != self.current_repo_path:  # repo changed mid-lookup: check the new list's highlighted row
                self._start_canary(self.main_screen.query_one("#snapshot-table", DataTable).cursor_coordinate.row)

    def _show_canary(self, snap, cell: str, line: str) -> None:
        try:
            self.main_screen.query_one("#snapshot-table", DataTable).update_cell(snap.short_id, "canary", cell)
        except Exception:
            pass  # row no longer in the table (reloaded or filtered)
        self._status(f"{snap.short_id} {snap.paths[0] if snap.paths else ''}: {line}")

    def action_mark_all_visible(self) -> None:
        table = self.query_one("#snapshot-table", DataTable)
        for s in self.snapshots:
            self.marked.add(s.short_id)
        for row_key in table.rows:
            table.update_cell(row_key, "mark", "✓")
        self._status(f"{len(self.marked)} snapshots marked.")

    def action_unmark_all(self) -> None:
        table = self.query_one("#snapshot-table", DataTable)
        self.marked.clear()
        for row_key in table.rows:
            table.update_cell(row_key, "mark", "")
        self._status("All marks cleared.")

    def action_toggle_sort(self) -> None:
        self.sort_newest_first = not self.sort_newest_first
        if self.snapshots:
            self.snapshots.reverse()
            self._populate_table()
        self._status(f"Sort: {'newest first' if self.sort_newest_first else 'oldest first'}")

    def action_delete_marked(self) -> None:
        if not self.marked:
            self._status("No snapshots marked.")
            return
        if not self.current_machine:
            return
        count = len(self.marked)
        self.push_screen(
            ConfirmScreen(f"Forget {count} snapshot(s)?\n\nThis removes the snapshot metadata.\nRun Prune after to reclaim space."),
            callback=self._on_delete_confirm,
        )

    def _on_delete_confirm(self, confirmed: bool) -> None:
        if not confirmed:
            self._status("Cancelled.")
            return
        self.run_worker(self._do_delete())

    async def _do_delete(self) -> None:
        password = self.cfg.get("restic_password", "")
        ids = list(self.marked)
        self._status(f"⏳ Forgetting {len(ids)} snapshots...")
        output = await asyncio.to_thread(restic.forget_snapshots, self.current_repo_path, password, ids)
        self.marked.clear()
        self._status(f"Forgot {len(ids)} snapshots. Reload to refresh. Run Prune to reclaim space.")
        self.push_screen(OutputScreen("Forget Results", output))

    def action_prune_repo(self) -> None:
        if not self.current_machine:
            self._status("Select a machine first.")
            return
        self.push_screen(
            ConfirmScreen(f"Prune {self._repo_name()}?\n\nThis removes unreferenced data and may take a while."),
            callback=self._on_prune_confirm,
        )

    def _on_prune_confirm(self, confirmed: bool) -> None:
        if not confirmed:
            return
        self.run_worker(self._do_prune())

    async def _do_prune(self) -> None:
        password = self.cfg.get("restic_password", "")
        self._status(f"⏳ Pruning {self._repo_name()}... this may take a while")
        output = await asyncio.to_thread(restic.prune, self.current_repo_path, password)
        self._status("Prune completed.")
        self.push_screen(OutputScreen("Prune Results", output))

    def action_show_stats(self) -> None:
        if not self.current_machine:
            self._status("Select a machine first.")
            return
        self.run_worker(self._do_stats())

    async def _do_stats(self) -> None:
        password = self.cfg.get("restic_password", "")
        self._status(f"⏳ Getting stats for {self._repo_name()}...")
        raw = await asyncio.to_thread(restic.stats, self.current_repo_path, password, "raw-data")
        st = await asyncio.to_thread(restic.stats, self.current_repo_path, password, "restore-size")
        if raw or st:
            lines = [f"Repository: {self._repo_name()}", f"Path: {self.current_repo_path}", "",
                     f"Snapshots: {(raw or st).get('snapshots_count', 0)}"]
            if raw:
                stored = restic.format_size(raw.get("total_size", 0))
                before = raw.get("total_uncompressed_size")
                extra = f" ({restic.format_size(before)} before compression)" if before and restic.format_size(before) != stored else ""
                lines.append(f"Stored on disk: {stored}{extra}")
            if st:
                lines.append(f"All snapshots restored: {restic.format_size(st.get('total_size', 0))} "
                             f"in {st.get('total_file_count', 0):,} files")
                lines.append("  (every snapshot counted in full; shared data is stored only once)")
            text = "\n".join(lines)
        else:
            text = "Failed to get stats."
        self._status("Stats loaded.")
        self.push_screen(OutputScreen("Repository Stats", text))

    def action_browse_snapshot(self) -> None:
        table = self.query_one("#snapshot-table", DataTable)
        if table.row_count == 0:
            return
        row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
        sid = row_key.value
        if not self.current_machine:
            return
        password = self.cfg.get("restic_password", "")
        self.push_screen(DetailScreen(self.current_repo_path, password, sid, self.current_machine, self.machines))


def main():
    app = ResticApp()
    app.run()


if __name__ == "__main__":
    main()
