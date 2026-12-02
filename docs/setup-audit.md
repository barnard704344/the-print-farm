# Native setup audit

Audited on 2 December 2026 against the current installer and declared Python
requirements. See [Getting Started](getting-started.md) for install commands and
the Debian package list.

## Corrections

- Declare system/service, account and hostname tools explicitly. Include Python
  headers, a compiler, JPEG, zlib, WebP and FreeType development libraries for
  platforms that need to build Pillow instead of downloading a wheel.
- Remove the unused optional Apache HTML-rewriting package and the broad retry
  that hid the first APT failure. Package installation errors remain visible.
- Normalize root's command path and check required networking/TLS commands,
  including `dhclient`, even when `--skip-packages` is selected.
- Reject the native installer before changes when no running systemd host is
  present. This does not install or switch a machine's init system; containers
  should use the Docker deployment.
- Validate and start an inactive Apache before helper transactions reload it.
- Validate ports as decimal numbers, including values with leading zeroes,
  while rejecting oversized values before Bash arithmetic can overflow.
- Pass the configuration path through an environment variable rather than
  interpolating shell quoting into Python source.
- Verify image codecs after installing Python dependencies, and verify a custom
  LDAPS CA is readable by the selected service user.
- Verify the actual application's HTTP response after startup; an unrelated
  listener on the backend port is not sufficient.
- Allow dashboard-address detection to reach its hostname fallback if
  `hostname -I` fails under strict shell error handling.

## Validation

| Environment | Result |
| --- | --- |
| Debian 12 Bookworm, amd64, Python 3.11 | Package installation, dependency installation and fresh-install smoke checks passed |
| Debian 13 Trixie, amd64, Python 3.13 | Package installation, dependency installation and fresh-install smoke checks passed |
| Both releases | Forced Pillow source-wheel build passed using the declared Debian development packages |
| Both releases | Repeat setup with `--skip-packages --no-restart` passed |

The smoke checks exercise the interactive admin wizard, decimal backend port,
dedicated `print-farm` account, private configuration ownership/mode, configuration
symlink, application HTTP health, admin login through the real Apache proxy,
Pillow codecs, generated virtual-printer TLS certificates and bundled error
catalogue. Shell syntax and ShellCheck pass; generated units are checked with
the installed release's real `systemd-analyze verify`.

These tests use isolated Debian containers. Apache and the application run as
real processes, but systemd service dispatch is simulated because systemd is
not PID 1 in those containers. They do not replace a boot test on a full VM,
ARM hardware testing, live printer/DHCP testing, or a connection to an external
LDAP/Obico server. No installer run or system package change was performed on
the live print server during the audit.

Behavioural regressions in `tests/test_setup_install.py` cover decimal ports,
missing runtime commands, starting inactive Apache and rejecting a non-farm
HTTP listener. `tests/test_runtime_paths.py` covers configured runtime paths
and custom CA access; `tests/test_setup_hardening.py` retains helper and
deployment checks.

## Package references

- [Debian 12 ISC DHCP client](https://packages.debian.org/bookworm/isc-dhcp-client)
  and [Debian 13 ISC DHCP client](https://packages.debian.org/trixie/isc-dhcp-client)
  provide the specific `dhclient` binary the virtual-printer implementation uses.
- [Pillow source-build prerequisites](https://pillow.readthedocs.io/en/stable/installation/building-from-source.html)
  describe the required JPEG/zlib libraries and optional image/font support.
- [Debian's systemd package](https://packages.debian.org/trixie/systemd)
  provides the service management tools. Native setup requires an already booted
  systemd host; it does not install `systemd-sysv` to replace another init system.
