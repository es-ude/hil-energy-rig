# rig-remote

Use the energy-rig queue from your own Linux or macOS machine: upload a bundle,
wait for the measurement, check it and fetch the results — one command.

`rig-remote` wraps the manual workflow of `deploy/INSTALL.md` (`rsync` into your
staging directory, `ssh … rigctl submit`, `rsync` the results back). The
workstation's address lives in an env file that you never commit, and the script
never prints it: not in progress messages, not in errors (ssh's and rsync's error
text is shown with the address replaced by `<rig-host>`).

What that does **not** cover: if `RIG_HOST` is an alias from your `~/.ssh/config`,
ssh may print the alias's real hostname or IP in its errors, which the script
cannot know to hide. And anyone with an account on the workstation knows its
address anyway — this is about keeping it out of git, logs and screenshots, not
about secrecy. Very short addresses or aliases (one or two characters) make
redaction garble unrelated words in messages; use a longer alias.

Also not covered: ssh's own interactive prompts (the password prompt and the
first-connection host-key confirmation) are written by ssh directly to the
terminal and show the address; the script cannot capture them. Use an SSH key,
and accept the host key once (for example with `rig-remote doctor`) before taking
screenshots or recordings.

## Prerequisites

- An SSH account on the rig workstation. A rig admin creates it and your staging
  directory with `deploy/add-rig-user.sh <login>`.
- Network access to the workstation: the uni network or the VPN.
- `ssh` and `rsync` — preinstalled on macOS and on most Linux distributions.
- Recommended: an SSH key (`ssh-copy-id` it once), so you are not asked for a
  password. With a password, `rig-remote` keeps one connection open per command,
  so `wait` and `run` ask only once.

## Setup

1. Copy the env-file template to your user config:

   ```sh
   mkdir -p ~/.config/odt-rig
   cp client/rig.env.example ~/.config/odt-rig/rig.env
   ```

2. Fill in the two required values (ask a rig admin for the address):

   ```sh
   RIG_HOST=<ip-or-hostname-or-ssh-alias>
   RIG_USER=<your-login-on-the-workstation>
   ```

   `RIG_USER` is the login `rig-remote` passes to ssh (`-l`), so it overrides a
   `User` set in an `~/.ssh/config` alias. It must be your workstation login:
   rigctl names the submitter after the remote login.

3. Check the setup:

   ```sh
   client/rig-remote doctor
   ```

   The `ssh` and `staging` lines must say `ok`, and `rigctl` must show the
   installed version. Optional: put it on your PATH,
   `ln -s "$PWD/client/rig-remote" ~/.local/bin/rig-remote`.

### Where the env file is looked up

First match wins:

1. `-e ENVFILE` on the command line
2. `$RIG_ENV_FILE`
3. `./rig.env` in the current directory
4. `${XDG_CONFIG_HOME:-~/.config}/odt-rig/rig.env`

A file named with `-e` or `$RIG_ENV_FILE` must exist — it never silently falls
back to the others. `RIG_*` variables in your shell do not override the file.

### Env-file format

`KEY=VALUE`, one per line; blank lines and lines starting with `#` are ignored.
The file is read, never executed: values are taken literally (`$HOME` stays
`$HOME`, only a leading `~/` in `RIG_SSH_KEY` is expanded). A value may be
wrapped in `'…'` or `"…"`, and must be if it contains spaces. Comments must be
on their own line: `RIG_HOST=10.0.0.5  # ws` is an error, on purpose. Unknown
keys (typos) and duplicate keys are errors too.

| Key | Required | Default | Meaning |
|---|---|---|---|
| `RIG_HOST` | yes | — | IP, hostname or `~/.ssh/config` alias of the workstation |
| `RIG_USER` | yes | — | your login there, passed to ssh as `-l` (overrides an alias's `User`); also your staging directory name |
| `RIG_SSH_PORT` | no | ssh's / your alias's | SSH port |
| `RIG_SSH_KEY` | no | ssh's default / agent | private key file |
| `RIG_RIGCTL` | no | `/opt/odt-energy-rig/.venv/bin/rigctl` | rigctl on the workstation |
| `RIG_SPOOL` | no | `/srv/rig/spool` | spool root on the workstation |

## Typical workflow

Build your bundle (a directory with `manifest.toml` and the `.elf`, see
`INTERFACE-419.md`), then:

```sh
rig-remote run path/to/my_bundle
```

This uploads, queues, waits until the rig is done, runs `rigctl check` and copies
the results to `./results/<job-id>/`. Progress goes to stderr; the last line on
stdout is the results directory.

The same in single steps — useful for long queues, scripts, or several jobs:

```sh
job=$(rig-remote submit path/to/my_bundle)   # prints only the job id
rig-remote status "$job"
rig-remote wait "$job"                       # Ctrl-C is safe: the job keeps running
rig-remote check "$job"
rig-remote fetch "$job"                      # -> ./results/<job-id>/
```

## Commands

Global option: `-e ENVFILE` (before the command).

| Command | What it does | Exit code |
|---|---|---|
| `doctor` | env file, ssh connection, rigctl, staging directory | 0 all ok, 1 otherwise |
| `submit <bundle-dir>` | upload into `staging/<user>/<name>-<timestamp>/`, queue it, print the job id | 0; rigctl's code if refused; 1 unreachable |
| `status <job>` | `rigctl status` | rigctl's |
| `check <job>` | `rigctl check`: plausibility verdict for a done job | rigctl's |
| `cancel <job> [--force]` | `rigctl cancel` | rigctl's |
| `list [--limit N]` | `rigctl list` | rigctl's |
| `wait <job> [--timeout S] [--interval S]` | poll until done; default every 10 s, no timeout | 0 done; 1 failed, timeout, unreachable |
| `fetch <job> [dest]` | copy `results/` of a done job (default `./results/<job>/`); for a failed job everything that exists, incl. `error.txt` | 0 copied; 1 not finished or failed copy |
| `run <bundle-dir> [--interval S]` | submit, wait, check, fetch | 0 all ok; 1 job/check failed or unreachable; 2 refused |
| `help` | usage | 0 |

Exit code 2 means a bad env file or bad usage, or rigctl refused a bundle
(`submit`, `run`); the pass-through commands return rigctl's code unchanged, which
can also be 2 (for example an unknown job in `check`). When the workstation is
unreachable, every command exits 1 (never ssh's 255).

`wait` survives short connection drops: up to three failed polls in a row are
retried, the fourth ends `wait` with a hint how to resume. The job itself keeps
running on the rig in every case.

## Troubleshooting

**`hint: cannot reach the workstation`** — not on the uni network / VPN, wrong
`RIG_HOST`, or a non-default SSH port (`RIG_SSH_PORT`). The connect timeout is 10 s.

**`hint: ssh login refused`** — `RIG_USER` is not your workstation login, or the
key is not authorized there. Test by hand: `ssh <user>@<host> true`.

**`hint: unknown host key`** — connect once by hand with `ssh` and accept the key.

**`submit refused: …`** — rigctl rejected the bundle: the manifest does not match
`INTERFACE-419.md` or names a DUT no rig has. The upload stays in your staging
directory; it is harmless and reused by nothing.

**workstation unreachable right after `submit`** — if the connection drops after
`rigctl submit` has already queued the bundle, `rig-remote` reports a failure even
though the job may be queued. Check `rig-remote list` before submitting again, or
you will get a duplicate job.

**`invalid submitter name`** / **`RIG_USER … is not a valid rig submitter name`**
— logins must be lowercase, `[a-z_][a-z0-9_-]*`, at most 32 characters.

**`check FAILED for <job>`** — the measurement ran but is implausible (marker
counts, UART cross-check, energy balance, loss trend). `run` fetches the results
anyway; start with `meta.toml` and `run.log` in the results directory. See the
README section on `rigctl check` in the benchmark repo for what each check means.

**`staging: FAIL`** in `doctor` — your staging directory does not exist yet; ask
a rig admin to run `deploy/add-rig-user.sh <your-login>`.
