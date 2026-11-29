# File upload

In-scope when an upload can be executed by the app, a converter, or a plugin loader, or can overwrite a root-run or web-executable path. Stored XSS via an uploaded HTML/SVG file is in-scope only if an admin (or a privileged browser context) will open it — see `xss-admin-takeover.md`.

## Sinks to grep

**Python:** `UploadFile`, `request.files`, `werkzeug.secure_filename` used as the only check, `save(`, `cloudinary`/`boto3` put of raw bytes, image pipelines (`PIL`, `wand`, `subprocess` to `convert`/`ffmpeg`/`gs`).

**Node/TS:** `multer`, `busboy`, `formidable`, `express-fileupload`, `fastify-multipart`, sharp/ffmpeg wrappers, direct S3/GCS put.

**Shell:** installer or panel scripts that copy an uploaded archive into `/opt`, `/usr`, or a plugin dir.

**PHP:** `$_FILES`, `move_uploaded_file`, `copy` of tmp names, `getimagesize` as a sole type check, archive extract after upload.

Also: resumable/tus endpoints, "import site", theme/plugin upload, report-template upload, rich-text attachments, preview/thumbnail workers.

## What makes it exploitable

- Type checks trust `Content-Type`, client extension, or leading magic bytes, while a later parser or the web server decides the real type.
- Files are stored under a web root or plugin/autoload directory with their original extension (`.php`, `.phtml`, `.cgi`, `.jsp`, `.html`, `.svg`, `.htaccess`).
- Filename is attacker-controlled (traversal, overwrite of `config.py` / `index.php`, Unicode/trailing-dot tricks, null byte on legacy stacks).
- Archive upload plus unsanitized extract (Zip Slip) or a writable destination owned by a higher-privilege process.
- Preview converters (ImageMagick, Ghostscript, ExifTool, office, ffmpeg) spawn shells or parse untrusted formats with known execution primitives.
- Validation is only in the browser, or AV/transform runs *after* the file is already executable in place.

## Safe localhost verification

- Map the pipeline: ingress → storage path → processors → how the file is served or loaded.
- Upload a benign uniquely named file of an allowed type and note the stored path and URL.
- Then try only enough bypass to prove the dangerous outcome: extension the server would execute, path overwrite of a lab canary, or extract-outside-root as in the path-traversal checklist.
- Do not leave a webshell behind. If you must prove server-side execution, trigger a canary write under `/tmp` and delete both the canary and the uploaded artifact.
- If the file is only stored and always served as a non-executed attachment with `X-Content-Type-Options: nosniff`, it is probably not in-scope.

## Fix pattern

- Allowlist extensions and sniffed types independently; reject on mismatch. Generate server-side names. Store outside the web root.
- Never execute uploads. Run converters in a tight sandbox if they are required; prefer stripping active content (SVG scripts, office macros).
- Serve with a fixed safe `Content-Type`, `attachment` disposition, and nosniff.
- Re-apply path containment on extract and on any later move/copy. Enforce auth on both upload and download.
