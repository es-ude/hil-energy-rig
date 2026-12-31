# rig-remote

Use the energy-rig queue from your own Linux or macOS machine: upload a bundle,
wait for the measurement, check it and fetch the results — one command.

It needs only `ssh` and `rsync` on your machine. The workstation's address lives
in a small env file that you never commit, and `rig-remote` never prints it (see
[What is hidden](#what-is-hidden-and-what-is-not)).

## Before you start

- **An SSH account on the rig workstation.** A rig admin creates it, together
  with your staging directory, and tells you the workstation's address.
- **Network access:** the uni network or the VPN.
- **Read access to this repository** (`es-ude/hil-energy-rig`, private) — ask a
  rig admin.
- `ssh` and `rsync` — preinstalled on macOS and on most Linux distributions.
- Recommended: an SSH key on the workstation (`ssh-keygen`, then
  `ssh-copy-id <your-login>@<address>` once), so you are not asked for a password.

## Quick start

1. **Get the script:**

   ```sh
   git clone git@github.com:es-ude/hil-energy-rig.git
   cd hil-energy-rig
   mkdir -p ~/.local/bin
   ln -sfn "$PWD/client/rig-remote" ~/.local/bin/rig-remote
   ```

   `~/.local/bin` must be on your `PATH` (check with `command -v rig-remote`).
   Without the link, call it as `client/rig-remote` from the repository instead.
   If you move the clone later, re-run the `ln -sfn` line from the new place.

2. **Create your env file:**

   ```sh
   rig-remote config init
   ```

   It asks for the workstation's address and your login there (default: your
   local login) and writes `~/.config/hil-energy-rig/rig.env` (mode 600). The
   values are checked before anything is written. Non-interactively:
   `rig-remote config init --host <address> --user <login> [--port P] [--key FILE]`
   (the address then lands in your shell history). An existing file is only
   replaced with `--force`. By hand instead:

   ```sh
   mkdir -p ~/.config/hil-energy-rig
   cp client/rig.env.example ~/.config/hil-energy-rig/rig.env
   ```

   and fill in the two required values:

   ```sh
   RIG_HOST=<address-of-the-workstation>
   RIG_USER=<your-login-on-the-workstation>
   ```

   - `RIG_HOST` is the IP or hostname the admin gave you, or an alias from your
     `~/.ssh/config`. Do not use a very short alias (one or two characters, like
     `ws`): hiding it in messages would garble ordinary words that contain it.
   - `RIG_USER` must be your login on the workstation. `rig-remote` logs in with
     it (it overrides a `User` set in an ssh-config alias), and the rig names your
     jobs after it.

3. **Check the setup:**

   ```sh
   rig-remote doctor
   ```

   Expected: the `ssh` and `staging` lines say `ok`, the `rigctl` line shows the
   installed version. If not, see [Troubleshooting](#troubleshooting).

4. **Measure a bundle:**

   ```sh
   rig-remote run path/to/my_bundle
   ```

   This uploads the bundle, queues it, waits until the rig is done (progress is
   printed as the job goes `queued` → `running` → `done`), runs the plausibility
   check and copies the results to `results/<job-id>/` **in the directory you ran
   the command from**. The last line printed is that results directory.

## Making a bundle

A bundle is a directory with a `manifest.toml` and the firmware `.elf` it names.
The format and the firmware side are specified in `INTERFACE.md`:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "3f2c9e1"                # commit the elf was built from
config_id = "my_benchmark"           # must equal config= in the firmware's spec line

[rig]
dut = "rp2350"                       # rp2040 or rp2350
# rig_id = "rig-b"                   # optional: one specific board

[measurement]
max_duration_s = 120                 # mandatory: the span ends here at the latest (max 4 h)
timeout_s      = 60                  # mandatory: power, flash, boot and waiting for the start (max 3600)
# start        = "uart"              # default; "boot" measures from power-on instead
```

An rp2350 rig takes Arm and RISC-V ELFs alike: both run on the same die, and
the ELF decides which. `submit` refuses an ELF whose architecture the dut
cannot run, e.g. `elf is riscv, rp2040 runs arm only`.

How a job runs, and what your firmware has to do:

- **The firmware starts and ends the measurement.** Link `firmware/rig_marker/`,
  call `rig_init()` at boot, `rig_measure_start()` right before the work you want
  measured and `rig_measure_end()` right after it (`INTERFACE.md` §4). Without
  `rig_measure_start()` the job fails after `timeout_s` with "no measurement start
  within timeout_s"; without `rig_measure_end()` the span simply ends at
  `max_duration_s`.
- `timeout_s` counts from the start of the run on the rig: power-on, flashing
  (a few seconds), booting, and whatever your firmware does before
  `rig_measure_start()`. Leave margin.
- `max_duration_s` counts from the measurement start. A firmware that ends
  itself should still set it a bit above the expected duration.
- With `start = "boot"` the span starts at power-on after flashing, so the boot
  is measured too; the host then ignores `!rig,start` and `rig_measure_end()`
  still ends the span. Call `rig_measure_start()` anyway, before
  `rig_measure_end()`: the library sends `end` only after `start`, so without it
  the span runs to `max_duration_s`.
- Mark what you want to tell apart with the signals: `rig_signal_set(n, 1)` before
  an activity, `rig_signal_set(n, 0)` after it. `channels.csv` in the results has
  one row per `signal 0` … `signal 7` (pulse count, median duration and energy per
  pulse, totals) and a `total` row for the whole span.
- Do not print over UART during the span when its energy matters: the
  transmission costs current.

Old manifests (`repeats`, `seconds_per_repeat`, `profile`, `n_steps`) are refused
by `submit` with the replacement named.

## Step by step instead of `run`

Useful for long queues, scripts, or several jobs at once:

```sh
job=$(rig-remote submit path/to/my_bundle)   # prints only the job id
rig-remote status "$job"
rig-remote wait "$job"                       # Ctrl-C is safe: the job keeps running
rig-remote check "$job"
rig-remote fetch "$job"                      # -> results/<job-id>/
```

`rig-remote list` shows the recent jobs, `rig-remote cancel <job>` cancels one.

## Commands

Global option: `-e ENVFILE` (before the command) uses a different env file.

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
| `config init [--host H] [--user U] [--port P] [--key FILE] [--force]` | write the env file (`-e`, `$RIG_ENV_FILE` or the per-user path); asks for missing host/user on a terminal | 0 written; 2 bad value, file exists, or usage |
| `update [--check]` | `git fetch` + fast-forward of the clone the script lives in (follows the `~/.local/bin` link); `--check` only reports | 0 updated or up to date; 1 fetch failed, local commits or changes in the way; 2 not a git clone, no upstream |
| `help` | usage | 0 |

Exit code 2 means a bad env file or bad usage, or rigctl refused a bundle
(`submit`, `run`); the pass-through commands return rigctl's code unchanged, which
can also be 2 (for example an unknown job in `check`). When the workstation is
unreachable, every command exits 1 (never ssh's 255).

`wait` survives short connection drops: up to three failed polls in a row are
retried, the fourth ends `wait` with a hint how to resume. The job itself keeps
running on the rig in every case.

The upload of `submit` and `run` survives them too: an upload that breaks off is
retried up to three times, 3 s apart, into the same staging directory (only what
is missing is sent again; files removed from the bundle meanwhile are removed
there too). An upload that cannot connect at all (VPN off) fails at once, and a
refused login is never retried.

`config` and `update` need no env file and never connect to the workstation.

## Updating

```sh
rig-remote update          # or: rig-remote update --check
```

This fetches the branch your clone tracks and fast-forwards to it, like
`git pull --ff-only` in the clone. It never merges or rebases: with local
commits, or local edits that the update would touch, it changes nothing and
tells you to update by hand.

## The env file in detail

### Where it is looked up

First match wins:

1. `-e ENVFILE` on the command line
2. `$RIG_ENV_FILE`
3. `./rig.env` in the current directory
4. `${XDG_CONFIG_HOME:-~/.config}/hil-energy-rig/rig.env`

A file named with `-e` or `$RIG_ENV_FILE` must exist — it never silently falls
back to the others. `RIG_*` variables in your shell do not override the file.
A `rig.env` inside this repository is ignored by git.

### Format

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
| `RIG_RIGCTL` | no | `/opt/hil-energy-rig/.venv/bin/rigctl` | rigctl on the workstation |
| `RIG_SPOOL` | no | `/srv/rig/spool` | spool root on the workstation |

## What is hidden and what is not

`rig-remote` never prints the workstation's address: not in progress messages,
not in errors. ssh's and rsync's error text is shown with the address replaced
by `<rig-host>`. What the script prints as data on stdout — the job id and the
results directory — is never altered.

This is about keeping the address out of git, logs and screenshots, not about
secrecy: anyone with an account on the workstation knows it. Limits:

- ssh's own interactive prompts (the password prompt and the first-connection
  host-key confirmation) are written by ssh directly to the terminal and show
  the address. Use an SSH key, and accept the host key once (for example with
  `rig-remote doctor`) before taking screenshots or recordings.
- If `RIG_HOST` is an alias from your `~/.ssh/config`, ssh may print the
  alias's real hostname or IP in its errors, which the script cannot know to
  hide.
- The replacement applies to ssh's, rsync's and rigctl's text, never to
  `rig-remote`'s own wording. An alias that is a common word (`workstation`,
  `rig`) or very short (one or two characters) can therefore still garble
  unrelated words in that outside text; a distinctive alias avoids it.

## Troubleshooting

**`hint: cannot reach the workstation`** — not on the uni network / VPN, wrong
`RIG_HOST`, or a non-default SSH port (`RIG_SSH_PORT`). The connect timeout is 10 s.

**`hint: the connection to the workstation broke off`** — the connection was up
but died during the command (VPN or Wi-Fi dropped, laptop slept); ssh gives up
after about 45 s without an answer. `doctor` opens a new connection and can say
`ok` meanwhile. What to do next is in the line after the hint: after
`upload failed` (three retries already done) run the command again; it starts
a fresh upload, and the broken-off one is left in your staging directory. After
any later step follow
that step's own advice (`wait`, `check`, `fetch`) instead of submitting again.

**`hint: ssh login refused`** — `RIG_USER` is not your workstation login, or the
key is not authorized there. Test by hand: `ssh <user>@<host> true`.

**`hint: unknown host key`** — connect once by hand with `ssh` and accept the key.

**`staging: FAIL`** in `doctor` — your staging directory does not exist yet; ask
a rig admin to run `deploy/add-rig-user.sh <your-login>`.

**`invalid submitter name`** / **`RIG_USER … is not a valid rig submitter name`**
— logins must be lowercase, `[a-z_][a-z0-9_-]*`, at most 32 characters.

**`found old env file at …; move it: …`** — your env file is still at the place
used before v0.5.0 (`~/.config/odt-rig/rig.env`). Run the printed `mkdir … && mv …`
command once.

**`submit refused: …`** — rigctl rejected the bundle: the manifest does not match
`INTERFACE.md` (for example an old key like `repeats`) or names a DUT no rig has.
The upload stays in your staging directory; it is harmless and reused by nothing.

**`submit failed; the job may be queued anyway`** — the connection dropped
around `rigctl submit`, after the upload. The bundle may already be queued.
Check `rig-remote list` before submitting again, or you will get a duplicate job.
If it is not listed, the upload is still in your staging directory.

**job failed with `no measurement start within timeout_s=…`** — the firmware never sent
`!rig,start`: it does not call `rig_measure_start()`, crashed before it, or needs
longer than `timeout_s` to get there. `uart.csv` and `run.log` in the fetched
results show what it printed.

**`check FAILED for <job>`** — the measurement ran but is not trustworthy as a
whole: it did not end by `!rig,end` or `max_duration_s` (`end_reason` in
`meta.toml`), a start or end cut had to be clamped, or the PPK2 stream lost
samples (`stream_gap_ms` too large, or the span was ended by the wall-clock
backstop: `ended_by_wall_clock`). `run` fetches the results anyway; start with
`meta.toml` and `run.log` in the results directory. Notes such as a driven signal
without edges or an ignored control line do not fail the check.
