#!/usr/bin/env python3
"""
Par2Guard - GTK3 (PyGObject) GUI wrapper around par2cmdline.

Provides a user-friendly interface for:
- Creating PAR2 parity sets
- Verifying existing sets
- Repairing damaged files

Design goals:
- Clean output by default (optional verbose mode)
- Safe, sequential execution of PAR2 jobs
- Clear user feedback and summaries

Inspired by the original PyPAR2 project: https://pypar2.fingelrest.net/

"""

# -----------------------------------------------------------------------------
# Imports and GTK (PyGObject) setup
# -----------------------------------------------------------------------------

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import configparser
import re
import shlex
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, List, NamedTuple, Tuple, Dict, Any

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gio", "2.0")

from gi.repository import Gtk, Gdk, GLib, Gio


# -----------------------------------------------------------------------------
# Application constants and defaults
# -----------------------------------------------------------------------------

APP_TITLE = "Par2Guard"
APP_ID = "io.github.infidelus.Par2Guard"
APP_VERSION = "1.4.0"
PAR2_BIN = "par2"

APP_DIR = Path(__file__).resolve().parent

# Configuration now lives under the XDG config directory so that the
# application folder can be read-only (packaged, installed to /opt, etc).
# The old application-folder config is migrated once on first run.
CONFIG_DIR = Path(GLib.get_user_config_dir()) / "par2guard"
CONFIG_FILE = CONFIG_DIR / "config.ini"
LEGACY_CONFIG_FILE = APP_DIR / "config.ini"

ICON_FILE = APP_DIR / "par2guard.svg"

DEFAULTS = {
    "default_path": str(Path.home()),
    "redundancy_percent": "10",
    "verbose_logging": "0",
    # Workflow
    "auto_repair_after_send": "0",
    "remove_backups_after_repair": "0",
    "backup_disposal": "trash",  # trash | delete
    "recursive_add": "1",
    "verify_after_create": "0",
    # Advanced create defaults
    "create_mode": "redundancy",  # redundancy | recovery_blocks
    "block_size_bytes": "0",  # 0 means "Auto"
    "recovery_blocks": "100",
}

DISC_RE = re.compile(
    r"^(disc|disk|cd)\s*\d+$",
    re.IGNORECASE,
)

# par2cmdline exit codes we care about.
PAR2_SUCCESS = 0
PAR2_REPAIR_POSSIBLE = 1
PAR2_REPAIR_NOT_POSSIBLE = 2
PAR2_REPAIR_FAILED = 5


# -----------------------------------------------------------------------------
# Utility helper functions
# -----------------------------------------------------------------------------

def which(cmd: str) -> Optional[str]:
    return shutil.which(cmd)


def _coerce_int(s: str, default: int) -> int:
    try:
        return int(str(s).strip())
    except Exception:
        return default


def _plural(count: int, word: str) -> str:
    """Return e.g. '1 item' or '3 items'."""
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def derive_archive_base(folder: Path, user_base: str, multi: bool) -> str:
    """
    Determine archive base name.

    - If user_base is set and we're not multi-folder: use it.
    - If folder is a disc subfolder, prefix with parent folder name.
    - Otherwise, default to folder name.
    """
    if user_base and not multi:
        return user_base

    name = folder.name
    parent = folder.parent.name if folder.parent else ""

    if DISC_RE.match(name) and parent:
        return f"{parent} - {name}"

    return name


def par2_files_for_base(folder: str, base: str) -> List[str]:
    """
    Return the .par2 files in `folder` that belong to the PAR2 set `base`.

    A set consists of exactly:
        <base>.par2
        <base>.volNNN+NN.par2

    Matching is deliberately exact rather than a prefix test, so that a set
    called "Abbey Road" never sweeps up files belonging to "Abbey Road
    Sessions".
    """
    if not base or not os.path.isdir(folder):
        return []

    main = f"{base}.par2"
    vol_prefix = f"{base}.vol"

    matches: List[str] = []
    try:
        names = os.listdir(folder)
    except OSError:
        return []

    for name in names:
        if not name.lower().endswith(".par2"):
            continue
        if name == main or name.startswith(vol_prefix):
            matches.append(name)

    return sorted(matches)


# -----------------------------------------------------------------------------
# Parsing par2's per-file status output
# -----------------------------------------------------------------------------

# par2cmdline reports the state of each protected file on lines such as:
#   Target: "track2.flac" - missing.
#   Target: "track1.flac" - damaged. Found 659 of 666 data blocks.
#   Target: "track3.flac" - found.
#
# These are emitted in the middle of the "Scanning: nn.n%" progress spam,
# separated by carriage returns. Python's universal-newline handling turns
# those carriage returns into line breaks, so each Target line reaches us
# intact.
TARGET_RE = re.compile(
    r'^Target:\s+"(?P<name>.+)"\s+-\s+(?P<state>missing|damaged|found|empty|misnamed)\b'
    r'\.?\s*(?P<rest>.*)$'
)

BLOCKS_RE = re.compile(r"Found\s+(\d+)\s+of\s+(\d+)\s+data blocks")

# par2 reports progress as e.g. "Scanning: 22.3%" or "Repairing: 45.6%",
# separated by carriage returns. Parsing these lets us show a real progress
# bar instead of an indeterminate spinner, so verbose mode is not the only
# way to see that something is happening.
PROGRESS_RE = re.compile(
    r"^(?P<phase>Loading|Scanning|Repairing|Constructing|Solving|Computing|Processing|Writing)"
    r":\s+(?P<pct>\d+(?:\.\d+)?)%"
)

# Human-readable names for the progress phases.
PHASE_LABELS = {
    "Loading": "Loading recovery data",
    "Scanning": "Scanning files",
    "Repairing": "Repairing",
    "Constructing": "Constructing",
    "Solving": "Solving matrix",
    "Computing": "Computing",
    "Processing": "Processing",
    "Writing": "Writing",
}


def parse_progress(line: str) -> Optional[Tuple[str, float]]:
    """Return (phase, fraction 0..1) for a par2 progress line, else None."""
    m = PROGRESS_RE.match(line.strip())
    if not m:
        return None
    try:
        pct = float(m.group("pct"))
    except ValueError:
        return None
    return m.group("phase"), max(0.0, min(1.0, pct / 100.0))

# Cap how many individual filenames we print per item, so that a badly
# damaged folder of 500 tracks does not produce an unreadable wall of text.
MAX_DETAIL_LINES = 25


class DamagedFile(NamedTuple):
    """A source file that par2 reported as damaged."""

    name: str
    found_blocks: Optional[int]
    total_blocks: Optional[int]

    def describe(self) -> str:
        if self.found_blocks is not None and self.total_blocks is not None:
            return f"{self.name} ({self.found_blocks} of {self.total_blocks} blocks intact)"
        return self.name


@dataclass
class ItemDetail:
    """Per-file findings for a single PAR2 set."""

    missing: List[str] = field(default_factory=list)
    damaged: List[DamagedFile] = field(default_factory=list)
    misnamed: List[str] = field(default_factory=list)
    empty: List[str] = field(default_factory=list)
    ok: List[str] = field(default_factory=list)
    # Files confirmed good during par2's post-repair verification pass.
    verified_after_repair: List[str] = field(default_factory=list)

    def has_problems(self) -> bool:
        return bool(self.missing or self.damaged or self.misnamed or self.empty)

    def affected_count(self) -> int:
        return len(self.missing) + len(self.damaged) + len(self.misnamed) + len(self.empty)


class Par2OutputParser:
    """
    Streams par2 output lines and records what happened to each source file.

    par2 prints Target lines twice during a repair: once while scanning the
    existing files, and once more under "Verifying repaired files:". Only the
    first pass describes the original damage, so the two phases are tracked
    separately.
    """

    def __init__(self) -> None:
        self.detail = ItemDetail()
        self._post_repair = False

    def feed(self, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return

        if stripped.startswith("Verifying repaired files:"):
            self._post_repair = True
            return

        m = TARGET_RE.match(stripped)
        if not m:
            return

        name = m.group("name")
        state = m.group("state")
        rest = m.group("rest") or ""

        if self._post_repair:
            # In this phase par2 only re-checks the files it just rewrote.
            if state == "found" and name not in self.detail.verified_after_repair:
                self.detail.verified_after_repair.append(name)
            return

        if state == "missing":
            if name not in self.detail.missing:
                self.detail.missing.append(name)
        elif state == "damaged":
            blocks = BLOCKS_RE.search(rest)
            found = int(blocks.group(1)) if blocks else None
            total = int(blocks.group(2)) if blocks else None
            if all(d.name != name for d in self.detail.damaged):
                self.detail.damaged.append(DamagedFile(name, found, total))
        elif state == "misnamed":
            if name not in self.detail.misnamed:
                self.detail.misnamed.append(name)
        elif state == "empty":
            if name not in self.detail.empty:
                self.detail.empty.append(name)
        elif state == "found":
            if name not in self.detail.ok:
                self.detail.ok.append(name)


def _cap(lines: List[str]) -> List[str]:
    """Trim an over-long detail list, noting how many entries were hidden."""
    if len(lines) <= MAX_DETAIL_LINES:
        return lines
    hidden = len(lines) - MAX_DETAIL_LINES
    return lines[:MAX_DETAIL_LINES] + [f"… and {_plural(hidden, 'more file')}"]


def describe_problems(detail: ItemDetail) -> List[str]:
    """Human-readable lines describing what is wrong with a PAR2 set."""
    lines: List[str] = []
    for name in detail.missing:
        lines.append(f"missing:  {name}")
    for d in detail.damaged:
        lines.append(f"damaged:  {d.describe()}")
    for name in detail.misnamed:
        lines.append(f"misnamed: {name}")
    for name in detail.empty:
        lines.append(f"empty:    {name}")
    return _cap(lines)


def describe_repairs(detail: ItemDetail) -> List[str]:
    """Human-readable lines describing what a repair actually restored."""
    lines: List[str] = []
    for name in detail.missing:
        lines.append(f"restored: {name} (was missing)")
    for d in detail.damaged:
        if d.found_blocks is not None and d.total_blocks is not None:
            lost = d.total_blocks - d.found_blocks
            lines.append(
                f"restored: {d.name} (was damaged, {_plural(lost, 'block')} rebuilt)"
            )
        else:
            lines.append(f"restored: {d.name} (was damaged)")
    for name in detail.misnamed:
        lines.append(f"renamed:  {name} (was misnamed)")
    for name in detail.empty:
        lines.append(f"restored: {name} (was empty)")
    return _cap(lines)


def _indent(lines: List[str], prefix: str) -> List[str]:
    return [f"{prefix}{line}" for line in lines]


def _trash_file(path: str) -> bool:
    """
    Send a single file to the desktop rubbish bin, recoverably.

    Uses `gio trash` (part of GLib, present on Mint and any GNOME-based
    desktop). gio follows the freedesktop trash specification, which means a
    file on another mounted drive goes to that drive's own trash rather than
    being silently moved across filesystems — important for a media library
    spread over several disks.

    Returns True if the file was trashed. Falls back to a spec-compliant
    manual trash in the user's home trash only if `gio` is unavailable.
    """
    gio = shutil.which("gio")
    if gio:
        try:
            result = subprocess.run(
                [gio, "trash", "--", path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            if result.returncode == 0:
                return True
            # gio failed (e.g. no trash available on that mount). Fall through
            # to the manual home-trash fallback below.
        except OSError:
            pass

    return _trash_file_fallback(path)


def _trash_file_fallback(path: str) -> bool:
    """
    Minimal freedesktop-compliant move to the *home* trash.

    This is only reached when `gio` is missing. It does not attempt per-drive
    trash directories; a file on another mount is moved into the home trash,
    which is still recoverable, just not on its original drive.
    """
    try:
        trash_root = Path(GLib.get_user_data_dir()) / "Trash"
        files_dir = trash_root / "files"
        info_dir = trash_root / "info"
        files_dir.mkdir(parents=True, exist_ok=True)
        info_dir.mkdir(parents=True, exist_ok=True)

        src = Path(path)
        base = src.name

        # Avoid clobbering an existing trashed file of the same name.
        dest_name = base
        counter = 1
        while (files_dir / dest_name).exists() or (info_dir / f"{dest_name}.trashinfo").exists():
            dest_name = f"{base}.{counter}"
            counter += 1

        deletion_date = time.strftime("%Y-%m-%dT%H:%M:%S")
        info = (
            "[Trash Info]\n"
            f"Path={src.resolve()}\n"
            f"DeletionDate={deletion_date}\n"
        )
        (info_dir / f"{dest_name}.trashinfo").write_text(info, encoding="utf-8")
        shutil.move(str(src), str(files_dir / dest_name))
        return True
    except Exception:
        return False


def remove_par2_backups(
    folder: Optional[str],
    detail: ItemDetail,
    since_ts: float,
    to_trash: bool = True,
) -> Tuple[List[str], List[str]]:
    """
    Dispose of the corrupt originals par2 leaves behind after a repair.

    When par2 repairs a damaged file it renames the original to "<name>.1"
    (or ".2" if ".1" is taken) and writes the repaired version back under the
    real name. That ".1" file is the pre-repair, corrupt copy — redundant
    once the repair has succeeded, but left sitting in the folder taking up
    space. Missing files leave no such backup.

    If `to_trash` is True the originals go to the desktop rubbish bin, so they
    can be restored. Otherwise they are permanently deleted.

    We deliberately do NOT use par2's own -p flag: it purges the entire .par2
    recovery set along with the backups, which would destroy the very parity
    data this application exists to maintain.

    Only files created during this job (mtime at or after `since_ts`) are
    touched, so a pre-existing file that happens to be called "track.flac.1"
    is left alone.

    Returns (disposed, failed): the names successfully binned/deleted, and the
    names found but not disposed of.
    """
    if not folder:
        return [], []

    disposed: List[str] = []
    failed: List[str] = []
    candidates = [d.name for d in detail.damaged] + list(detail.empty)

    for name in candidates:
        for n in range(1, 10):
            rel = f"{name}.{n}"
            path = os.path.join(folder, rel)
            if not os.path.isfile(path):
                continue
            try:
                # Allow a second of slack for coarse filesystem timestamps.
                if os.path.getmtime(path) < since_ts - 1.0:
                    continue
            except OSError:
                continue

            if to_trash:
                ok = _trash_file(path)
            else:
                try:
                    os.remove(path)
                    ok = True
                except OSError:
                    ok = False

            (disposed if ok else failed).append(rel)

    return disposed, failed


# -----------------------------------------------------------------------------
# Configuration file handling (config.ini)
# -----------------------------------------------------------------------------

def _migrate_legacy_config() -> None:
    """
    One-time migration of config.ini from the application folder to the
    XDG config directory. The original file is left in place, harmlessly.
    """
    if CONFIG_FILE.exists():
        return
    if not LEGACY_CONFIG_FILE.exists():
        return
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(LEGACY_CONFIG_FILE, CONFIG_FILE)
    except Exception as e:  # pragma: no cover - best effort only
        print(f"Par2Guard: could not migrate old config.ini: {e}", file=sys.stderr)


def _write_config(cp: configparser.ConfigParser) -> None:
    """Write the config file, tolerating a read-only or missing directory."""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with CONFIG_FILE.open("w", encoding="utf-8") as f:
            cp.write(f)
    except Exception as e:
        print(f"Par2Guard: could not save settings to {CONFIG_FILE}: {e}", file=sys.stderr)


def load_config() -> configparser.ConfigParser:
    """
    Load or initialise config.ini, migrating from the old location if needed.

    Ensures all required default keys exist.
    """
    _migrate_legacy_config()

    cp = configparser.ConfigParser()
    if CONFIG_FILE.exists():
        try:
            cp.read(CONFIG_FILE, encoding="utf-8")
        except Exception as e:
            print(f"Par2Guard: could not read {CONFIG_FILE}: {e}", file=sys.stderr)

    if "defaults" not in cp:
        cp["defaults"] = {}

    changed = False

    # Migrate the old kilobyte-based block size key to a byte-based one.
    # The old key silently rounded custom sizes to the nearest kilobyte.
    if "block_size_kb" in cp["defaults"] and "block_size_bytes" not in cp["defaults"]:
        kb = _coerce_int(cp["defaults"]["block_size_kb"], 0)
        cp["defaults"]["block_size_bytes"] = str(kb * 1024)
        changed = True
    if "block_size_kb" in cp["defaults"]:
        del cp["defaults"]["block_size_kb"]
        changed = True

    for k, v in DEFAULTS.items():
        if k not in cp["defaults"]:
            cp["defaults"][k] = v
            changed = True

    if changed or not CONFIG_FILE.exists():
        _write_config(cp)

    return cp


CONFIG = load_config()


def cfg_get(key: str, fallback: str) -> str:
    return CONFIG.get("defaults", key, fallback=fallback)


def cfg_set(key: str, value: str) -> None:
    CONFIG["defaults"][key] = value
    _write_config(CONFIG)


# -----------------------------------------------------------------------------
# File chooser and PAR2 filename helpers
# -----------------------------------------------------------------------------

def create_file_dialog(
    parent: Gtk.Window,
    title: str,
    action: Gtk.FileChooserAction,
    start_path: Optional[str],
) -> Gtk.FileChooserDialog:
    """Create a standard file/folder chooser dialog."""
    dialog = Gtk.FileChooserDialog(
        title=title,
        transient_for=parent,
        modal=True,
        action=action,
    )
    dialog.add_buttons(
        Gtk.STOCK_CANCEL,
        Gtk.ResponseType.CANCEL,
        Gtk.STOCK_OPEN,
        Gtk.ResponseType.OK,
    )

    if start_path and os.path.isdir(start_path):
        try:
            dialog.set_current_folder(start_path)
        except Exception:
            pass

    return dialog


def par2_set_key_from_filename(name: str) -> str:
    """
    Normalise PAR2 filenames to a set key.

    Groups:
      Album.par2
      Album.vol000+01.par2
    """
    stem = name[:-5] if name.lower().endswith(".par2") else name
    return stem.split(".vol", 1)[0]


def _is_hidden(path: Path, root: Path) -> bool:
    """True if any component of `path` below `root` starts with a dot."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    return any(part.startswith(".") for part in parts)


def collect_files_for_create(folder: str, recursive: bool) -> List[str]:
    """
    Return the files in `folder` that should be protected by parity.

    Existing .par2 files are skipped, as are hidden files and anything inside
    hidden folders (".thumbnails", ".AppleDouble" and the like), which would
    otherwise end up in the parity set and fail verification whenever the
    desktop regenerates them.
    """
    base = Path(folder)
    if not base.is_dir():
        return []

    candidates = base.rglob("*") if recursive else base.iterdir()
    paths: List[str] = []
    for p in sorted(candidates):
        if not p.is_file():
            continue
        if p.name.lower().endswith(".par2"):
            continue
        if _is_hidden(p, base):
            continue
        paths.append(str(p))
    return paths


def find_par2_sets(folder: str) -> List[str]:
    """
    Scan `folder` recursively and return one .par2 path per PAR2 set.

    Sets are grouped by (folder, set name) so two identically-named sets in
    different folders stay separate. The main "<name>.par2" file is preferred
    over a volume file where both exist.
    """
    groups: Dict[Tuple[str, str], List[Path]] = {}
    for p in Path(folder).rglob("*.par2"):
        if not p.is_file():
            continue
        key = par2_set_key_from_filename(p.name)
        groups.setdefault((str(p.parent), key), []).append(p)

    chosen: List[str] = []
    for (_parent, key), files in groups.items():
        main = next((f for f in files if f.name == f"{key}.par2"), None)
        chosen.append(str(main if main else sorted(files)[0]))
    return sorted(chosen)


def build_par2_jobs(par2_paths: List[str], mode: str) -> List["Job"]:
    """Build verify ("verify") or repair ("repair") jobs for .par2 files."""
    verb = "V" if mode == "verify" else "R"
    jobs: List[Job] = []
    for par2 in par2_paths:
        cwd = os.path.dirname(par2)
        fname = os.path.basename(par2)
        label = par2_set_key_from_filename(fname) or Path(cwd).name
        # "--" keeps par2 from treating a leading '-' in the filename as an option.
        jobs.append(([PAR2_BIN, verb, "--", fname], cwd, mode, label, par2))
    return jobs


# -----------------------------------------------------------------------------
# File manager right-click integration
# -----------------------------------------------------------------------------
#
# Every Linux file manager has its own way of adding right-click entries:
#
#   Nemo (Cinnamon)         ~/.local/share/nemo/actions/*.nemo_action
#   Nautilus (GNOME)        ~/.local/share/nautilus/scripts/  (a "Scripts" submenu)
#   Dolphin (KDE)           ~/.local/share/kio/servicemenus/*.desktop  (must be executable)
#   Caja (MATE), PCManFM    ~/.local/share/file-manager/actions/*.desktop  (shared format)
#   Thunar (Xfce)           ~/.config/Thunar/uca.xml  (shared with the user's own actions)
#
# All of them call this script with --create or --verify and the selected
# paths. Each points at this copy of the script, so they must be re-added if
# the application folder moves.

FM_CREATE_NAME = "Create PAR2 parity set"
FM_VERIFY_NAME = "Verify PAR2 sets"
FM_CREATE_TIP = "Protect the selected folder(s) with Par2Guard"
FM_VERIFY_TIP = "Verify the PAR2 sets in the selected folder(s) with Par2Guard"
FM_ICON = "security-high"
PAR2_MIME = "application/x-par2"
THUNAR_ID_PREFIX = "par2guard-"


def _data_dir() -> Path:
    return Path(GLib.get_user_data_dir())


def _config_dir() -> Path:
    return Path(GLib.get_user_config_dir())


def _script_path() -> str:
    return str(Path(__file__).resolve())


def _exec_quote(arg: str) -> str:
    """Quote one argument for a desktop-entry style Exec line."""
    for ch in ("\\", '"', "`", "$"):
        arg = arg.replace(ch, "\\" + ch)
    return f'"{arg}"'


def _exec_command(flag: str, files_code: str) -> str:
    """e.g. '"/usr/bin/python3" "/path/par2guard.py" --create %F'"""
    return f"{_exec_quote(sys.executable)} {_exec_quote(_script_path())} {flag} {files_code}"


def _keyfile_value(value: str) -> str:
    """Escape a value for a key file (.desktop / .nemo_action): backslashes double."""
    return value.replace("\\", "\\\\")


def _write(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if executable:
        path.chmod(0o755)


# --- Nemo ---------------------------------------------------------------------

def _nemo_files() -> Dict[str, Path]:
    d = _data_dir() / "nemo" / "actions"
    return {
        "create": d / "par2guard-create.nemo_action",
        "verify": d / "par2guard-verify.nemo_action",
    }


def _nemo_install() -> None:
    files = _nemo_files()
    for key, name, tip, flag, ext in (
        ("create", FM_CREATE_NAME, FM_CREATE_TIP, "--create", "dir;"),
        ("verify", FM_VERIFY_NAME, FM_VERIFY_TIP, "--verify", "dir;par2;"),
    ):
        _write(files[key], (
            "[Nemo Action]\n"
            f"Name={name}\n"
            f"Comment={tip}\n"
            f"Exec={_keyfile_value(_exec_command(flag, '%F'))}\n"
            f"Icon-Name={FM_ICON}\n"
            "Selection=notnone\n"
            f"Extensions={ext}\n"
            "Quote=double\n"
        ))


# --- Nautilus -----------------------------------------------------------------

def _nautilus_files() -> Dict[str, Path]:
    # Nautilus uses the script's file name as its menu label.
    d = _data_dir() / "nautilus" / "scripts"
    return {
        "create": d / "Par2Guard - Create parity set",
        "verify": d / "Par2Guard - Verify PAR2 sets",
    }


def _nautilus_script(flag: str) -> str:
    cmd = " ".join(shlex.quote(a) for a in (sys.executable, _script_path(), flag))
    # Nautilus lists the selected paths one per line in an environment
    # variable. Splitting on newlines only keeps paths with spaces intact.
    return (
        "#!/bin/sh\n"
        "# Added by Par2Guard. Remove it from Par2Guard's Preferences.\n"
        "IFS='\n'\n"
        "set -f\n"
        'if [ -n "$NAUTILUS_SCRIPT_SELECTED_FILE_PATHS" ]; then\n'
        "    set -- $NAUTILUS_SCRIPT_SELECTED_FILE_PATHS\n"
        "fi\n"
        f'exec {cmd} "$@"\n'
    )


def _nautilus_install() -> None:
    files = _nautilus_files()
    _write(files["create"], _nautilus_script("--create"), executable=True)
    _write(files["verify"], _nautilus_script("--verify"), executable=True)


# --- Dolphin ------------------------------------------------------------------

def _dolphin_files() -> Dict[str, Path]:
    d = _data_dir() / "kio" / "servicemenus"
    return {
        "folders": d / "par2guard-folders.desktop",
        "par2": d / "par2guard-par2.desktop",
    }


def _dolphin_menu(mime: str, actions: List[Tuple[str, str, str, str]]) -> str:
    ids = "".join(f"{a[0]};" for a in actions)
    text = (
        "[Desktop Entry]\n"
        "Type=Service\n"
        "ServiceTypes=KonqPopupMenu/Plugin\n"
        f"MimeType={mime};\n"
        f"Actions={ids}\n"
        "X-KDE-Priority=TopLevel\n"
    )
    for action_id, name, flag, icon in actions:
        text += (
            f"\n[Desktop Action {action_id}]\n"
            f"Name={name}\n"
            f"Icon={icon}\n"
            f"Exec={_keyfile_value(_exec_command(flag, '%F'))}\n"
        )
    return text


def _dolphin_install() -> None:
    files = _dolphin_files()
    create = ("par2guardCreate", FM_CREATE_NAME, "--create", FM_ICON)
    verify = ("par2guardVerify", FM_VERIFY_NAME, "--verify", FM_ICON)
    # Plasma ignores service menus that are not marked executable.
    _write(files["folders"], _dolphin_menu("inode/directory", [create, verify]), executable=True)
    _write(files["par2"], _dolphin_menu(PAR2_MIME, [verify]), executable=True)


# --- Caja and PCManFM (shared FileManager-Actions format) ----------------------

def _fma_files() -> Dict[str, Path]:
    d = _data_dir() / "file-manager" / "actions"
    return {
        "create": d / "par2guard-create.desktop",
        "verify": d / "par2guard-verify.desktop",
    }


def _fma_action(name: str, tip: str, flag: str, mimes: List[str]) -> str:
    profiles = [f"p{i}" for i in range(len(mimes))]
    text = (
        "[Desktop Entry]\n"
        "Type=Action\n"
        f"Name={name}\n"
        f"Tooltip={tip}\n"
        f"Icon={FM_ICON}\n"
        f"Profiles={''.join(p + ';' for p in profiles)}\n"
    )
    for profile, mime in zip(profiles, mimes):
        text += (
            f"\n[X-Action-Profile {profile}]\n"
            f"MimeTypes={mime};\n"
            f"Exec={_keyfile_value(_exec_command(flag, '%F'))}\n"
        )
    return text


def _fma_install() -> None:
    files = _fma_files()
    _write(files["create"], _fma_action(
        FM_CREATE_NAME, FM_CREATE_TIP, "--create", ["inode/directory"]))
    _write(files["verify"], _fma_action(
        FM_VERIFY_NAME, FM_VERIFY_TIP, "--verify", ["inode/directory", PAR2_MIME]))


# --- Thunar -------------------------------------------------------------------

def _thunar_file() -> Path:
    return _config_dir() / "Thunar" / "uca.xml"


def _thunar_default_file() -> Optional[Path]:
    """Thunar's system-wide default uca.xml, used to seed a new user file."""
    dirs = os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg"
    for d in dirs.split(":"):
        p = Path(d) / "Thunar" / "uca.xml"
        if p.is_file():
            return p
    return None


def _thunar_load() -> "ET.ElementTree":
    """
    Load the user's uca.xml, or Thunar's default if there is none yet.

    Starting from an empty file instead would make Thunar's own default
    actions (such as "Open Terminal Here") disappear.
    """
    user = _thunar_file()
    source = user if user.is_file() else _thunar_default_file()
    if source is None:
        return ET.ElementTree(ET.Element("actions"))
    return ET.parse(source)


def _thunar_strip_ours(root: "ET.Element") -> int:
    removed = 0
    for action in list(root.findall("action")):
        uid = (action.findtext("unique-id") or "").strip()
        if uid.startswith(THUNAR_ID_PREFIX):
            root.remove(action)
            removed += 1
    return removed


def _thunar_action(uid: str, name: str, tip: str, flag: str, patterns: str, kinds: List[str]) -> "ET.Element":
    action = ET.Element("action")
    for tag, text in (
        ("icon", FM_ICON),
        ("name", name),
        ("submenu", ""),
        ("unique-id", THUNAR_ID_PREFIX + uid),
        ("command", _exec_command(flag, "%F")),
        ("description", tip),
        ("range", ""),
        ("patterns", patterns),
    ):
        ET.SubElement(action, tag).text = text
    for kind in kinds:
        ET.SubElement(action, kind)
    return action


def _thunar_save(tree: "ET.ElementTree") -> None:
    user = _thunar_file()
    user.parent.mkdir(parents=True, exist_ok=True)
    if user.is_file():
        shutil.copy2(user, user.with_name("uca.xml.par2guard-backup"))
    ET.indent(tree, space="  ")
    tree.write(user, encoding="UTF-8", xml_declaration=True)


def _thunar_install() -> None:
    tree = _thunar_load()
    root = tree.getroot()
    _thunar_strip_ours(root)
    root.append(_thunar_action(
        "create", FM_CREATE_NAME, FM_CREATE_TIP, "--create", "*", ["directories"]))
    # Thunar matches one pattern per action, so folders and .par2 files each
    # get their own Verify entry. Only one ever shows for a given selection.
    root.append(_thunar_action(
        "verify-folders", FM_VERIFY_NAME, FM_VERIFY_TIP, "--verify", "*", ["directories"]))
    root.append(_thunar_action(
        "verify-par2", FM_VERIFY_NAME, FM_VERIFY_TIP, "--verify", "*.par2", ["other-files"]))
    _thunar_save(tree)


def _thunar_uninstall() -> None:
    if not _thunar_file().is_file():
        return
    tree = ET.parse(_thunar_file())
    if _thunar_strip_ours(tree.getroot()):
        _thunar_save(tree)


def _thunar_installed() -> bool:
    try:
        if not _thunar_file().is_file():
            return False
        root = ET.parse(_thunar_file()).getroot()
    except (OSError, ET.ParseError):
        return False
    return any(
        (a.findtext("unique-id") or "").startswith(THUNAR_ID_PREFIX)
        for a in root.findall("action")
    )


# --- Registry -----------------------------------------------------------------

class FileManagerSupport(NamedTuple):
    key: str
    name: str
    binaries: Tuple[str, ...]
    files: Optional[Callable[[], Dict[str, Path]]]
    install: Callable[[], None]

    def present(self) -> bool:
        return any(shutil.which(b) for b in self.binaries)

    def installed(self) -> bool:
        if self.files is None:
            return _thunar_installed()
        return all(p.exists() for p in self.files().values())

    def uninstall(self) -> None:
        if self.files is None:
            _thunar_uninstall()
            return
        for p in self.files().values():
            if p.exists():
                p.unlink()


FILE_MANAGERS: List[FileManagerSupport] = [
    FileManagerSupport("nemo", "Nemo", ("nemo",), _nemo_files, _nemo_install),
    FileManagerSupport("nautilus", "Files (Nautilus)", ("nautilus",), _nautilus_files, _nautilus_install),
    FileManagerSupport("dolphin", "Dolphin", ("dolphin",), _dolphin_files, _dolphin_install),
    # Caja and PCManFM read the same files, so they share an installer.
    FileManagerSupport("caja", "Caja", ("caja",), _fma_files, _fma_install),
    FileManagerSupport("pcmanfm", "PCManFM", ("pcmanfm", "pcmanfm-qt"), _fma_files, _fma_install),
    FileManagerSupport("thunar", "Thunar", ("thunar",), None, _thunar_install),
]


def detected_file_managers() -> List[FileManagerSupport]:
    return [fm for fm in FILE_MANAGERS if fm.present()]


def file_manager_actions_installed() -> bool:
    """True if the entries are in place for at least one installed file manager."""
    return any(fm.installed() for fm in detected_file_managers())


def install_file_manager_actions() -> Tuple[bool, str]:
    """Add the right-click entries for every file manager found on this system."""
    found = detected_file_managers()
    if not found:
        return False, "No supported file manager was found."
    done: List[str] = []
    failed: List[str] = []
    for fm in found:
        try:
            fm.install()
            done.append(fm.name)
        except (OSError, ET.ParseError) as e:
            failed.append(f"{fm.name} ({e})")
    msg = ""
    if done:
        msg = (
            f"Added Par2Guard to the right-click menu in {', '.join(done)}. "
            "A file manager that was already open may need restarting first."
        )
    if failed:
        msg += (" " if msg else "") + f"Could not add it to: {'; '.join(failed)}."
    return not failed, msg


def uninstall_file_manager_actions() -> Tuple[bool, str]:
    """Remove the right-click entries from every supported file manager."""
    failed: List[str] = []
    for fm in FILE_MANAGERS:
        try:
            fm.uninstall()
        except (OSError, ET.ParseError) as e:
            failed.append(f"{fm.name} ({e})")
    if failed:
        return False, f"Could not remove the right-click entries from: {'; '.join(failed)}."
    return True, "Removed Par2Guard from the right-click menus."


# -----------------------------------------------------------------------------
# Log pane widget (read-only scrolling log output)
# -----------------------------------------------------------------------------

class LogPane(Gtk.Box):
    """Monospace log view with Clear/Copy controls."""

    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        self.textview = Gtk.TextView()
        self.textview.set_editable(False)
        self.textview.set_monospace(True)
        # Wrap long lines (messages, long paths) to the width of the pane
        # rather than letting them run off the edge. WORD_CHAR breaks
        # between words where it can, and mid-word only for something too
        # long to fit, such as a long path.
        self.textview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.textview.set_left_margin(4)
        self.textview.set_right_margin(4)
        self.buffer = self.textview.get_buffer()

        scroller = Gtk.ScrolledWindow()
        scroller.set_hexpand(True)
        scroller.set_vexpand(True)
        scroller.add(self.textview)

        btnbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_clear = Gtk.Button.new_with_label("Clear log")
        self.btn_copy = Gtk.Button.new_with_label("Copy")
        btnbox.pack_start(self.btn_clear, False, False, 0)
        btnbox.pack_start(self.btn_copy, False, False, 0)

        self.pack_start(scroller, True, True, 0)
        self.pack_start(btnbox, False, False, 0)

        self.btn_clear.connect("clicked", lambda *_: self.buffer.set_text(""))
        self.btn_copy.connect("clicked", self._on_copy)

        self.btn_clear.set_tooltip_text("Clear the log output.")
        self.btn_copy.set_tooltip_text("Copy the entire log to clipboard.")

    def append(self, text: str) -> None:
        """Append text and scroll to the end."""
        self.buffer.insert(self.buffer.get_end_iter(), text)
        # Scroll using a temporary mark, then delete it. Creating an unnamed
        # mark on every append and never deleting it leaks marks steadily
        # through a long verbose run.
        mark = self.buffer.create_mark(None, self.buffer.get_end_iter(), False)
        self.textview.scroll_mark_onscreen(mark)
        self.buffer.delete_mark(mark)

    def _on_copy(self, *_: Any) -> None:
        """Copy entire log buffer to clipboard."""
        start, end = self.buffer.get_bounds()
        txt = self.buffer.get_text(start, end, True)
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(txt, -1)


# -----------------------------------------------------------------------------
# Runner: sequential PAR2 execution engine
# -----------------------------------------------------------------------------

# A job is: (argv, cwd, mode, label, ref)
#   ref is an optional path back to the .par2 file, used so that verify
#   results can be handed to the Repair tab.
Job = Tuple[List[str], Optional[str], str, str, Optional[str]]

class Result(NamedTuple):
    """One finished job: its display label, its .par2 path, and what was found."""

    label: str
    ref: Optional[str]
    detail: ItemDetail


class Runner:
    """
    Runs jobs sequentially in a worker thread.

    - Streams stdout to the log.
    - Provides a status line via `on_state`.
    - Emits per-job completion messages via `on_done_msg`.
    - Produces summaries for verify/repair batches.
    - Reports the finished batch via `on_batch_done`.
    """

    def __init__(
        self,
        on_text: Callable[[str], None],
        on_state: Callable[[Any], None],  # bool or status string
        on_done_msg: Callable[[str], None],
        is_verbose: Callable[[], bool],
        on_batch_done: Optional[Callable[[str, Dict[str, List[Result]]], None]] = None,
        on_progress: Optional[Callable[[str, float], None]] = None,
        remove_backups: Optional[Callable[[], bool]] = None,
        trash_backups: Optional[Callable[[], bool]] = None,
        after_batch: Optional[Callable[[str, Dict[str, List["Result"]]], List["Job"]]] = None,
    ) -> None:
        self.on_text = on_text
        self.on_state = on_state
        self.on_done_msg = on_done_msg
        self.is_verbose = is_verbose
        self.on_batch_done = on_batch_done
        self.on_progress = on_progress
        self.remove_backups = remove_backups or (lambda: False)
        # Whether disposal means "to the rubbish bin" (True) or permanent
        # deletion (False). Defaults to binning, the safer choice.
        self.trash_backups = trash_backups or (lambda: True)
        # Called from the worker thread when a batch finishes. It may return a
        # follow-up batch (e.g. verifying freshly created sets), which starts
        # straight away without the UI dropping back to idle in between. It
        # must not touch GTK widgets.
        self.after_batch = after_batch

        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._queue: List[Job] = []
        self._cancel_requested = False

        self._total_jobs = 0
        self._completed_jobs = 0
        self._batch_mode = ""
        self._results: Dict[str, List[Result]] = {}

    @staticmethod
    def _empty_results() -> Dict[str, List[Result]]:
        return {
            "create_ok": [],
            "create_failed": [],
            "verify_ok": [],
            "verify_need_repair": [],
            "verify_unrepairable": [],
            "verify_failed": [],
            "repair_repaired": [],
            "repair_not_required": [],
            "repair_unrepairable": [],
            "repair_failed": [],
        }

    def is_busy(self) -> bool:
        """True from the moment a batch is queued until it has fully finished."""
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            return running or bool(self._queue) or bool(self._batch_mode)

    def is_running(self) -> bool:
        """True if a subprocess is currently executing."""
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def cancel(self) -> None:
        """
        Cancel the current operation:
        - Clear queued jobs.
        - SIGINT the running process (if any).

        The batch summary is suppressed for a cancelled run, since the
        counts would be misleading.
        """
        with self._lock:
            self._cancel_requested = True
            p = self._proc
            self._queue.clear()

        if p and p.poll() is None:
            try:
                p.send_signal(signal.SIGINT)
            except Exception:
                pass

    def run_many(self, jobs: List[Job]) -> None:
        """Enqueue a batch of jobs and start processing."""
        if not jobs:
            return

        self._begin_batch(jobs)

    def _begin_batch(self, jobs: List[Job], header: Optional[str] = None) -> bool:
        """Queue a batch and start it. Returns False if one is already running."""
        with self._lock:
            # Refuse to start a second batch on top of a running one. The UI
            # disables the buttons, but a fast double-click could otherwise
            # slip through and scramble the counters and summary.
            if self._proc is not None and self._proc.poll() is None:
                return False
            if self._queue:
                return False

            self._cancel_requested = False
            self._queue.extend(jobs)
            self._total_jobs = len(self._queue)
            self._completed_jobs = 0
            self._batch_mode = jobs[0][2]
            self._results = self._empty_results()

        if header is None:
            header = {
                "create": "Creating parity files",
                "verify": "Verifying files",
                "repair": "Repairing files",
            }.get(jobs[0][2], "Working")

        GLib.idle_add(
            self.on_text,
            f"\n──────── {header} ────────\n",
        )
        self._kick()
        return True

    def run_one(
        self,
        argv: List[str],
        cwd: Optional[str],
        mode: str,
        label: str = "",
        ref: Optional[str] = None,
    ) -> None:
        """Convenience wrapper for running one job."""
        self.run_many([(argv, cwd, mode, label or mode, ref)])

    def _kick(self) -> None:
        """
        Start the next job if idle, otherwise do nothing.
        When the queue empties, complete the batch.
        """
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return

            if self._queue:
                argv, cwd, mode, label, ref = self._queue.pop(0)

                total = self._total_jobs
                done = self._completed_jobs + 1

                action = {
                    "verify": "Verifying",
                    "repair": "Repairing",
                    "create": "Creating",
                }.get(mode, "Running")

                # Log which item is being processed.
                if label:
                    GLib.idle_add(self.on_text, f"\n({label})\n")

                GLib.idle_add(
                    self.on_state,
                    f"{action} {done} / {total} items…  ({label})",
                )

                self._start(argv, cwd, mode, label, ref)
                return

            # Queue empty: finish batch.
            mode = self._batch_mode
            completed = self._completed_jobs
            results = dict(self._results)
            cancelled = self._cancel_requested

            self._batch_mode = ""
            self._total_jobs = 0
            self._completed_jobs = 0

        if cancelled:
            GLib.idle_add(self.on_text, "\nCancelled. Remaining items were not processed.\n")
        elif completed and mode in ("verify", "repair"):
            summary = self._format_summary(mode, completed, results)
            GLib.idle_add(self.on_done_msg, summary)
        elif completed > 1 and mode == "create":
            GLib.idle_add(self.on_done_msg, self._format_create_summary(completed, results))

        if not cancelled and mode and self.on_batch_done is not None:
            GLib.idle_add(self.on_batch_done, mode, results)

        if not cancelled and mode and self.after_batch is not None:
            try:
                follow_up = self.after_batch(mode, results) or []
            except Exception as e:
                GLib.idle_add(self.on_text, f"\nCould not queue follow-up jobs: {e}\n")
                follow_up = []
            if follow_up and self._begin_batch(
                follow_up, header="Verifying newly created parity sets"
            ):
                return

        GLib.idle_add(self.on_state, False)

    def _start(
        self,
        argv: List[str],
        cwd: Optional[str],
        mode: str,
        label: str,
        ref: Optional[str],
    ) -> None:
        """Launch a subprocess in a worker thread and stream output."""

        def worker() -> None:
            tail: List[str] = []
            buf: List[str] = []
            last_flush = time.time()
            parser = Par2OutputParser()
            started_at = time.time()

            # Progress throttling: par2 emits hundreds of progress lines per
            # second. Pushing every one through GLib.idle_add would flood the
            # main loop for no visible benefit.
            last_phase = ""
            last_frac = -1.0
            last_progress_at = 0.0

            def report_progress(line: str) -> None:
                nonlocal last_phase, last_frac, last_progress_at
                if self.on_progress is None:
                    return
                parsed = parse_progress(line)
                if parsed is None:
                    return
                phase, frac = parsed
                now = time.time()
                changed_phase = phase != last_phase
                moved = abs(frac - last_frac) >= 0.005
                if not changed_phase and not moved:
                    return
                if not changed_phase and (now - last_progress_at) < 0.08:
                    return
                last_phase, last_frac, last_progress_at = phase, frac, now
                GLib.idle_add(self.on_progress, phase, frac)

            def keep_tail(line: str) -> None:
                tail.append(line)
                if len(tail) > 300:
                    del tail[:60]

            def should_show(line: str) -> bool:
                """
                In non-verbose mode, hide progress spam and show only key lines.
                """
                if self.is_verbose():
                    return True

                stripped = line.strip()
                if not stripped:
                    return False

                important_prefixes = (
                    "Block size:",
                    "Source file count:",
                    "Source block count:",
                    "Recovery block count:",
                    "Recovery file count:",
                    "There are",
                    "All files are correct",
                    "Repair is required",
                    "Repair is possible",
                    "Repair is not possible",
                    "Repair is not required",
                    "Repair complete",
                    "Repair completed",
                    "Repair failed",
                    "Repair not required",
                    "Verification complete",
                    "Parity files created successfully",
                    "You need",
                    # Error lines. Without these, a failing run in non-verbose
                    # mode would tell the user to "see log for details" and
                    # then show them a log with no details in it.
                    "Could not",
                    "Cannot",
                    "Unable to",
                    "Failed to",
                    "Invalid",
                    "Error",
                    "ERROR",
                )

                return stripped.startswith(important_prefixes)

            def flush(force: bool = False) -> None:
                nonlocal last_flush
                if not buf:
                    return

                now = time.time()
                if force or len(buf) >= 60 or (now - last_flush) >= 0.12:
                    text = "".join(buf)
                    buf.clear()
                    last_flush = now
                    GLib.idle_add(self.on_text, text)

            rc = 1
            err: Optional[str] = None

            try:
                if which(PAR2_BIN) is None:
                    raise FileNotFoundError(f"'{PAR2_BIN}' not found in PATH")

                with self._lock:
                    self._proc = subprocess.Popen(
                        argv,
                        cwd=cwd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                    )
                    proc = self._proc

                assert proc.stdout is not None
                for line in proc.stdout:
                    keep_tail(line)
                    parser.feed(line)
                    report_progress(line)
                    if should_show(line):
                        buf.append(line)
                    flush(False)

                rc = proc.wait()
                flush(True)

            except Exception as e:
                err = str(e)

            finally:
                with self._lock:
                    self._proc = None
                    cancelled = self._cancel_requested

                # For a genuine failure in non-verbose mode, dump the captured
                # output so the user actually has the "details" we point them at.
                if (
                    err is None
                    and not cancelled
                    and not self.is_verbose()
                    and rc not in (PAR2_SUCCESS, PAR2_REPAIR_POSSIBLE, PAR2_REPAIR_NOT_POSSIBLE)
                    and tail
                ):
                    detail = "".join(tail[-40:])
                    GLib.idle_add(
                        self.on_text,
                        "\n──── par2 output (last lines) ────\n"
                        + detail
                        + "──────────────────────────────────\n",
                    )

                detail = parser.detail
                msg, classification = self._summarize_one(mode, rc, tail, err, detail)

                # Dispose of the corrupt originals par2 leaves behind for
                # damaged files, once the repair has succeeded.
                if (
                    mode == "repair"
                    and rc == PAR2_SUCCESS
                    and not cancelled
                    and self.remove_backups()
                ):
                    to_trash = self.trash_backups()
                    disposed, failed = remove_par2_backups(
                        cwd, detail, started_at, to_trash=to_trash
                    )
                    if disposed:
                        verb = "Moved" if to_trash else "Deleted"
                        where = " to the rubbish bin" if to_trash else ""
                        label_verb = "binned:  " if to_trash else "deleted: "
                        listing = "".join(
                            f"  {label_verb}{n}\n" for n in _cap(disposed)
                        )
                        GLib.idle_add(
                            self.on_text,
                            f"\n{verb} {_plural(len(disposed), 'corrupt original')}"
                            f"{where}:\n{listing}",
                        )
                    if failed:
                        listing = "".join(f"  failed:  {n}\n" for n in _cap(failed))
                        GLib.idle_add(
                            self.on_text,
                            f"\nCould not dispose of "
                            f"{_plural(len(failed), 'corrupt original')}:\n{listing}",
                        )

                with self._lock:
                    self._completed_jobs += 1
                    if classification:
                        self._results.setdefault(classification, []).append(
                            Result(label, ref, detail)
                        )

                GLib.idle_add(self.on_done_msg, msg)
                # Note: the batch state is only cleared in _kick(), when the
                # queue is actually empty. Signalling "idle" here would flash
                # "Ready" and re-enable the buttons between queued jobs.
                self._kick()

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _with_detail(msg: str, lines: List[str]) -> str:
        """Attach indented per-file lines beneath a summary message."""
        if not lines:
            return msg
        return "\n".join([msg] + _indent(lines, "  "))

    def _summarize_one(
        self,
        mode: str,
        rc: int,
        tail: List[str],
        err: Optional[str],
        detail: Optional[ItemDetail] = None,
    ) -> Tuple[str, str]:
        """
        Turn a completed subprocess run into a short user-friendly message.

        Returns:
          (message, classification_key)
        """
        if detail is None:
            detail = ItemDetail()

        failed_key = {
            "verify": "verify_failed",
            "repair": "repair_failed",
        }.get(mode, "")

        if err is not None:
            if "not found" in err.lower():
                return (
                    "Error: 'par2' not found. Install it (Mint/Ubuntu): sudo apt install par2",
                    failed_key,
                )
            return (f"Error: {err}", failed_key)

        with self._lock:
            if self._cancel_requested:
                return ("Cancelled.", "")

        joined = "".join(tail).lower()

        if mode == "create":
            if rc == PAR2_SUCCESS:
                return ("Parity files created successfully.", "create_ok")
            if "file already exists" in joined:
                return (
                    "Create failed: parity files already exist for this set. "
                    "Delete them first, or re-run and choose 'Delete and recreate'.",
                    "create_failed",
                )
            return (
                f"Create failed (par2 exit code {rc}). See log for details.",
                "create_failed",
            )

        problems = describe_problems(detail)

        if mode == "verify":
            # par2cmdline exit codes are authoritative here:
            #   0 = all files correct
            #   1 = damaged, but repair is possible
            #   2 = damaged, and repair is NOT possible
            if rc == PAR2_SUCCESS:
                n = len(detail.ok)
                extra = f" ({_plural(n, 'file')} checked)" if n else ""
                return (
                    f"All files verified successfully. Repair not required.{extra}",
                    "verify_ok",
                )
            if rc == PAR2_REPAIR_POSSIBLE:
                return (
                    self._with_detail("Verification complete. Repair is required.", problems),
                    "verify_need_repair",
                )
            if rc == PAR2_REPAIR_NOT_POSSIBLE:
                return (
                    self._with_detail(
                        "DAMAGED — repair is NOT possible with the available recovery blocks.",
                        problems,
                    ),
                    "verify_unrepairable",
                )
            return (
                f"Verification failed (par2 exit code {rc}). See log for details.",
                "verify_failed",
            )

        if mode == "repair":
            if rc == PAR2_SUCCESS:
                # par2's own words decide the outcome; the parsed detail only
                # shapes how we describe it. A repair that reported "complete"
                # is a repair even if we failed to parse a single Target line.
                if "repair is not required" in joined:
                    return ("Repair not required.", "repair_not_required")
                if not detail.has_problems() and "repair complete" not in joined:
                    return ("Repair not required.", "repair_not_required")

                count = detail.affected_count()
                headline = (
                    f"Repair completed successfully ({_plural(count, 'file')} restored)."
                    if count
                    else "Repair completed successfully."
                )
                return (
                    self._with_detail(headline, describe_repairs(detail)),
                    "repair_repaired",
                )
            if rc == PAR2_REPAIR_NOT_POSSIBLE:
                return (
                    self._with_detail(
                        "DAMAGED — repair is NOT possible with the available recovery blocks.",
                        problems,
                    ),
                    "repair_unrepairable",
                )
            if rc == PAR2_REPAIR_FAILED:
                return (
                    self._with_detail("Repair attempted but FAILED. See log for details.", problems),
                    "repair_failed",
                )
            return (f"Repair failed (par2 exit code {rc}). See log for details.", "repair_failed")

        return ("Operation completed successfully.", "")

    @staticmethod
    def _bucket(results: Dict[str, List[Result]], key: str) -> List[Result]:
        return results.get(key, [])

    @staticmethod
    def _section(
        title: str,
        items: List[Result],
        describe: Optional[Callable[[ItemDetail], List[str]]] = None,
    ) -> List[str]:
        """
        Render one summary section: each item's label, and beneath it the
        individual files affected, so a whole-library sweep says exactly
        which track was missing or damaged, not merely which folder.
        """
        if not items:
            return []

        out = [f"\n{title}\n"]
        for item in items:
            out.append(f"- {item.label}\n")
            if describe is not None:
                for line in describe(item.detail):
                    out.append(f"    {line}\n")
        return out

    def _format_create_summary(self, total: int, results: Dict[str, List[Result]]) -> str:
        """End-of-batch summary for a multi-folder create run."""
        ok = self._bucket(results, "create_ok")
        failed = self._bucket(results, "create_failed")
        lines = [
            "\n──────── Create Summary ────────\n",
            f"Processed: {_plural(total, 'item')}\n",
            f"Created: {len(ok)}\n",
        ]
        if failed:
            lines.append(f"Failed: {len(failed)}\n")
        lines += self._section("Failed items:", failed)
        lines.append("────────────────────────────────\n")
        return "".join(lines)

    def _format_summary(self, mode: str, total: int, results: Dict[str, List[Result]]) -> str:
        """Build a human-readable end-of-batch summary for verify/repair runs."""
        lines: List[str] = []

        if mode == "verify":
            ok = self._bucket(results, "verify_ok")
            need = self._bucket(results, "verify_need_repair")
            unrep = self._bucket(results, "verify_unrepairable")
            failed = self._bucket(results, "verify_failed")

            affected = sum(r.detail.affected_count() for r in need + unrep)

            lines.append("\n──────── Verification Summary ────────\n")
            lines.append(f"Checked: {_plural(total, 'item')}\n")
            lines.append(f"OK: {len(ok)}\n")
            lines.append(f"Require repair: {len(need)}\n")
            if unrep:
                lines.append(f"Damaged, NOT repairable: {len(unrep)}\n")
            if failed:
                lines.append(f"Failed: {len(failed)}\n")
            if affected:
                lines.append(f"Files affected: {affected}\n")

            lines += self._section("Items requiring repair:", need, describe_problems)
            lines += self._section(
                "Items damaged beyond repair (insufficient recovery blocks):",
                unrep,
                describe_problems,
            )
            lines += self._section("Failed items:", failed)

            lines.append("─────────────────────────────────────\n")
            return "".join(lines)

        repaired = self._bucket(results, "repair_repaired")
        notreq = self._bucket(results, "repair_not_required")
        unrep = self._bucket(results, "repair_unrepairable")
        failed = self._bucket(results, "repair_failed")

        restored = sum(r.detail.affected_count() for r in repaired)

        lines.append("\n──────── Repair Summary ────────\n")
        lines.append(f"Processed: {_plural(total, 'item')}\n")
        lines.append(f"Repaired: {len(repaired)}\n")
        lines.append(f"No repair needed: {len(notreq)}\n")
        if unrep:
            lines.append(f"Damaged, NOT repairable: {len(unrep)}\n")
        if failed:
            lines.append(f"Failed: {len(failed)}\n")
        if restored:
            lines.append(f"Files restored: {restored}\n")

        lines += self._section("Repaired items:", repaired, describe_repairs)
        lines += self._section(
            "Items damaged beyond repair (insufficient recovery blocks):",
            unrep,
            describe_problems,
        )
        lines += self._section("Failed items:", failed, describe_problems)

        lines.append("────────────────────────────────\n")
        return "".join(lines)


# -----------------------------------------------------------------------------
# File list widget (shared by Create / Verify / Repair tabs)
# -----------------------------------------------------------------------------

class FileList(Gtk.Box):
    """Reusable list widget for file/folder path entries."""

    def __init__(self, title: str, col_title: str = "Path") -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        self.store = Gtk.ListStore(str)

        header = Gtk.Label()
        header.set_markup(f"<b>{GLib.markup_escape_text(title)}</b>")
        header.set_xalign(0)

        self.view = Gtk.TreeView(model=self.store)
        renderer = Gtk.CellRendererText()
        col = Gtk.TreeViewColumn(col_title, renderer, text=0)
        col.set_resizable(True)
        col.set_expand(True)
        self.view.append_column(col)

        # Allow removing several entries at once.
        self.view.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)

        scroller = Gtk.ScrolledWindow()
        scroller.set_hexpand(True)
        scroller.set_vexpand(True)
        scroller.add(self.view)

        btnbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_add = Gtk.Button.new_with_label("Add…")
        self.btn_add_folder = Gtk.Button.new_with_label("Add folder…")
        self.btn_remove = Gtk.Button.new_with_label("Remove")
        self.btn_clear = Gtk.Button.new_with_label("Clear")

        btnbox.pack_start(self.btn_add, False, False, 0)
        btnbox.pack_start(self.btn_add_folder, False, False, 0)
        btnbox.pack_start(self.btn_remove, False, False, 0)
        btnbox.pack_start(self.btn_clear, False, False, 0)

        self.pack_start(header, False, False, 0)
        self.pack_start(scroller, True, True, 0)
        self.pack_start(btnbox, False, False, 0)

        self.btn_remove.connect("clicked", self._on_remove)
        self.btn_clear.connect("clicked", lambda *_: self.store.clear())

        self.btn_remove.set_tooltip_text("Remove the selected entries from the list.")
        self.btn_clear.set_tooltip_text("Remove all entries from the list.")

    def paths(self) -> List[str]:
        """Return all stored paths."""
        return [row[0] for row in self.store]

    def add_paths(self, paths: List[str]) -> None:
        """Add new unique paths to the list."""
        existing = set(self.paths())
        for p in paths:
            if p and p not in existing:
                self.store.append([p])
                existing.add(p)

    def _on_remove(self, *_: Any) -> None:
        """Remove the currently selected rows."""
        sel = self.view.get_selection()
        model, paths = sel.get_selected_rows()
        # Remove from the bottom up so the remaining tree paths stay valid.
        for tree_path in reversed(paths):
            it = model.get_iter(tree_path)
            model.remove(it)


# -----------------------------------------------------------------------------
# Create tab: PAR2 creation UI and logic
# -----------------------------------------------------------------------------

class CreateTab(Gtk.Box):
    """Create PAR2 sets for selected files (grouped by folder)."""

    def __init__(self, win: "MainWindow", runner: Runner, log: LogPane) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        self.win = win
        self.runner = runner
        self.log = log

        # If True, we skip the overwrite preflight during the current create action.
        self._overwrite_confirmed = False

        grid = Gtk.Grid(column_spacing=10, row_spacing=10)
        self.basic_grid = grid

        self.redundancy = Gtk.SpinButton.new_with_range(1, 100, 1)
        self.redundancy.set_value(_coerce_int(cfg_get("redundancy_percent", "10"), 10))

        # The archive base name is an optional override. Left empty, each set
        # is named from its folder (including the "Album - Disc 1" form for
        # disc subfolders); the placeholder shows the name that will be used.
        self.archive_name = Gtk.Entry()
        self.archive_name.set_hexpand(True)
        self.archive_name.set_tooltip_text(
            "Leave empty to name each parity set after its folder.\n"
            "Type a name to override it (single folder only)."
        )

        lbl_r = Gtk.Label(label="Redundancy (%)")
        lbl_r.set_xalign(0)
        lbl_a = Gtk.Label(label="Archive base name (-a)")
        lbl_a.set_xalign(0)

        grid.attach(lbl_r, 0, 0, 1, 1)
        grid.attach(self.redundancy, 1, 0, 1, 1)
        grid.attach(lbl_a, 0, 1, 1, 1)
        grid.attach(self.archive_name, 1, 1, 1, 1)

        # --- Advanced options (collapsed by default)
        self.adv_expander = Gtk.Expander(label="Advanced options")
        self.adv_expander.set_expanded(False)

        adv = Gtk.Grid(column_spacing=10, row_spacing=10)
        adv.set_margin_top(6)
        adv.set_margin_bottom(6)

        lbl_bs = Gtk.Label(label="Block size")
        lbl_bs.set_xalign(0)

        self.blocksize_labels = [
            "Auto",
            "64 KB",
            "128 KB",
            "256 KB",
            "512 KB",
            "1 MB",
            "Custom…",
        ]

        self.blocksize_combo = Gtk.ComboBoxText()
        for t in self.blocksize_labels:
            self.blocksize_combo.append_text(t)

        # par2 requires a block size that is a multiple of 4 bytes, so step in 4s.
        self.blocksize_custom = Gtk.SpinButton.new_with_range(4, 1024 * 1024 * 1024, 4)
        self.blocksize_custom.set_value(1024 * 1024)
        self.blocksize_custom.set_sensitive(False)
        self.blocksize_custom.set_tooltip_text(
            "Block size in bytes. Must be divisible by 4.\n"
            "Non-conforming values will be adjusted automatically."
        )

        # Block size is stored in bytes, so custom values survive a restart intact.
        bs_bytes = _coerce_int(cfg_get("block_size_bytes", "0"), 0)
        preset_map = {
            64 * 1024: "64 KB",
            128 * 1024: "128 KB",
            256 * 1024: "256 KB",
            512 * 1024: "512 KB",
            1024 * 1024: "1 MB",
        }
        if bs_bytes <= 0:
            self.blocksize_combo.set_active(0)  # Auto
        elif bs_bytes in preset_map:
            self.blocksize_combo.set_active(self.blocksize_labels.index(preset_map[bs_bytes]))
        else:
            self.blocksize_combo.set_active(self.blocksize_labels.index("Custom…"))
            self.blocksize_custom.set_value(bs_bytes)
            self.blocksize_custom.set_sensitive(True)

        lbl_rm = Gtk.Label(label="Redundancy mode")
        lbl_rm.set_xalign(0)

        self.rb_percent = Gtk.RadioButton.new_with_label_from_widget(None, "Percentage")
        self.rb_blocks = Gtk.RadioButton.new_with_label_from_widget(
            self.rb_percent, "Recovery blocks"
        )
        self.rb_percent.set_active(True)

        lbl_rc = Gtk.Label(label="Recovery blocks")
        lbl_rc.set_xalign(0)

        self.recovery_blocks = Gtk.SpinButton.new_with_range(1, 10_000_000, 1)
        self.recovery_blocks.set_value(100)
        self.recovery_blocks.set_sensitive(False)

        adv.attach(lbl_bs, 0, 0, 1, 1)
        adv.attach(self.blocksize_combo, 1, 0, 1, 1)
        adv.attach(Gtk.Label(label="Custom (bytes)"), 0, 1, 1, 1)
        adv.attach(self.blocksize_custom, 1, 1, 1, 1)

        adv.attach(lbl_rm, 0, 2, 1, 1)
        rm_box = Gtk.Box(spacing=10)
        rm_box.pack_start(self.rb_percent, False, False, 0)
        rm_box.pack_start(self.rb_blocks, False, False, 0)
        adv.attach(rm_box, 1, 2, 1, 1)

        adv.attach(lbl_rc, 0, 3, 1, 1)
        adv.attach(self.recovery_blocks, 1, 3, 1, 1)

        self.adv_expander.add(adv)

        self.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 6)
        self.pack_start(self.adv_expander, False, False, 0)

        # Signals
        self.blocksize_combo.connect("changed", self._on_blocksize_changed)
        self.rb_percent.connect("toggled", self._on_redundancy_mode_changed)
        self.rb_blocks.connect("toggled", self._on_redundancy_mode_changed)

        # Restore create mode from config
        create_mode = cfg_get("create_mode", "redundancy")
        self.rb_blocks.set_active(create_mode == "recovery_blocks")

        # Restore recovery block count from config
        self.recovery_blocks.set_value(_coerce_int(cfg_get("recovery_blocks", "100"), 100))

        self.filelist = FileList("Files to protect")
        self.filelist.btn_add.connect("clicked", self._add_files)
        self.filelist.btn_add_folder.connect("clicked", self._add_folder)
        self.filelist.store.connect("row-inserted", self._on_list_changed)
        self.filelist.store.connect("row-deleted", self._on_list_changed)
        self._refresh_name_hint()

        self.filelist.btn_add.set_tooltip_text("Add one or more files to protect with PAR2.")
        self.filelist.btn_add_folder.set_tooltip_text(
            "Add all files from a folder (recursive optional)."
        )

        btnbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_create = Gtk.Button.new_with_label("Create PAR2")
        self.btn_create.set_tooltip_text(
            "Create PAR2 parity files for the selected files/folders."
        )
        btnbox.pack_start(self.btn_create, False, False, 0)
        self.btn_create.connect("clicked", self._on_create)

        self.pack_start(grid, False, False, 0)
        self.pack_start(self.filelist, True, True, 0)
        self.pack_start(btnbox, False, False, 0)

    def _add_files(self, *_: Any) -> None:
        dialog = create_file_dialog(
            self.win, "Select files", Gtk.FileChooserAction.OPEN, self.win.session_path
        )
        dialog.set_select_multiple(True)
        resp = dialog.run()
        if resp == Gtk.ResponseType.OK:
            files = dialog.get_filenames()
            if files:
                self.win.session_path = os.path.dirname(files[0])
            self.filelist.add_paths(files)
        dialog.destroy()

    def _add_folder(self, *_: Any) -> None:
        dialog = create_file_dialog(
            self.win, "Select folder", Gtk.FileChooserAction.SELECT_FOLDER, self.win.session_path
        )
        resp = dialog.run()
        if resp == Gtk.ResponseType.OK:
            folder = dialog.get_filename()
            if folder:
                self.win.session_path = folder
                self.add_folders([folder])
        dialog.destroy()

    def add_folders(self, folders: List[str]) -> int:
        """
        Add every file in each folder, honouring the "include subfolders"
        preference. Returns the number of files added.

        The archive name is deliberately not filled in: an auto-filled bare
        folder name ("Disc 1", or a root folder's name) would override the
        derived per-folder naming.
        """
        recursive = cfg_get("recursive_add", "1") == "1"
        before = len(self.filelist.paths())
        found = 0
        for folder in folders:
            paths = collect_files_for_create(folder, recursive)
            found += len(paths)
            self.filelist.add_paths(paths)

        if found == 0:
            hint = "" if recursive else (
                " Subfolders are not included — this can be changed in Preferences."
            )
            self.log.append(f"No files found to protect.{hint}\n")

        return len(self.filelist.paths()) - before

    def reset(self) -> None:
        """Empty the file list and the archive name override."""
        self.filelist.store.clear()
        self.archive_name.set_text("")

    def _on_list_changed(self, *_: Any) -> None:
        # An empty list means the next album starts afresh: drop any name
        # typed for the previous one, so it cannot be applied to the wrong set.
        if len(self.filelist.store) == 0:
            self.archive_name.set_text("")
        self._refresh_name_hint()

    def _refresh_name_hint(self) -> None:
        """Show the name(s) creation will use when no override is typed."""
        groups = self._group_files_by_folder()
        if not groups:
            hint = "Automatic — taken from the folder name"
        elif len(groups) == 1:
            folder = next(iter(groups))
            name = derive_archive_base(Path(folder), "", False)
            hint = f"Automatic: {name}"
        else:
            hint = f"Automatic — one set per folder ({len(groups)} folders)"
        self.archive_name.set_placeholder_text(hint)

    def _on_blocksize_changed(self, *_: Any) -> None:
        label = self.blocksize_combo.get_active_text() or "Auto"
        self.blocksize_custom.set_sensitive(label.startswith("Custom"))

    def _on_redundancy_mode_changed(self, *_: Any) -> None:
        use_blocks = self.rb_blocks.get_active()
        self.redundancy.set_sensitive(not use_blocks)
        self.recovery_blocks.set_sensitive(use_blocks)

    def _get_blocksize_bytes(self) -> Optional[int]:
        """Return chosen block size in bytes, or None for Auto."""
        label = self.blocksize_combo.get_active_text() or "Auto"
        if label == "Auto":
            return None
        if label == "64 KB":
            return 64 * 1024
        if label == "128 KB":
            return 128 * 1024
        if label == "256 KB":
            return 256 * 1024
        if label == "512 KB":
            return 512 * 1024
        if label == "1 MB":
            return 1024 * 1024
        return int(self.blocksize_custom.get_value())

    def _group_files_by_folder(self) -> Dict[str, List[str]]:
        """Group the selected files by containing folder (PAR2 sets are folder-scoped)."""
        files = [p for p in self.filelist.paths() if not p.lower().endswith(".par2")]
        groups: Dict[str, List[str]] = {}
        for f in files:
            groups.setdefault(os.path.dirname(f), []).append(f)
        return groups

    def _base_for_folder(self, folder: str, user_base: str, multi: bool) -> str:
        """
        The archive base name this folder will actually use.

        This must agree exactly with the name passed to par2's -a option,
        otherwise the overwrite check looks for the wrong files (and the
        multi-disc naming scheme silently defeats it).
        """
        return derive_archive_base(folder=Path(folder), user_base=user_base, multi=multi)

    def _on_create(self, *_: Any) -> None:
        """
        Build one create job per folder (PAR2 sets are folder-scoped).

        If existing PAR2 files are found, prompt once to delete/recreate.
        """
        groups = self._group_files_by_folder()
        if not groups:
            self.log.append("Please add at least one file.\n")
            return

        user_base = self.archive_name.get_text().strip()
        multi = len(groups) > 1

        # Preflight check: detect existing PAR2 files unless overwrite is confirmed.
        # The base name used here is the same one creation will use, including
        # the derived "Album - Disc 1" form for disc subfolders.
        if not self._overwrite_confirmed:
            for folder in groups:
                base = self._base_for_folder(folder, user_base, multi)
                if par2_files_for_base(folder, base):
                    self.prompt_overwrite_existing_par2()
                    return

        # Validate/normalise block size (par2 requires a multiple of 4 bytes).
        bs = self._get_blocksize_bytes()
        if bs is not None and bs % 4 != 0:
            fixed = max(4, bs - (bs % 4))
            self.log.append(
                f"Block size adjusted from {bs} to {fixed} bytes "
                "(must be divisible by 4).\n"
            )
            self.blocksize_custom.set_value(fixed)
            bs = fixed

        # Persist UI settings to config.
        cfg_set("redundancy_percent", str(int(self.redundancy.get_value())))
        cfg_set("create_mode", "recovery_blocks" if self.rb_blocks.get_active() else "redundancy")
        cfg_set("block_size_bytes", "0" if bs is None else str(bs))
        cfg_set("recovery_blocks", str(int(self.recovery_blocks.get_value())))

        jobs: List[Job] = []

        if multi and user_base:
            self.log.append(
                "Multiple folders detected — using folder names for archive base name.\n"
            )

        for folder, folder_files in sorted(groups.items()):
            cwd = folder
            rel_files = [os.path.relpath(f, cwd) for f in sorted(folder_files)]

            base_name = self._base_for_folder(folder, user_base, multi)

            # Use the actual archive name everywhere (log, status, summaries)
            label = base_name or Path(cwd).name or "create"

            argv = [PAR2_BIN, "c"]

            if bs is not None:
                argv.append(f"-s{bs}")

            if self.rb_blocks.get_active():
                argv.append(f"-c{int(self.recovery_blocks.get_value())}")
            else:
                argv.append(f"-r{int(self.redundancy.get_value())}")

            argv += ["-a", base_name]

            # "--" terminates option parsing. Without it, any source file whose
            # name begins with '-' (common with album-prefixed track names, e.g.
            # Ed Sheeran's "- (Deluxe Edition)") is misread by par2 as an option.
            argv += ["--"]
            argv += rel_files

            jobs.append(
                (argv, cwd, "create", label, os.path.join(cwd, f"{base_name}.par2"))
            )

        self.runner.run_many(jobs)

    def prompt_overwrite_existing_par2(self) -> None:
        """
        Ask once whether to delete/recreate existing PAR2 files.

        If the user agrees:
        - delete the matching PAR2 sets across all involved folders
        - then immediately resume creation.
        """
        dialog = Gtk.MessageDialog(
            transient_for=self.win,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.NONE,
            text="Parity files already exist",
        )
        dialog.format_secondary_text(
            "Parity files already exist for this set.\n\n"
            "Do you want to delete the existing PAR2 files and recreate them?"
        )
        dialog.add_buttons(
            "Cancel", Gtk.ResponseType.CANCEL,
            "Delete and recreate", Gtk.ResponseType.OK,
        )

        response = dialog.run()
        dialog.destroy()

        if response != Gtk.ResponseType.OK:
            self.log.append("Create cancelled: existing PAR2 files were left untouched.\n")
            return

        self._overwrite_confirmed = True
        self._delete_existing_par2_for_selection()

        # Resume create immediately after deletion.
        self._on_create()

    def _delete_existing_par2_for_selection(self) -> None:
        """
        Delete the existing PAR2 sets for all selected folders.

        Only files that belong to the exact set being recreated are removed;
        an unrelated set sharing a name prefix in the same folder is left alone.
        """
        groups = self._group_files_by_folder()
        if not groups:
            return

        user_base = self.archive_name.get_text().strip()
        multi = len(groups) > 1

        total_removed = 0

        for folder in groups:
            base = self._base_for_folder(folder, user_base, multi)
            for name in par2_files_for_base(folder, base):
                try:
                    os.remove(os.path.join(folder, name))
                    total_removed += 1
                except Exception as e:
                    self.log.append(f"Failed to delete {name}: {e}\n")

        if total_removed:
            self.log.append(
                f"Deleted {_plural(total_removed, 'existing PAR2 file')}. "
                "Recreating parity sets…\n\n"
            )
        else:
            self.log.append("No PAR2 files were deleted.\n")


# -----------------------------------------------------------------------------
# Verify / Repair tab
# -----------------------------------------------------------------------------

class VerifyRepairTab(Gtk.Box):
    """Verify or Repair mode tab (one job per PAR2 set)."""

    def __init__(self, win: "MainWindow", runner: Runner, log: LogPane, mode: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        assert mode in ("verify", "repair")

        self.win = win
        self.runner = runner
        self.log = log
        self.mode = mode

        # Populated after a verify batch: the .par2 paths that need repairing.
        self.pending_repairs: List[str] = []

        self.par2list = FileList("PAR2 sets (.par2)")
        self.par2list.btn_add.connect("clicked", self._add_par2)
        self.par2list.btn_add_folder.connect("clicked", self._add_folder_par2)

        self.par2list.btn_add.set_tooltip_text(
            "Add one or more specific .par2 files manually.\n"
            "Use this when you know which item you want to verify/repair."
        )
        self.par2list.btn_add_folder.set_tooltip_text(
            "Scan a folder recursively for PAR2 sets.\n"
            "Adds one entry per set (main .par2 file only)."
        )

        btnbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        label = "Verify" if mode == "verify" else "Repair"
        self.btn_run = Gtk.Button.new_with_label(label)
        self.btn_run.set_tooltip_text(f"Run par2 {label.lower()} for all entries in the list.")
        btnbox.pack_start(self.btn_run, False, False, 0)
        self.btn_run.connect("clicked", self._on_run)

        # Only the Verify tab offers a hand-off to the Repair tab.
        self.btn_send_repair: Optional[Gtk.Button] = None
        if mode == "verify":
            self.btn_send_repair = Gtk.Button.new_with_label("Send repairable items to Repair")
            self.btn_send_repair.set_sensitive(False)
            self.btn_send_repair.set_tooltip_text(
                "Copy the items that need (and can be) repaired into the Repair tab."
            )
            self.btn_send_repair.connect("clicked", self._on_send_to_repair)
            btnbox.pack_start(self.btn_send_repair, False, False, 0)

        self.pack_start(self.par2list, True, True, 0)
        self.pack_start(btnbox, False, False, 0)

    def set_pending_repairs(self, paths: List[str]) -> None:
        """Record the repairable items from the last verify run."""
        self.pending_repairs = list(paths)
        if self.btn_send_repair is not None:
            self.btn_send_repair.set_sensitive(bool(paths))

    def _on_send_to_repair(self, *_: Any) -> None:
        if not self.pending_repairs:
            return
        self.win.send_to_repair(self.pending_repairs)

    def _add_par2(self, *_: Any) -> None:
        dialog = create_file_dialog(
            self.win,
            "Select .par2 file(s)",
            Gtk.FileChooserAction.OPEN,
            self.win.session_path,
        )
        dialog.set_select_multiple(True)
        flt = Gtk.FileFilter()
        flt.set_name("PAR2 files")
        flt.add_pattern("*.par2")
        dialog.add_filter(flt)

        resp = dialog.run()
        if resp == Gtk.ResponseType.OK:
            files = dialog.get_filenames()
            if files:
                self.win.session_path = os.path.dirname(files[0])
            self.par2list.add_paths(files)
        dialog.destroy()

    def _add_folder_par2(self, *_: Any) -> None:
        dialog = create_file_dialog(
            self.win,
            "Select folder",
            Gtk.FileChooserAction.SELECT_FOLDER,
            self.win.session_path,
        )
        resp = dialog.run()
        if resp == Gtk.ResponseType.OK:
            folder = dialog.get_filename()
            if folder:
                self.win.session_path = folder
                self.add_targets([folder])
        dialog.destroy()

    def add_targets(self, paths: List[str]) -> int:
        """
        Add .par2 files directly, and scan folders for the PAR2 sets they
        contain. Returns the number of sets added.
        """
        before = len(self.par2list.paths())
        for path in paths:
            if os.path.isdir(path):
                self.par2list.add_paths(find_par2_sets(path))
            elif path.lower().endswith(".par2") and os.path.isfile(path):
                key = par2_set_key_from_filename(os.path.basename(path))
                main = os.path.join(os.path.dirname(path), f"{key}.par2")
                self.par2list.add_paths([main if os.path.isfile(main) else path])
        added = len(self.par2list.paths()) - before
        if added == 0:
            self.log.append("No PAR2 sets found.\n")
        return added

    def _on_run(self, *_: Any) -> None:
        par2s = self.par2list.paths()
        if not par2s:
            self.log.append("Please add at least one .par2 file.\n")
            return

        if self.mode == "verify":
            self.set_pending_repairs([])

        self.runner.run_many(build_par2_jobs(par2s, self.mode))


# -----------------------------------------------------------------------------
# Preferences dialog
# -----------------------------------------------------------------------------

class PreferencesDialog(Gtk.Dialog):
    """
    Edit the persistent settings without hunting for config.ini.

    Deliberately a validated form rather than a raw text editor: a typo in a
    hand-edited INI file would otherwise surface as a crash on next launch.
    """

    def __init__(self, parent: "MainWindow") -> None:
        super().__init__(title="Preferences", transient_for=parent, modal=True)
        self.win = parent
        self.add_buttons(
            "Cancel", Gtk.ResponseType.CANCEL,
            "Save", Gtk.ResponseType.OK,
        )
        self.set_default_size(560, -1)

        box = self.get_content_area()
        box.set_spacing(10)
        box.set_border_width(12)

        grid = Gtk.Grid(column_spacing=10, row_spacing=10)
        grid.set_hexpand(True)

        # Default folder
        lbl_path = Gtk.Label(label="Default folder")
        lbl_path.set_xalign(0)
        self.entry_path = Gtk.Entry()
        self.entry_path.set_hexpand(True)
        self.entry_path.set_text(cfg_get("default_path", DEFAULTS["default_path"]))
        btn_browse = Gtk.Button.new_with_label("Browse…")
        btn_browse.connect("clicked", self._on_browse)

        path_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        path_box.pack_start(self.entry_path, True, True, 0)
        path_box.pack_start(btn_browse, False, False, 0)

        grid.attach(lbl_path, 0, 0, 1, 1)
        grid.attach(path_box, 1, 0, 1, 1)

        # Default redundancy
        lbl_red = Gtk.Label(label="Default redundancy (%)")
        lbl_red.set_xalign(0)
        self.spin_red = Gtk.SpinButton.new_with_range(1, 100, 1)
        self.spin_red.set_value(_coerce_int(cfg_get("redundancy_percent", "10"), 10))
        grid.attach(lbl_red, 0, 1, 1, 1)
        grid.attach(self.spin_red, 1, 1, 1, 1)

        box.pack_start(grid, False, False, 0)
        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 4)

        self.chk_verbose = Gtk.CheckButton.new_with_label("Verbose logging")
        self.chk_verbose.set_active(cfg_get("verbose_logging", "0") == "1")
        self.chk_verbose.set_tooltip_text(
            "Show every line of PAR2 output, including progress lines."
        )

        self.chk_auto_repair = Gtk.CheckButton.new_with_label(
            "Start repairing immediately when items are sent to the Repair tab"
        )
        self.chk_auto_repair.set_active(cfg_get("auto_repair_after_send", "0") == "1")
        self.chk_auto_repair.set_tooltip_text(
            "After a verify run, 'Send repairable items to Repair' will begin\n"
            "the repair straight away instead of waiting for you to click Repair."
        )

        self.chk_backups = Gtk.CheckButton.new_with_label(
            "Remove the corrupt original after a successful repair"
        )
        self.chk_backups.set_active(cfg_get("remove_backups_after_repair", "0") == "1")
        self.chk_backups.set_tooltip_text(
            "When par2 repairs a damaged file it renames the original to\n"
            "'<name>.1' and leaves it behind — the pre-repair, corrupt copy.\n"
            "This clears it away once the repair has succeeded.\n\n"
            "Only originals from the repair just performed are touched.\n"
            "Your .par2 recovery files are never affected."
        )
        self.chk_backups.connect("toggled", self._on_backups_toggled)

        # How to dispose of the corrupt original: bin (recoverable) or delete.
        disposal = cfg_get("backup_disposal", "trash")
        self.rb_trash = Gtk.RadioButton.new_with_label_from_widget(
            None, "Send it to the rubbish bin (recoverable)"
        )
        self.rb_delete = Gtk.RadioButton.new_with_label_from_widget(
            self.rb_trash, "Delete it permanently"
        )
        self.rb_trash.set_active(disposal != "delete")
        self.rb_delete.set_active(disposal == "delete")

        disposal_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        disposal_box.set_margin_start(24)
        disposal_box.pack_start(self.rb_trash, False, False, 0)
        disposal_box.pack_start(self.rb_delete, False, False, 0)

        self.chk_recursive = Gtk.CheckButton.new_with_label(
            "Include subfolders when adding folders"
        )
        self.chk_recursive.set_active(cfg_get("recursive_add", "1") == "1")
        self.chk_recursive.set_tooltip_text(
            "When on, adding a folder (or right-clicking one) picks up the\n"
            "files in all its subfolders too, creating one parity set per\n"
            "folder. Harmless for a single album; needed for a root folder."
        )

        self.chk_verify_after = Gtk.CheckButton.new_with_label(
            "Verify each parity set after creating it"
        )
        self.chk_verify_after.set_active(cfg_get("verify_after_create", "0") == "1")
        self.chk_verify_after.set_tooltip_text(
            "Runs a verify straight after a successful create, as a check\n"
            "that the new set reads back correctly. Roughly doubles the time."
        )

        box.pack_start(self.chk_verbose, False, False, 0)
        box.pack_start(self.chk_recursive, False, False, 0)
        box.pack_start(self.chk_verify_after, False, False, 0)
        box.pack_start(self.chk_auto_repair, False, False, 0)
        box.pack_start(self.chk_backups, False, False, 0)
        box.pack_start(disposal_box, False, False, 0)

        self._disposal_box = disposal_box
        self._on_backups_toggled()

        # --- File manager integration (acts immediately, not on Save)
        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 4)

        fm_title = Gtk.Label()
        fm_title.set_markup("<b>File manager right-click menu</b>")
        fm_title.set_xalign(0)

        fm_desc = Gtk.Label(
            label="Adds \u201cCreate PAR2 parity set\u201d and \u201cVerify PAR2 sets\u201d "
            "to the right-click menu of each file manager found below."
        )
        fm_desc.set_xalign(0)
        fm_desc.set_line_wrap(True)

        # One line per supported file manager found on this system.
        self.lbl_fm_list = Gtk.Label()
        self.lbl_fm_list.set_xalign(0)
        self.lbl_fm_list.set_margin_start(12)

        self.btn_fm = Gtk.Button.new_with_label("Add / update")
        self.btn_fm.set_tooltip_text(
            "Add the entries to every file manager listed. Run it again after\n"
            "installing another file manager or moving Par2Guard's folder."
        )
        self.btn_fm.connect("clicked", self._on_fm_add)
        self.btn_fm_remove = Gtk.Button.new_with_label("Remove")
        self.btn_fm_remove.set_tooltip_text("Remove Par2Guard's entries from every file manager.")
        self.btn_fm_remove.connect("clicked", self._on_fm_remove)
        self.lbl_fm = Gtk.Label()
        self.lbl_fm.set_xalign(0)
        self.lbl_fm.set_line_wrap(True)
        self.lbl_fm.set_max_width_chars(60)

        fm_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        fm_row.pack_start(self.btn_fm, False, False, 0)
        fm_row.pack_start(self.btn_fm_remove, False, False, 0)
        fm_row.pack_start(self.lbl_fm, True, True, 0)

        box.pack_start(fm_title, False, False, 0)
        box.pack_start(fm_desc, False, False, 0)
        box.pack_start(self.lbl_fm_list, False, False, 0)
        box.pack_start(fm_row, False, False, 0)
        self._refresh_fm_section()

        note = Gtk.Label()
        note.set_markup(
            "<small>Block size and redundancy mode are set on the Create tab "
            "and are remembered automatically.\n"
            f"Settings are stored in <tt>{GLib.markup_escape_text(str(CONFIG_FILE))}</tt></small>"
        )
        note.set_xalign(0)
        note.set_line_wrap(True)
        note.set_margin_top(8)
        box.pack_start(note, False, False, 0)

        self.show_all()

    def _refresh_fm_section(self) -> None:
        found = detected_file_managers()
        self.btn_fm_remove.set_sensitive(any(fm.installed() for fm in FILE_MANAGERS))
        if not found:
            self.lbl_fm_list.set_text("No supported file manager was found.")
            self.btn_fm.set_sensitive(False)
            return

        lines = []
        for fm in found:
            state = "added" if fm.installed() else "not added"
            lines.append(f"\u2022 {fm.name}: {state}")
        self.lbl_fm_list.set_text("\n".join(lines))
        self.btn_fm.set_sensitive(True)

    def _on_fm_add(self, *_: Any) -> None:
        self._show_fm_result(*install_file_manager_actions())

    def _on_fm_remove(self, *_: Any) -> None:
        self._show_fm_result(*uninstall_file_manager_actions())

    def _show_fm_result(self, ok: bool, msg: str) -> None:
        self.lbl_fm.set_text(msg)
        self.win.log.append(msg + "\n")
        self._refresh_fm_section()

    def _on_backups_toggled(self, *_: Any) -> None:
        """Enable the disposal-method choice only when removal is enabled."""
        self._disposal_box.set_sensitive(self.chk_backups.get_active())

    def _on_browse(self, *_: Any) -> None:
        dialog = create_file_dialog(
            self, "Select default folder", Gtk.FileChooserAction.SELECT_FOLDER,
            self.entry_path.get_text().strip() or str(Path.home()),
        )
        if dialog.run() == Gtk.ResponseType.OK:
            folder = dialog.get_filename()
            if folder:
                self.entry_path.set_text(folder)
        dialog.destroy()

    def save(self) -> None:
        """Persist the settings and push them into the running UI."""
        path = self.entry_path.get_text().strip()
        if path and os.path.isdir(path):
            cfg_set("default_path", path)

        cfg_set("redundancy_percent", str(int(self.spin_red.get_value())))
        cfg_set("verbose_logging", "1" if self.chk_verbose.get_active() else "0")
        cfg_set(
            "auto_repair_after_send",
            "1" if self.chk_auto_repair.get_active() else "0",
        )
        cfg_set(
            "remove_backups_after_repair",
            "1" if self.chk_backups.get_active() else "0",
        )
        cfg_set(
            "backup_disposal",
            "delete" if self.rb_delete.get_active() else "trash",
        )
        cfg_set("recursive_add", "1" if self.chk_recursive.get_active() else "0")
        cfg_set(
            "verify_after_create",
            "1" if self.chk_verify_after.get_active() else "0",
        )

        # Keep the live widgets in step with what was just saved.
        self.win.apply_preferences(
            verbose=self.chk_verbose.get_active(),
            redundancy=int(self.spin_red.get_value()),
        )


# -----------------------------------------------------------------------------
# Main application window
# -----------------------------------------------------------------------------

class MainWindow(Gtk.Window):
    """Main application window (tabs + log pane + footer status)."""

    def __init__(self, app: Optional[Gtk.Application] = None) -> None:
        super().__init__(title=APP_TITLE)
        if app is not None:
            self.set_application(app)
        self.set_default_size(1160, 700)

        # Requests from the command line / file manager, run one at a time.
        self._pending: List[Tuple[str, List[str]]] = []

        if ICON_FILE.exists():
            try:
                self.set_icon_from_file(str(ICON_FILE))
            except Exception:
                pass

        # Session path: starts from config default, updates while app is open.
        self.session_path = cfg_get("default_path", DEFAULTS["default_path"])
        if not (self.session_path and os.path.isdir(self.session_path)):
            self.session_path = str(Path.home())

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.set_border_width(10)
        self.add(outer)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        outer.pack_start(paned, True, True, 0)

        self.log = LogPane()

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        self.spinner = Gtk.Spinner()
        self.spinner.set_no_show_all(True)
        self.spinner.set_tooltip_text("Operation in progress")
        self.spinner.set_margin_end(6)
        self.spinner.set_size_request(16, 16)

        self.status = Gtk.Label(label="Ready")
        self.status.set_xalign(0)

        # Real progress, parsed from par2's own percentage output. Without
        # this the only feedback during a long repair is the spinner.
        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_no_show_all(True)
        self.progress.set_size_request(200, -1)
        self.progress.set_valign(Gtk.Align.CENTER)

        footer.pack_start(self.spinner, False, False, 0)
        footer.pack_start(self.status, True, True, 0)
        footer.pack_start(self.progress, False, False, 0)

        # Mirror of the Verbose checkbox. The worker thread reads this plain
        # bool rather than touching the GTK widget, which is not thread-safe.
        self._verbose = cfg_get("verbose_logging", "0") == "1"

        self.chk_verbose = Gtk.CheckButton.new_with_label("Verbose")
        self.chk_verbose.set_active(self._verbose)
        self.chk_verbose.set_tooltip_text(
            "Show detailed PAR2 output (progress lines, etc.).\n"
            "Disable for cleaner logs."
        )
        self.chk_verbose.connect("toggled", self._on_toggle_verbose)

        self.btn_cancel = Gtk.Button.new_with_label("Cancel")
        self.btn_cancel.set_sensitive(False)
        self.btn_cancel.set_tooltip_text(
            "Cancel the current operation and clear remaining queued items."
        )
        self.btn_cancel.connect("clicked", self._on_cancel)

        self.btn_about = Gtk.Button.new_with_label("About")
        self.btn_about.set_tooltip_text("About Par2Guard.")
        self.btn_about.connect("clicked", self._on_about)

        self.btn_prefs = Gtk.Button.new_with_label("Preferences…")
        self.btn_prefs.set_tooltip_text("Edit Par2Guard's saved settings.")
        self.btn_prefs.connect("clicked", self._on_preferences)

        footer.pack_end(self.btn_about, False, False, 0)
        footer.pack_end(self.btn_prefs, False, False, 0)
        footer.pack_end(self.btn_cancel, False, False, 0)
        footer.pack_end(self.chk_verbose, False, False, 0)
        outer.pack_end(footer, False, False, 0)

        def is_verbose() -> bool:
            return self._verbose

        def remove_backups() -> bool:
            return cfg_get("remove_backups_after_repair", "0") == "1"

        def trash_backups() -> bool:
            return cfg_get("backup_disposal", "trash") != "delete"

        def after_batch(mode: str, results: Dict[str, List[Result]]) -> List[Job]:
            # Runs on the worker thread: reads config only, no GTK.
            if mode != "create" or cfg_get("verify_after_create", "0") != "1":
                return []
            refs = [
                r.ref for r in results.get("create_ok", [])
                if r.ref and os.path.isfile(r.ref)
            ]
            return build_par2_jobs(refs, "verify")

        self.runner = Runner(
            on_text=self.log.append,
            on_state=self._on_state,
            on_done_msg=self._on_done_msg,
            is_verbose=is_verbose,
            on_batch_done=self._on_batch_done,
            on_progress=self._on_progress,
            remove_backups=remove_backups,
            trash_backups=trash_backups,
            after_batch=after_batch,
        )

        self.nb = Gtk.Notebook()
        self.nb.set_scrollable(True)

        self.tab_create = CreateTab(self, self.runner, self.log)
        self.tab_verify = VerifyRepairTab(self, self.runner, self.log, "verify")
        self.tab_repair = VerifyRepairTab(self, self.runner, self.log, "repair")

        self.nb.append_page(self.tab_create, Gtk.Label(label="Create"))
        self.nb.append_page(self.tab_verify, Gtk.Label(label="Verify"))
        self.nb.append_page(self.tab_repair, Gtk.Label(label="Repair"))

        paned.pack1(self.nb, resize=True, shrink=False)
        paned.pack2(self.log, resize=True, shrink=False)
        paned.set_position(620)

        if which(PAR2_BIN) is None:
            self.log.append("WARNING: 'par2' not found in PATH. Install it: sudo apt install par2\n")

        self.connect("delete-event", self._on_close)

    def send_to_repair(self, par2_paths: List[str]) -> None:
        """Copy verify results into the Repair tab and switch to it."""
        self.tab_repair.par2list.add_paths(par2_paths)
        self.nb.set_current_page(2)
        self.log.append(
            f"\nAdded {_plural(len(par2_paths), 'item')} to the Repair tab.\n"
        )

        if cfg_get("auto_repair_after_send", "0") == "1" and not self.runner.is_running():
            self.log.append("Auto-repair is enabled — starting repair.\n")
            self.tab_repair._on_run()

    def apply_preferences(self, verbose: bool, redundancy: int) -> None:
        """Push freshly-saved preferences into the live widgets."""
        self._verbose = verbose
        self.chk_verbose.set_active(verbose)
        self.tab_create.redundancy.set_value(redundancy)

    def queue_request(self, action: str, paths: List[str]) -> None:
        """Accept a create/verify request from the command line or Nemo."""
        self._pending.append((action, paths))
        # Busy if a job is running, or an earlier request is still waiting to
        # start (two right-clicks in quick succession).
        if self.runner.is_busy() or len(self._pending) > 1:
            what = "Create" if action == "create" else "Verify"
            self.log.append(
                f"\n{what} request for {_plural(len(paths), 'item')} queued — "
                "it will start when the current job finishes.\n"
            )
            return
        GLib.idle_add(self._process_pending)

    def _process_pending(self) -> bool:
        """Start the next queued request, if nothing is running."""
        if not self._pending or self.runner.is_busy():
            return False

        action, paths = self._pending.pop(0)
        if action == "create":
            folders = [p for p in paths if os.path.isdir(p)]
            skipped = len(paths) - len(folders)
            if skipped:
                self.log.append(f"Ignored {_plural(skipped, 'item')} that are not folders.\n")
            self.nb.set_current_page(0)
            self.tab_create.reset()
            if folders and self.tab_create.add_folders(folders):
                self.tab_create._on_create()
        elif action == "verify":
            self.nb.set_current_page(1)
            self.tab_verify.par2list.store.clear()
            if self.tab_verify.add_targets(paths):
                self.tab_verify._on_run()

        # Nothing started (no files found, or the overwrite prompt was
        # declined): move on to the next request rather than stalling.
        if self._pending and not self.runner.is_busy():
            GLib.idle_add(self._process_pending)
        return False

    def _on_preferences(self, *_: Any) -> None:
        dialog = PreferencesDialog(self)
        if dialog.run() == Gtk.ResponseType.OK:
            dialog.save()
            self.log.append("Preferences saved.\n")
        dialog.destroy()

    def _on_progress(self, phase: str, fraction: float) -> bool:
        """Update the footer progress bar from par2's own percentages."""
        label = PHASE_LABELS.get(phase, phase)
        self.progress.set_fraction(fraction)
        self.progress.set_text(f"{label} {fraction * 100:.0f}%")
        self.progress.show()
        return False

    def _on_batch_done(self, mode: str, results: Dict[str, List[Result]]) -> bool:
        """Enable the Verify → Repair hand-off when there is something to repair."""
        if mode == "verify":
            refs = [r.ref for r in results.get("verify_need_repair", []) if r.ref]
            self.tab_verify.set_pending_repairs(refs)
        return False

    def _on_state(self, state: Any) -> bool:
        """
        Update footer status/spinner.

        - If `state` is a string: show it and set busy.
        - If `state` is False: clear busy status and reset overwrite flag.
        """
        if isinstance(state, str):
            self.status.set_text(state)
            self.spinner.show()
            self.spinner.start()
            # A new job starts at zero rather than inheriting the last one's bar.
            self.progress.set_fraction(0.0)
            self.progress.set_text("Starting…")
            self.progress.show()
            self.set_busy(True)
            return False

        running = state is not False

        if not running:
            self.spinner.stop()
            self.spinner.hide()
            self.progress.hide()
            self.progress.set_fraction(0.0)
            self.status.set_text("Ready")
            self.set_busy(False)

            # Reset overwrite flag after any create batch finishes.
            self.tab_create._overwrite_confirmed = False

            if self._pending:
                GLib.idle_add(self._process_pending)

        return False

    def _on_done_msg(self, msg: str) -> bool:
        """
        Append a completion message to the log.

        Adds an extra blank line after successful create messages to separate items.
        """
        if msg.strip() == "Parity files created successfully.":
            self.log.append(f"\n{msg}\n\n")
        else:
            self.log.append(f"\n{msg}\n")

        # Keep the footer readable: a per-file breakdown belongs in the log,
        # so show only the headline of a multi-line message.
        headline = msg.strip().splitlines()
        self.status.set_text(headline[0] if headline else "Ready")

        return False

    def _on_cancel(self, *_: Any) -> None:
        self.runner.cancel()
        self.status.set_text("Cancelling…")
        self.btn_cancel.set_sensitive(False)

    def _on_toggle_verbose(self, *_: Any) -> None:
        self._verbose = self.chk_verbose.get_active()
        cfg_set("verbose_logging", "1" if self._verbose else "0")

    def _on_about(self, *_: Any) -> None:
        d = Gtk.MessageDialog(
            transient_for=self,
            flags=0,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK,
            text="Par2Guard",
        )
        d.format_secondary_text(
            f"Version {APP_VERSION}\n\n"
            "A GUI for creating, verifying and repairing PAR2 parity files.\n"
            "Uses the system 'par2' / par2cmdline tool.\n\n"
            "Inspired by the original PyPAR2 project:\n"
            "https://pypar2.fingelrest.net/\n\n"
            f"Defaults can be changed by editing:\n{CONFIG_FILE}"
        )
        d.run()
        d.destroy()

    def _on_close(self, *_: Any) -> bool:
        if self.runner.is_running():
            self.runner.cancel()
        # Under Gtk.Application the app ends when its last window closes.
        if self.get_application() is None:
            Gtk.main_quit()
        return False

    def set_busy(self, busy: bool) -> None:
        """Enable/disable UI controls while work is running."""
        # Buttons
        self.tab_create.btn_create.set_sensitive(not busy)
        self.tab_verify.btn_run.set_sensitive(not busy)
        self.tab_repair.btn_run.set_sensitive(not busy)

        if self.tab_verify.btn_send_repair is not None:
            self.tab_verify.btn_send_repair.set_sensitive(
                (not busy) and bool(self.tab_verify.pending_repairs)
            )

        # Create options
        self.tab_create.adv_expander.set_sensitive(not busy)
        self.tab_create.basic_grid.set_sensitive(not busy)

        # File lists
        self.tab_create.filelist.set_sensitive(not busy)
        self.tab_verify.par2list.set_sensitive(not busy)
        self.tab_repair.par2list.set_sensitive(not busy)

        # Cancel button
        self.btn_cancel.set_sensitive(busy)

        # Preferences would fight with a running job over the config file.
        self.btn_prefs.set_sensitive(not busy)


# -----------------------------------------------------------------------------
# Application entry point
# -----------------------------------------------------------------------------

USAGE = f"""Usage: par2guard.py [--create FOLDER...] [--verify PATH...]

  (no options)        Open {APP_TITLE}.
  --create FOLDER...  Create a parity set for each folder (subfolders included
                      if that preference is on), then verify it if that
                      preference is on.
  --verify PATH...    Verify .par2 files, or every PAR2 set found in folders.
  --version           Show the version.
  -h, --help          Show this help.

If {APP_TITLE} is already open, the request is passed to the running window.
"""


class CliError(Exception):
    pass


def parse_cli_args(args: List[str], cwd: str) -> Tuple[Optional[str], List[str]]:
    """
    Parse the command line into (action, absolute paths).

    action is "create", "verify" or None. Raises CliError for bad input.
    """
    if not args:
        return None, []

    flag, rest = args[0], args[1:]
    actions = {"--create": "create", "--verify": "verify"}
    if flag not in actions:
        raise CliError(f"Unknown option: {flag}")
    if not rest:
        raise CliError(f"{flag} needs at least one path")

    paths = []
    for a in rest:
        if a in actions:
            raise CliError("Use either --create or --verify, not both")
        path = a if os.path.isabs(a) else os.path.join(cwd, a)
        paths.append(os.path.normpath(path))
    return actions[flag], paths


class Par2GuardApp(Gtk.Application):
    """Single-instance application: later launches reuse the open window."""

    def __init__(self, flags: Gio.ApplicationFlags) -> None:
        super().__init__(application_id=APP_ID, flags=flags)
        self.window: Optional[MainWindow] = None

    def _ensure_window(self) -> MainWindow:
        if self.window is None:
            self.window = MainWindow(self)
            self.window.show_all()
        return self.window

    def do_activate(self) -> None:
        self._ensure_window().present()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        cwd = command_line.get_cwd() or os.getcwd()
        try:
            action, paths = parse_cli_args(command_line.get_arguments()[1:], cwd)
        except CliError:
            # Already reported by main() in the launching process.
            return 2

        win = self._ensure_window()
        win.present()
        if action:
            win.queue_request(action, paths)
        return 0


def main() -> None:
    args = sys.argv[1:]
    if args[:1] in (["-h"], ["--help"]):
        print(USAGE)
        return
    if args[:1] == ["--version"]:
        print(f"{APP_TITLE} {APP_VERSION}")
        return
    try:
        parse_cli_args(args, os.getcwd())
    except CliError as e:
        print(f"{APP_TITLE}: {e}\n\n{USAGE}", file=sys.stderr)
        sys.exit(2)

    flags = Gio.ApplicationFlags.HANDLES_COMMAND_LINE
    app = Par2GuardApp(flags)
    try:
        app.register(None)
    except GLib.Error:
        # No session bus (unusual on a desktop): run without single-instance.
        app = Par2GuardApp(flags | Gio.ApplicationFlags.NON_UNIQUE)

    sys.exit(app.run(sys.argv))


if __name__ == "__main__":
    main()
