# Par2Guard

Par2Guard is a modern Python 3 GUI for creating, verifying, and repairing PAR2 parity files.  
It provides a user-friendly desktop interface for the standard `par2cmdline` tool, making parity operations easy and accessible.

---

![Par2Guard main window](screenshots/main_window.png)

---

## 📦 Features

Par2Guard provides:

- Create PAR2 parity files with configurable redundancy
- Verify existing PAR2 sets (single files or whole folder trees)
- Repair damaged or missing files when sufficient parity data exists
- Clean, readable logging with optional verbose output
- Clear end-of-run summaries showing:
  - items that are OK
  - items that require repair
  - items that were repaired or failed
- Automatic creation of one PAR2 set per folder when multiple folders are selected
- Automatically names PAR2 sets for multi-disc albums as “Album – disc N”
- Names the exact files that are missing, damaged, or restored — not just the folder
- Progress bar showing par2's real progress and current phase
- Send repairable items straight from Verify to Repair, optionally starting at once
- Optional removal of the corrupt original par2 leaves behind after a repair, to the rubbish bin by default
- Right-click a folder to create or verify parity sets, in Nemo, Files (Nautilus), Dolphin, Caja, PCManFM or Thunar
- Optional verify of each set straight after it is created
- GTK 3 desktop GUI with intuitive controls
- Preferences dialog for persistent settings

---

## 📋 Requirements

- Python 3.9 or newer
- GTK 3 with PyGObject
- `par2cmdline` (`par2`) installed and in your PATH

---

## 🛠 Installing Dependencies (Ubuntu / Linux Mint)

```bash
sudo apt install par2 python3-gi python3-gi-cairo gir1.2-gtk-3.0

```

---

## Installation

Par2Guard does not require installation and can be run directly from its folder.

```bash
git clone https://github.com/infidelus/par2guard.git
cd par2guard
chmod +x par2guard.py
./par2guard.py
```

On first run, a configuration file is created at `~/.config/par2guard/config.ini`.

---

## Configuration

Settings are stored at `~/.config/par2guard/config.ini` and are most easily
changed from the **Preferences…** button in the application.

If you previously ran Par2Guard 1.1.x, the old `config.ini` from the
application folder is migrated automatically the first time 1.2.0 starts.

Example:

```ini
[defaults]
default_path=/home/youruser/Music
redundancy_percent=10
verbose_logging=0
recursive_add=1
verify_after_create=0
auto_repair_after_send=0
remove_backups_after_repair=0
backup_disposal=trash
```

- `default_path` – Starting folder used when file chooser dialogs open
- `redundancy_percent` – Default redundancy percentage for PAR2 creation
- `verbose_logging` – 0 for clean output, 1 to show full PAR2 progress
- `recursive_add` – 1 to include subfolders when adding a folder, giving one
  PAR2 set per folder (needed when adding a root folder such as `Music`)
- `verify_after_create` – 1 to verify each new set straight after creating it
- `auto_repair_after_send` – 1 to begin repairing as soon as items are sent
  from the Verify tab to the Repair tab
- `remove_backups_after_repair` – 1 to remove the corrupt original par2 leaves
  behind after repairing a damaged file (it renames it to `<name>.1`). Only
  files from the repair just performed are touched; your `.par2` files never are.
- `backup_disposal` – `trash` (default) sends that corrupt original to the
  rubbish bin so it can be restored; `delete` removes it permanently

Block size and redundancy mode are set on the Create tab and remembered
automatically. The app also remembers the last opened folder during the
current session.

---

## Usage

### Creating PAR2 files

1. Open the Create tab
2. Add files or one or more folders
3. Choose redundancy or recovery block settings
4. Click Create PAR2

Each folder gets its own PAR2 set, named after the folder (or `Album - Disc 1`
for disc subfolders). The archive base name box shows the name that will be
used; type into it only to override the name for a single folder.

---

### Verifying files

1. Open the Verify tab
2. Add .par2 files or scan a folder recursively
3. Click Verify

At the end, a summary is displayed for items requiring repair.

---

### Repairing files

1. Open the Repair tab
2. Add .par2 files or scan a folder
3. Click Repair

Only the main .par2 file is required — associated .vol*.par2 files are included automatically.

---

## Right-click menu

In **Preferences…**, click **Add / update**. Par2Guard adds two entries to the
right-click menu of every supported file manager it finds:

- **Create PAR2 parity set** on folders
- **Verify PAR2 sets** on folders and `.par2` files

Both open Par2Guard and start straight away. If Par2Guard is already open, the
request goes to the open window and runs after any current job finishes.

| File manager | Desktop | Notes |
|---|---|---|
| Nemo | Cinnamon | |
| Files (Nautilus) | GNOME | Under the **Scripts** submenu |
| Dolphin | KDE Plasma | |
| Caja | MATE | Needs the `caja-actions` package |
| PCManFM / PCManFM-Qt | LXDE / LXQt | |
| Thunar | Xfce | Added alongside your own custom actions, which are kept. A backup is saved as `uca.xml.par2guard-backup` |

A file manager that was already open may need restarting before the entries
appear. The entries point at the script's current location, so click
**Add / update** again after moving the application folder or installing
another file manager. **Remove** takes them all out again.

The same actions are available from a terminal:

```bash
./par2guard.py --create ~/Music/Rumours
./par2guard.py --verify ~/Music
```

---

## Desktop Integration (Optional)

You can add Par2Guard to your desktop environment using a .desktop file. For example:

```ini
[Desktop Entry]
Version=1.1.0
Type=Application
Name=Par2Guard
Comment=Create, verify and repair PAR2 parity files
Exec=/full/path/to/par2guard.py
Icon=/full/path/to/par2guard.png
Terminal=false
Categories=Utility;FileTools;
StartupNotify=true
```

Copy the file to:

```bash
~/.local/share/applications/
```

---

## Version history

A detailed list of changes for each release can be found in
[CHANGELOG.md](CHANGELOG.md).

---

## About PAR2

PAR2 files are parity recovery files that allow reconstruction of damaged or missing data, provided sufficient recovery blocks exist. They are commonly used for backups, large media collections, and archives. Par2Guard invokes the system par2 / par2cmdline tool for all operations.

---

## Credits

Par2Guard is inspired by the original PyPAR2 project:

https://pypar2.fingelrest.net/

This project is not affiliated with PyPAR2. It exists to provide a modern Python 3 replacement with similar goals.

---

## License

Par2Guard is released under the MIT License. See the LICENSE file for details.

---

## Status

Par2Guard is considered stable for regular use.
