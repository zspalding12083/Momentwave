# Security

Momentwave holds a family's most private pictures, along with where they were taken and who is in
them. This page covers what the app protects, what it doesn't, and how to run it safely.

## Threat model

- **Home network (default).** The app listens on `127.0.0.1` unless you set `MOMENTWAVE_BIND`.
  Everyone logs in, including on the computer it runs on.
- **On the internet.** Use only an HTTPS reverse proxy or a tunnel, with `MOMENTWAVE_BEHIND_PROXY=1`.
  Never forward the app's port straight to the internet.
- **People with accounts are trusted** to see the whole library. Members can browse, tag, move,
  re-date and send files to the Trash. Only admins can purge the Trash, start a rescan, run the
  "resolve all duplicates" job, or manage accounts.

## Controls

| Area | What the app does |
|---|---|
| Login | Salted password hashes (werkzeug), at least 10 characters. Wrong usernames and wrong passwords take the same time to reject. 5 failures per 5 minutes per address and per username. 60-day session cookie: HttpOnly, SameSite=Lax, and Secure when behind a proxy. |
| Sessions | Changing a password signs out every other session. Deleting an account ends its sessions. |
| CSRF | Every POST needs a same-origin `Origin` or `Referer` header. Requests with neither are refused. |
| Headers | `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`, a CSP with `frame-ancestors 'self'`, `object-src 'none'`, `base-uri 'self'` and `form-action 'self'`, and `Referrer-Policy` (`no-referrer` on share pages). |
| Files | Files are served only by numeric database id, never by a path from the request. Full files are never served once trashed or purged; thumbnails of trashed files are still shown on the Trash page. |
| SQL | Every user value is a bound parameter. F-strings only insert constants and placeholder lists. |
| Commands | exiftool and ffmpeg run as argument lists, never through a shell. File paths are absolute library paths, and argfiles skip names with line breaks or a leading `-`. |
| Templates | Jinja autoescaping everywhere, with no `|safe`. The JavaScript only inserts static or escaped HTML. |
| Share links | Each link is a random 128-bit token for one file. It serves a cached copy with GPS, face-region names, serial numbers and owner tags stripped (exiftool `-all=` for photos, ffmpeg `-map_metadata -1` for videos), and it is checked after stripping. If the copy can't be cleaned, nothing is served. Links expire after the time picked when sharing (1 day, 1 week, 30 days by default, or never). An expired or stopped link never works again; sharing again makes a new token. |
| Secrets | The session key is generated on first run into `<library>/.web_secret_key` (mode 0600). Nothing secret lives in the code. |

## Known limits

- The CSP still allows inline scripts, because the templates use them.
- Login throttling is kept in memory and resets when the app restarts.
- Anyone with an account sees everything. There are no per-album permissions.

## Reporting a problem

Please open a GitHub issue that says *security* without giving details, or contact the maintainer
through GitHub, and we'll arrange a private channel.
