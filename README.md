# The Print Farm

A lightweight, web-based print farm manager for BambuLab and Klipper printers.

Built primarily for primary and secondary schools—but equally usable at home,
in makerspaces, and in other small print farms—The Print Farm keeps things
simple: no unnecessary plugins, extensions, or heavy dependencies.

Current release: **[v1.0.18](https://github.com/barnard704344/the-print-farm/releases/tag/v1.0.18)**,
with audited Debian setup, readable Bambu errors, improved AMS recovery and
verified printer controls, and complete large-model toolpath previews. See the
[changelog](CHANGELOG.md).

**Obico is optional.** Printing, printer monitoring, cameras, queues and toolpath
previews work without it. Only users who want Obico's AI print-failure detection
need to install and connect a separate Obico server. Native setup installs the
farm-side integration dependencies automatically.

Current `main` adds a clearer Obico panel and staff feedback controls for
confirming a detected failure or marking a false alarm directly in Obico.
See the [feedback guide](docs/bambu-obico.md#respond-to-a-failure-alert-from-the-dashboard)
and [desktop/mobile screenshots](docs/screenshots.md#obico-failure-detection-and-feedback).

This README acts as a documentation index. Detailed information is split across the docs pages below.

## Documentation Menu

- [Overview](docs/overview.md)
- [Dashboard Screenshots](docs/screenshots.md)
- [Getting Started](docs/getting-started.md)
- [Docker](docs/docker.md)
- [Printers and OrcaSlicer](docs/printers-and-orcaslicer.md)
- [Configuration](docs/configuration.md)
- [Bambu Error Descriptions and Troubleshooting](docs/bambu-errors.md)
- [Bambu LAN Obico Setup and Testing](docs/bambu-obico.md)
- [Architecture](docs/architecture.md)
- [3D Toolpath Viewer](docs/3d-toolpath-viewer.md)
- [API Reference Summary](docs/api-reference.md)
- [Full API Reference](API.md)
- [Changelog](CHANGELOG.md)

## Requirements

- Python 3.10+
- Apache 2 with `mod_proxy`
- Debian 12+ / Ubuntu 22.04+ / Raspberry Pi OS Bookworm (systemd host for native setup)
- `isc-dhcp-client` and `openssl`, installed automatically by `setup.sh` and required for virtual printers
- BambuLab P1/P1S firmware 01.08.02.00+ requires LAN-only mode and Developer Mode for local start/control commands
- Spoolman optional
- Happy Hare optional
- Obico (optional) — only for Obico AI print-failure detection. If you enable it,
  provide a separate Obico server with a working AI backend and printer-camera
  images. See [Obico setup and verification](docs/bambu-obico.md#obico-server-prerequisites).

If you enable Obico, configure its AI failure notifications (SMTP, recipients and
alert preferences) in Obico. The Print Farm's own email settings are separate.
A successful Obico connection test does not verify AI analysis or email delivery.

## Installation And Updates

For a native Debian, Ubuntu, or Raspberry Pi OS installation:

```bash
git clone https://github.com/barnard704344/the-print-farm.git
cd the-print-farm
sudo bash setup.sh
```

Existing native installations can use **Settings → System → Software Update** when every
configured printer and active job is in a safe state. Docker installations
should pull and recreate the container instead. See [Getting
Started](docs/getting-started.md) and [Docker](docs/docker.md).

## License

Internal use.
