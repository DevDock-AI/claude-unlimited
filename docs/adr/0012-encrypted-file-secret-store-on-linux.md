# An encrypted file, chosen by the user, where Linux has no usable keyring

Status: accepted

## Context

The Linux secret store saves every credential with `secret-tool`. On a server,
or over SSH with no desktop session, there is often no Secret Service that can
take a write: no D-Bus session bus, no provider, or gnome-keyring unable to
create its keyring because the password prompt cannot open a display. The save
fails, and Claude Unlimited could not keep a single credential on such a
machine: not after `add-account`, not after a refresh.

## Decision

`claude-unlimited secret-store file` turns on a file store for that machine
(`secret_store/encrypted_file.py`). From then on every save goes to
`~/.claude-unlimited/secrets/<profile id>.fernet`, a Fernet token from
`cryptography` under a random key kept beside it. The directory is created
0700 and every file 0600. An account saved in the Secret Service before that is
still read from there until its next save.

Without that command nothing changes. The Secret Service is the only store,
and a save it refuses is an error that names the command.

- **Chosen, never a fallback.** Users are told their credentials live in the
  OS keystore. A locked or broken keyring on a desktop must not quietly move
  them into a file whose key sits next to it.
- **The key is the switch.** Turning the store on creates the key, nothing else
  does, and a save without a key fails. So the choice needs no second record
  that could disagree with it. It is not a Setting because an export carries
  Settings to other machines, and this is a choice about one machine.
- **A command, not a Dashboard form.** It is needed before the first account
  can be added, usually over SSH.

## What it protects against

Other users of the machine reading the files, and casual reading: no file holds
a usable credential on its own, so a search, an indexer or a pasted file gives
nothing away.

It does **not** protect against a process running as the same user, which can
read the key and decrypt every credential. Neither does a file with mode 0600,
which is what Claude Code uses for its own login on Linux. A key derived from a
passphrase would, but someone would have to type it at every daemon start, and
a server that restarts has nobody to type it.

A plain 0600 file, standard library only, was the alternative. It would break
the promise that credentials are never on disk in plain text. `cryptography` is
already a required package; this makes `encrypted_file.py` the second module to
import it, after `export_import.py`.

## Consequences

- There is no command to go back. Deleting `~/.claude-unlimited/secrets/`
  returns the machine to the Secret Service, and every credential has to be
  entered again.
- A directory that other users can open, that belongs to another user or that
  is a link is refused, not corrected, both when the store is turned on and by
  `doctor`.
- macOS and Windows have one store each, as before.
