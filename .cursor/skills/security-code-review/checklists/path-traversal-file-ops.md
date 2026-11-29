# Path traversal and file operations

In-scope when a user-influenced path can read or write outside the intended root, especially if that write lands in a template, plugin, cron, or autoload directory the server later executes. Pure read of a non-sensitive in-app file is lower priority unless it exposes secrets or source that enables takeover.

## Sinks to grep

**Python:** `open(`, `Path(`, `os.path.join`, `os.path.abspath`/`realpath` used *after* open, `send_file`, `FileResponse`, `shutil.copy`/`move`, `zipfile`/`tarfile` extract, `tempfile` with a user suffix.

**Node/TS:** `fs.readFile`/`writeFile`/`createReadStream`, `path.join`/`resolve`, `res.sendFile`, `express.static` with a user path, `adm-zip`/`tar`/`yauzl` extract, `multer.diskStorage` filename callbacks.

**Shell:** `cp`, `mv`, `tar -C`, `unzip`, `rsync`, unquoted dest paths in install/backup scripts.

**PHP:** `include`/`require` of a variable, `file_get_contents`, `fopen`, `readfile`, `move_uploaded_file`, `ZipArchive::extractTo`.

Also: backup/restore, import/export, download, preview, plugin/theme install, log export, "open in editor" helpers.

## What makes it exploitable

- Base directory and user segment are joined, then opened, without a containment check *after* canonicalization and *before* the write or read.
- Normalization is wrong: double encoding, mixed separators, trailing dots/spaces, symlink or hardlink follow, Windows ADS / UNC, `..` after a prefix strip.
- Archive members are extracted using the name inside the archive (Zip Slip). A later UUID or manifest check does not help if the write already happened.
- A safer sibling handler exists, but a legacy route still resolves the raw path.
- The file need not be directly URL-reachable: an internal view engine, autoloader, or job may execute it.

## Safe localhost verification

- For reads: request a path that stays in-root (control) and one that should escape; prove out-of-root content from a *lab* file you created (not production secrets). `/etc/hosts` on a disposable lab is acceptable if you already have shell on that box.
- For writes: prove a uniquely named canary is created outside the dest root, then delete it.
- For archives: build a zip/tar whose member name contains `../` plus a canary filename, extract through the app, and show the canary landed outside the target directory.
- Record the exact join, normalize, and open lines. If you cannot show a write or read, leave an open proof gap — do not invent impact.

## Fix pattern

- Resolve the final path (`realpath` / `path.resolve`), then require it stays under a root that is itself not symlink-attacker-controlled. Check *before* any write.
- For archives: validate each entry's destination the same way; refuse symlinks and hardlinks unless you have a dedicated safe policy.
- Generate stored filenames yourself (random id + allowlisted extension). Never use the client filename as a path segment.
- Do not execute or include user-supplied paths. Serve downloads from a dedicated store with `Content-Disposition: attachment` and a fixed content type.
