# Security

Claude Unlimited is a local daemon holding real provider credentials (Anthropic, OpenAI, xAI, Google) on your own machine. This document explains its security model and how to report a problem.

## Threat model

Claude Unlimited defends against:

- **A malicious website in your browser.** The daemon binds to `127.0.0.1` only and validates the `Host` header on every request (blocking DNS-rebinding), so a page open in another tab can't reach the Dashboard's API. State-changing requests additionally require a per-run CSRF token that only same-origin JavaScript can obtain.
- **Another process on your machine reading credentials off disk.** Credentials are not kept on disk in plain text — they're stored in the OS's native secret store (macOS Keychain, Linux Secret Service, Windows DPAPI) and never appear in `config.json`, logs, or any API response. The one exception is brief: `codex login`, `grok login` and, off macOS, `claude auth login` write a plaintext token file into the account's isolated login directory, which is deleted as soon as its contents are imported into the secret store. On Linux you can choose a weaker store, see [the encrypted file store](#the-encrypted-file-store-linux-by-choice) below.
- **XSS via a crafted Profile name, project name, or model string.** Every piece of user- or upstream-controlled text is HTML-escaped before being rendered in the Dashboard.

Claude Unlimited does **not** defend against:

- **Someone with your OS user account already logged in.** Filesystem-level access to `~/.claude-unlimited` and your OS's secret store is the same trust boundary every local credential manager (browser password store, `gh` CLI, `git credential` helpers) relies on. If your machine is compromised at that level, this project's security model doesn't add protection beyond what those already assume.
- **Other user accounts on the same computer, by default.** Binding to `127.0.0.1` keeps other machines out, not other users of this one. Any of them can open the dashboard, read its CSRF token and the local placeholder token, use the pool and change its settings. To shut them out, turn on **Only my user account**, see [below](#only-my-user-account-off-by-default).
- **A malicious or compromised upstream gateway you've configured as an API/gateway Profile.** You're choosing what to point a Profile's `base_url` at; the daemon substitutes credentials into whatever you configured. An API Profile may also use plain `http://` to any address you enter; that traffic, including the key, is unencrypted.

## Only my user account (off by default)

With this setting (Settings → Daemon → Access, `only_my_user` in `config.json`) the daemon looks up which OS user owns the other end of each connection before it reads a byte of the request. Anyone else gets a 403, on every route, `/health` included.

- **How it is looked up:** on Linux in `/proc/net/tcp` and `/proc/net/tcp6`; on macOS by listing the sockets of your own processes (libproc). A connection whose user cannot be determined is refused.
- **root** can connect on Linux. On macOS it is refused, because the daemon cannot see root's sockets. Either way root can read and change everything the daemon has, so this is no protection against root.
- **It does not protect against** a process running as you, or a program of yours that passes connections on for others, such as an SSH tunnel or a proxy.
- **Windows** has no such lookup here: the switch is disabled, and setting the field by hand makes the daemon refuse everyone.
- **Turning it on** is refused over a connection it would shut out. **Turning it off** needs a connection that is allowed, or an edit of `config.json`, which only you and root can write; no restart is needed.

## The encrypted file store (Linux, by choice)

A Linux machine with no desktop keyring, such as a server, has no Secret Service to save a credential in. There you can run `claude-unlimited secret-store file` once, and that machine keeps its credentials in `~/.claude-unlimited/secrets/` instead: encrypted with Fernet, in a directory created `0700` with every file created `0600`. The key is stored in the same directory.

- **It protects against** other users of the machine reading your files, and casual reading: a search, an indexer or a pasted file never shows a usable credential.
- **It does not protect against** a process running as you. It can read the key as well as the file, and with both it has every credential.

It is never turned on for you. A keyring that is locked or broken makes a save fail with an error, and nothing is written to a file. `claude-unlimited doctor` names the store in use. The reasons are in [`docs/adr/0012-encrypted-file-secret-store-on-linux.md`](docs/adr/0012-encrypted-file-secret-store-on-linux.md).

## What never leaves your machine

Nothing — usage stats, project attribution, the activity log, your Profile configuration — is transmitted anywhere except to the provider you configured — Anthropic, OpenAI/Codex, xAI, Google, or your own gateway — as part of the API requests you're already making. There is no telemetry, no analytics, and no phone-home beyond polling GitHub's public Releases API to compare version numbers. Five kinds of request go out that you didn't directly trigger, and no others: the once-a-day version check against GitHub's public API; refreshing an OAuth account's access token shortly before it expires (throttled per account, backing off to hours when it keeps failing), which sends that account's own refresh token to the provider it already belongs to and nothing else; and, while you're active, reading each subscription account's usage from the provider's read-only usage endpoint (for Grok, its billing read) every 5–10 minutes, pausing after 30 minutes idle; and, for a Claude account whose plan is still unknown, one read-only account-profile lookup (the same one used when adding the account) at most once a day, only while you're active; and, only for an API Profile you gave a health check URL, a plain GET to that URL every 30 seconds while you're active. That URL must be on the same host as the Profile's `base_url`; the request carries no credential, redirects are not followed, it is given up after 5 seconds, and the response body is neither stored nor shown.

## Hardening in place

- Strict `Content-Security-Policy` (`default-src 'self'`, no inline scripts, `object-src 'none'`, `frame-ancestors 'none'`, and more — see `daemon.py`'s `_security_headers()`).
- CSRF tokens generated with `secrets.token_urlsafe(32)`, compared with `secrets.compare_digest` (constant-time).
- The local placeholder token `claude` authenticates with is compared the same way, and is never sent to a provider.
- Export bundles containing credentials are always passphrase-encrypted (Fernet, PBKDF2-HMAC-SHA256 at 600,000 iterations — the OWASP 2023 floor — with a fresh random salt per export).
- Request logging is disabled by default in the HTTP handler specifically so a path, header, or query string containing something sensitive is never written to a log file.

## Reporting a vulnerability

If you find a security issue, please **do not open a public GitHub issue**. Instead, use GitHub's private vulnerability reporting: go to the repository's **Security** tab → **Report a vulnerability**. You should get an acknowledgment within a few days.

Please include:
- A description of the issue and its potential impact
- Steps to reproduce (a minimal example is ideal)
- The version/commit you tested against

## Platform-specific notes

The macOS backend (Keychain, `launchd`) is verified against real hardware. The Linux (`secret-tool`, `systemd --user`) and Windows (DPAPI, Task Scheduler) backends are real, unit-tested code that has not yet been run against real Linux/Windows hardware — see [`docs/adr/0005-windows-linux-backends-unverified-first-cut.md`](docs/adr/0005-windows-linux-backends-unverified-first-cut.md). If you find a security-relevant issue specific to those platforms, it's especially valuable to report.
