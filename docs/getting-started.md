# Getting Started

These instructions cover the current `main` branch. The latest tagged release
may predate features described here. For a reproducible code
deployment, check out the release tag after cloning.

## Quick Start

Use a Debian-compatible host booted with systemd. A native install inside a
regular Docker container is rejected; use the [Docker deployment](docker.md)
instead. If `sudo` is unavailable, run these commands from a root shell and omit
`sudo`.

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
sudo git clone https://github.com/barnard704344/the-print-farm.git /opt/the-print-farm
cd /opt/the-print-farm
sudo bash setup.sh
```

The setup script will:

1. Install the required Debian packages, including Python, Apache, virtual-printer
   tools, and image-library build prerequisites (see the package list below)
2. Create a virtual environment, install all declared dependencies (including
   Obico WebSocket support), and check application/integration imports
3. Create an admin user account
4. Create a dedicated `print-farm` service account when the install path permits it
5. Move the private runtime configuration to `/etc/the-print-farm/config.yaml`
6. Install a narrow root-owned helper for updates and Apache reconciliation
7. Configure the systemd service, Apache reverse proxy, and OrcaSlicer vhosts
8. Start Apache if inactive, validate its configuration, and check the farm HTTP
   response after starting the application

Setup also prepares and checks the persistent Obico state directory as the
service account. No separate pip installation or copied credentials are
needed. Add this installation's printers through the dashboard, then use
**Settings → Integrations → Obico → Create & connect** with your own Obico
address/login. Repeat for each printer you want to monitor. Obico itself is a
separate server: the farm works without it, but the Obico integration requires
it to be running, reachable, and able to analyse camera images. Setup installs
the farm-side bridge, not the Obico server, AI models, or SMTP configuration.
Follow [Obico server prerequisites and verification](bambu-obico.md#obico-server-prerequisites)
before relying on detection or notifications.

A farm run by one person can turn login off afterwards in **Settings → Access
→ Login** (single-user mode). See
[Configuration](configuration.md#login-and-single-user-mode).

The repository's `config/config.yaml` is a symlink to the private runtime
configuration after setup. Installations below a non-traversable directory such
as `/root` run the service as root and print an explicit warning; use a path such
as `/opt/the-print-farm` to use the dedicated account.

## Debian packages

The installer uses these package names on Debian 12 (Bookworm) and Debian 13
(Trixie); it does not install Python libraries into the system interpreter.

| Purpose | Packages |
| --- | --- |
| Python environment | `python3`, `python3-venv`, `python3-pip` |
| Source builds when Python wheels are unavailable | `python3-dev`, `build-essential`, `libjpeg-dev`, `zlib1g-dev`, `libwebp-dev`, `libfreetype6-dev` |
| Web proxy and service tools | `apache2`, `systemd`, `sudo` |
| Virtual-printer networking and TLS | `iproute2`, `isc-dhcp-client`, `openssl` |
| Account management and installer tools | `util-linux`, `passwd`, `hostname`, `git`, `ca-certificates` |

Apache's `proxy`, `proxy_http`, `proxy_wstunnel`, `rewrite` and `headers` modules
ship with `apache2` and are enabled by setup. The separate HTML rewriting module
is not needed. `isc-dhcp-client` provides the `dhclient` command used for virtual
printer addresses; it remains available in Debian 13 despite being deprecated.
See [Debian's package information](https://packages.debian.org/trixie/isc-dhcp-client).

Pillow needs JPEG and zlib headers when built from source; WebP and FreeType
headers preserve the image formats/font support used by the application. This
matters especially on platforms without matching prebuilt wheels. See
[Pillow's build prerequisites](https://pillow.readthedocs.io/en/stable/installation/building-from-source.html).
Setup verifies those codecs after installing the Python requirements.

`--skip-packages` requires the runtime commands to exist already, including
`dhclient`, `ip`, `ss` and `openssl`; it fails with the missing command name.
An enabled LDAPS configuration also requires its custom CA file to be readable
by the selected service user.

See the [fresh-install audit](setup-audit.md) for the validation scope and results.

## Upgrades

For controlled upgrades:

```bash
sudo bash setup.sh --restart
sudo bash setup.sh --no-restart
```

Use `--restart` when applying code, dependency, service, helper, or Apache
changes. `--no-restart` validates and reconciles what it safely can without
stopping an active farm. Add `--skip-packages` when system dependencies are
already present. A restart is refused when live printer or queue activity is
detected. `--force-restart` is reserved for recovery after checking every
printer manually.

After the initial setup, authenticated staff can use **Settings → System →
Software Update**. The update button requires a clean Git worktree, fetches from GitHub,
applies only a fast-forward update, reconciles dependencies/deployment files,
and restarts only after every printer and active job is confirmed safe.
Deployment reconciliation runs in a transient privileged systemd unit, and the
restart is queued asynchronously so the service never waits on itself. If an
older installation reports `.git/objects` permission errors, run `sudo bash
setup.sh --restart` once to reinstall the current helper and ownership model.

Virtual printers (for OrcaSlicer LAN mode / AMS sync) start automatically — no additional configuration is needed. See [Printers and OrcaSlicer](printers-and-orcaslicer.md#virtual-printer--lan-mode-orcaslicer-ams-sync) for details.

Dashboard URL:

- http://your-server-ip/the-print-farm

Release-pinned checkout:

`v1.0.18` includes the setup fixes, full-model previews and Bambu recovery
improvements. The native Obico bridge was introduced in `v1.0.17`; releases through
`v1.0.16` do not include it.

```bash
git checkout v1.0.18
sudo bash setup.sh --restart
```

Return to updateable `main` with `git switch main`.

## Manual Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp config/config.example.yaml config/config.yaml
python -m src.main
```

Edit `config/config.yaml` before production use. Manual installations do not
install the systemd service, Apache proxy, or privileged helper.

## Requirements

- Python 3.10+
- Apache 2 with `mod_proxy` (installed automatically by `setup.sh`)
- Debian 12+ / Ubuntu 22.04+ / Raspberry Pi OS Bookworm, booted with systemd
  for native installation
- [Spoolman](https://github.com/Donkie/Spoolman) — optional, for filament tracking
- Happy Hare — optional, for MMU control on Klipper printers
- Obico — optional for ordinary farm operation; a working self-hosted Obico
  server and AI backend are required to enable Obico failure detection
