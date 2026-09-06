# Deploying rigd on the workstation

Short version: `sudo bash deploy/install.sh` does everything below, is safe to
rerun, and is also the update path after a `git pull`. Log out and back in once
afterwards so the new group memberships apply. The long version:

```sh
# groups and users
sudo groupadd -f rig        # device access: rigd + leo
sudo groupadd -f rigusers   # queue access: submitters + rigd
sudo useradd -r -M -d /srv/rig -s /usr/sbin/nologin -G rig,rigusers rigd
sudo usermod -aG rig,rigusers leo
sudo usermod -aG rigusers <student>          # per submitter

# spool layout (spec §4/§7)
sudo mkdir -p /srv/rig/registry /srv/rig/logs /srv/rig/spool/staging
for d in queue running done failed; do
  sudo install -d -m 2770 -o root -g rigusers /srv/rig/spool/$d
done
sudo chmod 755 /srv/rig /srv/rig/spool /srv/rig/spool/staging
sudo install -d -m 0700 -o <student> -g <student> /srv/rig/spool/staging/<student>
sudo chown rigd:rigd /srv/rig/logs
sudo install -m 644 -o root deploy/rigs.toml.example /srv/rig/registry/rigs.toml   # then edit
sudo mkdir -p /etc/odt-rig && sudo install -m 644 deploy/rigd.toml.example /etc/odt-rig/rigd.toml

# code + venv -- uv liegt meist in ~/.local/bin und damit ausserhalb von
# root's secure_path, deshalb der absolute Pfad
sudo git clone <repo> /opt/odt-energy-rig && cd /opt/odt-energy-rig
# Python 3.13 must be readable by the rigd user: not under /root (203/EXEC otherwise)
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python "$(command -v uv)" python install 3.13
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python "$(command -v uv)" sync --no-dev

# openocd must be reachable for the rigd user: the build in ~leo/.local/opt/openocd
# is not. Copy it (it finds its scripts relative to the binary):
sudo cp -a ~leo/.local/opt/openocd /opt/openocd && sudo chown -R root:root /opt/openocd
sudo ln -sfn /opt/openocd/bin/openocd /usr/local/bin/openocd

# udev, systemd
sudo rm -f /etc/udev/rules.d/60-odt-rig.rules     # Vorgaengerdatei, falls vorhanden
sudo install -m 644 udev/70-odt-rig.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
sudo install -m 644 deploy/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now rigd

# notify hooks (rigd.toml notify_hook)
sudo install -m 755 deploy/rig-telegram /usr/local/bin/rig-telegram
sudo install -m 755 deploy/rig-mail /usr/local/bin/rig-mail
```

## Notifications

`rigd` calls the `notify_hook` from rigd.toml with `<event> <rig> <text>`;
only exit 0 counts as delivered. Two hooks ship, pick one.

**Telegram (default, no mail infrastructure needed).** Once:

1. In Telegram, talk to `@BotFather`, send `/newbot`, follow the prompts. It
   answers with a token like `123456:ABC-DEF...`.
2. Store the token readable for the daemon only:
   ```sh
   sudo sh -c 'umask 027; printf "%s\n" "<TOKEN>" > /etc/odt-rig/telegram.token'
   sudo chown root:rigd /etc/odt-rig/telegram.token
   ```
3. Open a chat with your new bot in Telegram and send it any message (a bot
   cannot write to you before you did). Then:
   ```sh
   sudo -u rigd /usr/local/bin/rig-telegram --chat-ids     # prints your chat id
   ```
4. Put that id into `/etc/odt-rig/rigd.toml`:
   `notify_hook = "/usr/local/bin/rig-telegram <chat id>"`, then
   `sudo systemctl restart rigd`.
5. Test the whole chain, including the daemon-down path:
   ```sh
   sudo -u rigd /usr/local/bin/rig-telegram <chat id> healthy rig-a "install test"; echo rc=$?
   sudo systemctl start rig-notify@test.service     # a message must arrive
   ```

**Mail (alternative).** `rig-mail <recipient>` pipes an RFC-822 message into
the first of `sendmail` or `msmtp` it finds and exits non-zero when neither
exists or the transport fails. Either install postfix with the uni mailhub as
`relayhost` (satellite setup), or `msmtp-mta` with a system-wide
`/etc/msmtprc`. Test as above with `rig-mail <recipient> healthy rig-a test`.

Submitter workflow:

```sh
rsync -a bundle/ ws:/srv/rig/spool/staging/$USER/bundle/
ssh ws /opt/odt-energy-rig/.venv/bin/rigctl submit /srv/rig/spool/staging/$USER/bundle
ssh ws /opt/odt-energy-rig/.venv/bin/rigctl status <job-id>
rsync -a ws:/srv/rig/spool/done/<job-id>/results/ ./results/
```

`rigd --once` recovers stale jobs from `running/` and runs one health check over
every rig, then exits -- it never claims a job, so it is safe to run by hand.

Raw traces in `done/` and `failed/` are pruned by `rigd` after
`trace_retention_days` (rigd.toml, default 30); nothing else is ever deleted,
so `du -sh /srv/rig/spool/done` grows slowly but forever. Archive or remove
old job directories by hand when that matters.

`rigctl` works bare through the symlink `/usr/local/bin/rigctl`; the
`/etc/profile.d/odt-rig.sh` PATH entry only reaches bash logins (zsh does not
read profile.d), so the symlink is what counts.

Acceptance after every rewiring: `rigctl selftest rig-a` (bump `wiring` in the registry first).
It flashes `/opt/odt-energy-rig/firmware/build/rig_selftest-<dut>.elf`, which
`install.sh` copies from the admin checkout's `firmware/build*/` (RP2040 and
RP2350 builds, README "Firmware bauen"); rebuild there and rerun `install.sh`
after a firmware change, or pass `--elf`.
