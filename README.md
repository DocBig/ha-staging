# ha-staging

**English** · [Deutsch](README.de.md)

A small staging and deploy node for people who develop Home Assistant custom integrations and
custom cards. It runs in its own Debian LXC on Proxmox, checks your code, shows you what would
change on Home Assistant, deploys it, and rolls it back if needed.

![Project overview](docs/img/overview.png)

> [!NOTE]
> The web interface, command output and the full manual are in German. This page covers the
> essentials in English.

## What it does

- **Two sources:** an SMB share you save to directly, or a Git repository (Gitea, GitHub and others
  over HTTPS). Pulling from Git only fills the staging area. Nothing reaches Home Assistant until
  you deploy.
- **Checks before every deploy:** manifest, version, Python syntax and JSON files for integrations,
  the entry file for cards.
- **Dry run:** lists new, changed and deleted files, with a diff per file.
- **Backup and rollback:** the current state on Home Assistant is saved before every deploy.
- **Cards:** updates the Lovelace resource to `?v=<hash>`, so browsers load the new version.
- **Integrations:** collects restarts and runs `ha core check` first. If the check fails, there is
  no restart.
- **CLI and web interface** share the same core.

![Project page with dry run](docs/img/project.png)

```
Mac/PC ──SMB3──▶ LXC ha-staging ──rsync over SSH──▶ Home Assistant OS
Git server ◀──HTTPS, read-only──┘ └──WebSocket (cards only)──▶ :8123
```

## Before you install

> [!WARNING]
> This tool overwrites and deletes files in `custom_components/<domain>` and `www/dev/<name>` on
> your Home Assistant and can restart it. Its SSH key has root access to the Home Assistant SSH
> app. Keep a Home Assistant backup, and do not expose the web interface to the internet.

You need:

- Proxmox VE, and Home Assistant OS reachable over the network
- the Home Assistant app **Advanced SSH & Web Terminal** with `packages: [rsync]`
- for cards: dashboards in UI (storage) mode and a long-lived access token of an admin user

Use a dedicated container. The setup script removes `postfix` and replaces `/etc/samba/smb.conf`
(it keeps a backup). It refuses to run on a Proxmox host.

## Installation

Example values: container 150 at `192.168.1.70`, Home Assistant at `192.168.1.75`, SSH app on
port 2222. Replace them with your own.

**1. On the Proxmox host**, create the container and copy the package into it:

```bash
wget https://github.com/DocBigs-Lab/ha-staging/releases/download/v2.3.0/ha-staging-2.3.0.tar.gz
tar -xzf ha-staging-2.3.0.tar.gz
CTID=150 CT_IP=192.168.1.70/24 CT_GW=192.168.1.1 FW_SUBNET=192.168.1.0/24 ./ha-staging/pve_create_ct.sh
pct push 150 ha-staging-2.3.0.tar.gz /root/ha-staging-2.3.0.tar.gz
pct enter 150
```

**2. Inside the container** (the prompt shows `root@ha-staging`), run the setup. It asks for a
Samba password and a password for the web interface:

```bash
cd /root && tar -xzf ha-staging-2.3.0.tar.gz && cd ha-staging
SMB_SUBNET=192.168.1.0/255.255.255.0 HA_HOST=192.168.1.75 HA_PORT=2222 bash setup_ha_staging.sh
```

**3. In Home Assistant**, add the public key printed by the setup to `authorized_keys` of the SSH
app, prefixed with `from="192.168.1.70",restrict `. Set the port to 2222 and restart the app.

**4. Back in the container**, trust the host key. Compare the fingerprint with the app log before
running the last line:

```bash
ssh-keyscan -t ed25519 -p 2222 192.168.1.75 2>/dev/null > /tmp/ha_key
ssh-keygen -lf /tmp/ha_key
cat /tmp/ha_key >> /var/lib/ha-staging/.ssh/known_hosts
```

**5. For cards only**, store the Home Assistant token (paste it, the input stays hidden):

```bash
read -rs T && printf '%s\n' "$T" > /etc/ha-staging/ha_token && unset T
```

`stage check` should now report SSH, rsync and the HA API as OK. The web interface is at
`https://192.168.1.70:8443` with a self-signed certificate.

To update, copy the new package into the container, unpack it and run `bash setup_ha_staging.sh`
again. Configuration, projects, tokens and backups are kept.

## Adding a project

Each project is one file in `/etc/ha-staging/projects.d/`. A folder without such a file is never
deployed.

```toml
# weather_station.toml – source: SMB share, folder integrations/weather_station
name = "weather_station"
type = "integration"
```

```toml
# energy-card.toml – source: Git
name = "energy-card"
type = "card"
repo = "https://github.com/you/energy-card.git"
branch = "main"
path = "dist"          # folder or single file; integrations default to custom_components/<domain>
```

Then run `systemctl restart ha-staging-web`.

Public repositories need no token. For private ones, put a read-only token in
`/etc/ha-staging/git_token` and name the server in `/etc/ha-staging/config.toml`. The token is sent
to that server only:

```toml
[git]
url = "https://gitea.example.lan"
```

## Everyday use

| Command | Effect |
|---|---|
| `stage list` | all projects and their state |
| `stage pull <project>` | fetch from Git into staging; Home Assistant stays untouched |
| `stage pull <project> --branch <name>` | test another branch; stays selected until you choose again |
| `stage n <project>` | dry run |
| `stage deploy <project> --restart` | check, back up, deploy, restart once |
| `stage rollback <project> --restart` | restore the state before the last deploy |
| `stage log <project>` | Home Assistant log filtered for the project |
| `stage check` | test configuration, SSH, HA API and Git access |

The project page has a branch selector for the same purpose, and a test branch is clearly marked.
Git projects can only be deployed after a dry run of exactly that state in the web interface.

All options, the security concept and troubleshooting are in the
[full manual (German)](docs/ANLEITUNG.md).

## Development

The tests use a local Git server and a stand-in for Home Assistant. They need `git`, `rsync` and
`openssl`, but no real Home Assistant.

```bash
python3 -m venv .venv && .venv/bin/pip install -r tests/requirements.txt
.venv/bin/pytest
```

The setup scripts are not covered by the tests, apart from a syntax check.

## License

[MIT](LICENSE). Not affiliated with Home Assistant or the Open Home Foundation. To report a
vulnerability, see [SECURITY.md](SECURITY.md).
