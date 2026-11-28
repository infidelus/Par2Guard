# Changelog

All notable changes to Par2Guard are documented in this file.

## [1.4.0]

### Added
- **Right-click entries for every common Linux file manager**, not just Nemo:
  Files (Nautilus), Dolphin, Caja, PCManFM/PCManFM-Qt and Thunar. Preferences
  lists the file managers found on the system and which ones have the entries.
- Separate **Add / update** and **Remove** buttons. Add / update can be run
  again after installing another file manager or moving the application folder.
- On Dolphin, Caja, PCManFM and Thunar, **Verify PAR2 sets** also appears on
  `.par2` files, as it already did on Nemo.

### Fixed
- Long lines in the log, such as the right-click setup messages or long file
  paths, now wrap to the width of the log pane instead of running off the edge.

### Notes
- Thunar keeps all right-click actions in one file, `~/.config/Thunar/uca.xml`.
  Par2Guard adds its entries alongside the user's own, saves a backup as
  `uca.xml.par2guard-backup`, and removes only its own entries.
- In Files (Nautilus) the entries appear under the **Scripts** submenu, which is
  the only place Nautilus allows them without a compiled extension.
- Caja needs the `caja-actions` package for the entries to appear.

---

## [1.3.0]

### Added
- **Right-click integration for Nemo.** Preferences can add "Create PAR2 parity
  set" (folders) and "Verify PAR2 sets" (folders and `.par2` files) to the file
  manager's context menu. Both open Par2Guard and start immediately.
- Command-line options `--create FOLDER...` and `--verify PATH...`, which the
  right-click actions use.
- Par2Guard is now single-instance: a second launch passes its folders to the
  open window, where they run after any job already in progress.
- Optional verify of each parity set straight after it is created.
- Optional removal of the corrupt original par2 leaves behind after a repair
  (`<name>.1`). It goes to the **rubbish bin** by default, so it can be
  restored; permanent deletion is an explicit alternative. Uses `gio trash`, so
  a file on another drive goes to that drive's own trash. Only files from the
  repair just performed are touched, and `.par2` files never are.
- A summary at the end of a multi-folder create, listing any that failed.

### Changed
- "Include subfolders when adding folders" is now a remembered setting in
  Preferences rather than a checkbox on the Create tab, and is on by default.
- The archive base name is now an optional override. Left empty, the box shows
  the name each set will get.
- Hidden files and folders (such as `.thumbnails` or `.directory`) are no
  longer included in new parity sets.

### Fixed
- **Clear did not reset the archive base name**, so the next album's set was
  given the previous album's name. Emptying the file list now clears it.
- **Adding a lone disc folder named the set "Disc 1"** instead of
  "Album - Disc 1", and adding a root folder recursively named a single album's
  set after the root folder. The folder name is no longer copied into the
  archive name box, so the per-folder naming always applies.

---

## [1.2.0]

### Added
- Verify now reports **which** files are missing or damaged, including how many
  data blocks of a damaged file survived.
- Repair now reports **which** files it restored, and how many blocks it rebuilt.
- End-of-run summaries list the affected files beneath each item, so a
  library-wide sweep names the exact track rather than only the folder.
- Progress bar in the footer showing par2's real progress and current phase
  (loading, scanning, repairing, solving, writing). Verbose mode is no longer
  needed just to see that a long repair is advancing.
- "Send repairable items to Repair" button on the Verify tab, which copies the
  items needing repair into the Repair tab. Optionally starts the repair
  immediately (see Preferences).
- Preferences dialog for editing saved settings without hunting for
  `config.ini`.
- Optional cleanup of the `<name>.1` backup files par2 leaves behind after
  repairing a damaged file. Only backups created by the repair just performed
  are removed; `.par2` recovery files are never touched.
- File lists now support selecting and removing several entries at once.
- The bundled `par2guard.svg` is used as the window icon.

### Fixed
- **Create failed for files whose names begin with a dash.** par2 misread such
  filenames as command-line options (e.g. Ed Sheeran's `- (Deluxe Edition)`).
  `--` now terminates option parsing on create, as it already did for
  verify/repair.
- **The overwrite prompt never appeared for multi-disc folders.** The check used
  the raw folder name while creation used the derived
  `Album - Disc 1` name, so existing parity went undetected and par2 then failed
  with "File already exists". Detection, deletion and creation now share one
  base-name function.
- **Delete-and-recreate could remove an unrelated PAR2 set** whose name shared a
  prefix (deleting "Abbey Road" also swept up "Abbey Road Sessions"). Set
  membership is now matched exactly.
- **Verify misreported unrepairable damage.** Outcomes are now taken from
  par2's exit codes (0 = OK, 1 = repair possible, 2 = repair not possible)
  instead of matching text. Files damaged beyond repair get their own message
  and summary section rather than a generic failure.
- Repair now distinguishes "repair attempted but failed" from "repair not
  possible".
- Failures no longer say "see log for details" while the log shows no details:
  in non-verbose mode the tail of par2's output is printed when a run fails.
- The status bar no longer flashes "Ready" between queued jobs, and the buttons
  no longer briefly re-enable mid-batch. A second batch can no longer be started
  on top of a running one.
- Cancelling a run no longer prints a misleading summary of the work not done.
- Custom block sizes were rounded to the nearest kilobyte when saved, and values
  below 1 KB silently became "Auto". Block size is now stored in bytes.
- The verbose checkbox was read from the worker thread; a plain flag is now used
  instead of touching a GTK widget off the main thread.
- Fixed a `GtkTextMark` leak in the log pane during long runs.
- Folder scans no longer merge two identically-named PAR2 sets living in
  different folders into a single entry.

### Changed
- Configuration moved from the application folder to
  `~/.config/par2guard/config.ini`, so Par2Guard can be run from a read-only
  location. An existing `config.ini` is migrated automatically on first run;
  the original file is left in place.
- Settings are written defensively: a read-only config location logs a warning
  instead of crashing at start-up.

### Notes
- par2's own `-p` ("purge") flag is deliberately not used. It deletes the entire
  `.par2` recovery set along with the backup files.

---

## [1.1.2]

### Fixed
- Verification and repair now work correctly for PAR2 sets whose filenames
  begin with special characters (e.g. Ed Sheeran's '`- (Deluxe Edition)`).
- Prevented `par2cmdline` from misinterpreting PAR2 filenames as command-line
  options during verify/repair.

### Notes
- This fixes real-world album naming edge cases such as early Ed Sheeran releases.
- PAR2 creation behaviour is unchanged.

---

## [1.1.1]

### Improved
- Create-mode log output now uses the actual PAR2 archive base name,
  including derived names such as `Album Name - disc 1`.
- Improves clarity when creating multi-disc albums.

---

## [1.1.0]

### Added
- Structured section headers and consistent docstrings throughout the codebase.
- Folder / set name shown in log output before each PAR2 operation.
- Spinner and clearer status feedback during long-running operations.
- Recursive folder inclusion option when adding folders in Create mode.

### Fixed
- Overwrite handling when creating PAR2 files across multiple folders.
- Block size normalization edge cases.
- Log spacing and readability issues.

### Changed
- Codebase reformatted to PEP8 standards for readability and maintainability.

---

## [1.0.1]

### Fixed
- Handling of non-UTF-8 filenames during verify and repair operations.

---

## [1.0.0]

### Initial release
- GUI wrapper for `par2cmdline` supporting create, verify, and repair.
- Clean default logging with optional verbose mode.
- Folder-based PAR2 set handling.

