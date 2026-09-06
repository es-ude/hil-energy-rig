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

# notify hook (rigd.toml notify_hook = "/usr/local/bin/rig-mail <recipient>")
sudo install -m 755 deploy/rig-mail /usr/local/bin/rig-mail
```

Mail path: `rig-mail` pipes an RFC-822 message into the first of `sendmail`
or `msmtp` it finds, and exits non-zero when neither exists or the transport
fails (rigd only counts rc 0 as delivered). Either install postfix with the
uni mailhub as `relayhost` (satellite setup, no local delivery), or the
lighter `msmtp-mta` with a system-wide `/etc/msmtprc` pointing at the
mailhub. Both provide `sendmail`. Test the full chain from the daemon's
identity, including the `daemon-down` path:

```sh
sudo -u rigd env RIG_CONFIG=/etc/odt-rig/rigd.toml \
    /usr/local/bin/rig-mail leo@example.org healthy rig-a "install test"; echo rc=$?
sudo systemctl start rig-notify@test.service      # must land in the inbox
```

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

Add `/opt/odt-energy-rig/.venv/bin` to `PATH` in `/etc/profile.d/odt-rig.sh` so `rigctl` works bare.

Acceptance after every rewiring: `rigctl selftest rig-a` (bump `wiring` in the registry first).
