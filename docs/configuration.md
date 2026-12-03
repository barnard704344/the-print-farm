# Configuration

## Settings Navigation

The admin Settings page is split into four remembered categories:

- **Access** — Login, Active Directory Configuration, and Student Print Access.
- **Printers & Network** — Printer Pool and Network Discovery.
- **Integrations** — Obico, Spoolman, and Notifications.
- **System** — System Preferences and Software Update.

The last selected category is stored in the browser. The sections below use
the full navigation path so they match the dashboard.

## Student Access Requests

Students without print permission can click **Request access** in the dashboard.
Logged-in staff see a pending-request banner on every tab, with **Approve** and
**Decline** actions. Approval automatically saves the student's signed-in
username to the allowlist; their open dashboard unlocks within 10 seconds,
without another login. Staff use the app's existing staff role. The ban list
still takes priority, and banned students must speak to staff rather than
requesting access. Pending requests survive restarts and job queue cleanup.

## Login and Single-User Mode

Login is on by default. A small farm with a single operator can turn it off
in **Settings → Access → Login** by ticking **Disable login (single-user
mode)**, or in
the config:

```yaml
web:
  auth_enabled: false   # default: true
```

With login off, everyone who can open the dashboard has full staff control,
including Settings, so use it only on a trusted network. The header shows
"Single-user mode" and the service log prints a warning at every start.
Integrations using `admin_api_key` and OrcaSlicer's `orca_api_key` work the
same either way.

Unticking the box turns login back on and signs out the automatic session.
If no staff sign-in method exists (a staff local user, the legacy admin
password, or Active Directory), the Settings card asks for a username and a
password of at least 12 characters and creates a local staff account first,
so you can't lock yourself out.

## Dashboard Theme

Use the moon/sun button in the header to switch between dark and light mode.
The choice is saved in the current browser. Without a saved choice, the dashboard
uses the device’s preferred colour scheme.

Dark mode uses brighter secondary text, softer status colours, subtle action
button fills, and readable disabled labels. Compare both themes in
[Dashboard Screenshots](screenshots.md). Theme selection is separate from the
server-side display preferences below.

## System Preferences

Configure from **Settings → System → System Preferences**.

- **Timezone** — Select any IANA timezone (e.g. `Australia/Sydney`, `Europe/London`, `America/New_York`). Leave blank to auto-detect from each viewer's browser. The selected timezone is persisted server-side so all users see the same zone by default.
- **Locale** — Controls date format. Currently fixed to `en-AU` (DD/MM/YYYY). Configurable via the API if needed.
- **Failed printer cooldown** — After this many minutes, a connected printer
  that still reports `FAILED` is presented as `READY` and may receive a new
  staff-approved job. This never resends a job automatically. Set it to `0` to
  keep failed printers blocked until their reported state changes. A real
  non-failed state clears the timer.
- **Auto-clear jobs after (days)** — Removes waiting, unprinted jobs older than
  this many days from submission, and completed, failed or cancelled jobs this
  many days after finishing (submission time is used for legacy history without
  a finish time). Uploading and printing jobs are never removed. Job cleanup
  keeps uploaded files and the file library. Use `0` to disable (the default),
  or a whole number from `1` to `3650`. Cleanup checks every minute and saved
  changes take effect without restarting.

```yaml
ui:
  timezone: Australia/Sydney
  locale: en-AU
  failed_printer_timeout_minutes: 5
  job_auto_clear_days: 0
```

Or configure from **Settings → System → System Preferences** in the dashboard.

## HTTPS Reverse Proxies

When an upstream proxy terminates HTTPS and forwards HTTP to Apache, configure
its exact browser-facing origin in the private runtime configuration
(`/etc/the-print-farm/config.yaml` on native installations), then restart the
service while printers are idle:

```yaml
web:
  public_origin: "https://printfarm.example.com"
```

Use only the scheme, hostname and optional port, without a path. The proxy must
preserve the browser-facing `Host` header. This lets same-origin actions such as
software updates pass the CSRF check despite TLS termination upstream. Other
origins and explicitly cross-site requests remain blocked; forwarded headers
alone do not grant trust. Direct HTTP access on the LAN continues to work.

A working **Check for Updates** followed by `Request origin rejected` on
**Apply Update and Restart** usually indicates this HTTPS/HTTP origin mismatch.

## Software Updates

**Settings → System → Software Update** provides:

- Check for Updates
- Apply Update and Restart

These controls are for native Git checkouts installed with `setup.sh`. They use
`git fetch` plus a fast-forward-only update and refuse to run when the worktree
has local changes. Docker deployments must pull and recreate the container as
described in [Docker](docker.md).

`setup.sh` installs a root-owned deployment helper with a fixed configuration.
The service can invoke that helper only for validated update, Apache, OrcaSlicer,
and service-restart operations. Do not grant the service account direct
passwordless access to `systemctl`, file-writing tools, Git, or Apache commands.
Deployment reconciliation runs in a short-lived root systemd unit so its
service-user access checks do not inherit the web application's restricted
capability set. This also lets an existing installation bootstrap the updater
fix entirely through the dashboard.
The managed Apache proxy preserves the browser-facing host so same-origin
validation continues to work for dashboard actions routed through Apache.

Legacy installations should rerun `sudo bash setup.sh --restart` while printers
are idle. The script replaces older broad sudoers rules and validates the new
configuration before restarting. Both setup and the web updater refuse an
ordinary restart while print activity is detected.

If an older install reports `.git/objects` permission errors from the update
button, rerun:

```bash
sudo bash setup.sh --restart
```

This reconciles repository ownership and reinstalls the helper. Do not work
around the error by making `.git` or the application tree world-writable.

The live configuration is stored at `/etc/the-print-farm/config.yaml` with mode
`0600`; `config/config.yaml` remains as a symlink for compatibility.

## Printer Discovery Networks

Add Printer and offline-printer Reconnect scans use networks attached directly
to the server by default. Configure routed printer VLANs under **Settings →
Printers & Network → Network Discovery** when the printers are on another
network. The equivalent YAML is:

```yaml
discovery:
  scan_subnets:
    - 10.136.32.0/21
```

IPv4 networks from `/21` through `/24` are accepted. Reconnect also scans the
`/24` containing the printer's saved address. Staff can temporarily override
the configured defaults with the **Subnet to scan** field in either workflow.
The Settings page lists both the directly attached networks detected on the
farm server and every configured VLAN, so the complete automatic scan scope is
visible in one place.

On BambuLab networks with multiple printers, the reconnect scan excludes IPs
already assigned to another configured printer. Other port-scan candidates are
shown only after the saved LAN access code succeeds and a report arrives for
the saved serial number.

## API Credentials

The server maintains two separate credentials:

```yaml
web:
  orca_api_key: generated-upload-key
  admin_api_key: generated-hidden-administrator-key
```

- `orca_api_key` remains the legacy shared upload key. **OrcaSlicer Setup →
  Connection Details** now shows a personal key for the logged-in staff member
  or approved student, recording their username on uploads. Both types authorise
  only OctoPrint-compatible connection checks and uploads. Rotating this setting
  or the Flask secret invalidates all personal Orca keys.
- `admin_api_key` is never displayed in the dashboard. It is reserved for
  trusted server integrations and privileged API endpoints.

When upgrading an older installation, its existing `web.api_key` is preserved
unchanged as `orca_api_key`, keeping all existing OrcaSlicer clients connected.
Setup generates a new, distinct `admin_api_key`.

## Printer Pool

Auto-dispatch jobs from the generic OrcaSlicer port to idle printers:

- **Configurable pool** — Choose which printers participate in auto-dispatch from **Settings → Printers & Network → Printer Pool**
- **Toggle on/off** — Enable or disable pool dispatch without removing the printer list
- **Generic port only** — Only affects jobs submitted without a printer target; per-printer port jobs are unaffected
- **Hot-reloadable** — Pool config changes take effect immediately, no restart required
- **Smart filtering** — Only dispatches to pool printers that are connected and idle

```yaml
pool:
  enabled: true
  printers:
    - Voron-01
    - P1S-1
```

Or configure from **Settings → Printers & Network → Printer Pool** in the dashboard.

## Spoolman

Optional integration with [Spoolman](https://github.com/Donkie/Spoolman) filament tracking:

- **Spool management** — View, search, and manage spools via proxied API endpoints
- **Auto-deduction** — Filament usage is automatically deducted from matched spools when print jobs complete
- **Gate linking** — Assign Spoolman spools to Happy Hare MMU gates for per-gate filament tracking
- **AMS linking** — Assign a Spoolman spool to each BambuLab AMS tray
- **Settings UI** — Configure the Spoolman URL and test connectivity from **Settings → Integrations → Spoolman Filament Tracking**
- **Graceful fallback** — All Spoolman features are optional; the system works normally without it

```yaml
spoolman:
  url: http://localhost:7912
```

Or configure from **Settings → Integrations → Spoolman Filament Tracking** in
the dashboard. Saving a blank URL disables the
integration and removes optional spool assignment controls after restart; AMS,
MMU, and generic filament controls continue to work.

## Obico

Obico is optional for normal farm operation. To use this integration, you need
a separately installed, working Obico server: web/API, background worker,
Redis, and an AI detection backend with its model loaded. The farm installs
only its bridge/client. A working camera, an active print, and fresh snapshots
are also needed for AI analysis. See
[server prerequisites](bambu-obico.md#obico-server-prerequisites).

Open **Settings → Integrations → Obico AI Failure Detection** and select one
of this installation’s configured printers. For Bambu, enter the Obico server
address and login, then click **Create & connect**. For Klipper, also enter
the existing agent’s Obico printer ID.

- **Klipper:** install and link `moonraker-obico` on the printer first. The
  farm displays the existing agent's detection results; it does not replace it.
- **Bambu LAN (P1S/P1P camera protocol):** The Print Farm acts as the agent.
  It sends print status over Obico's agent WebSocket and uploads a fresh JPEG
  every ten seconds during an active print. No OctoPrint or USB connection is
  required. See [Bambu Obico setup and testing](bambu-obico.md).

For Bambu printers, select a configured printer, enter the Obico server and
account login, then click **Create & connect**. The farm registers the selected
printer, stores its unique ID/token privately, and starts monitoring. Repeat
for any number of configured printers; names and addresses are read from this
installation. A matching record is reused on retry. For an existing record
under another name, expand **Existing printer / advanced settings** to enter
its ID/token manually. Never share one Obico identity between physical printers.

**Allow Obico to pause, resume or cancel this printer** is off by default for
Bambu printers. With it off, the bridge monitors but ignores control requests.
When enabled, only those three actions are accepted for that printer's current
active job. The bridge does not offer G-code execution, remote file printing,
heater control, or an HTTP tunnel through Obico. Obico notification delivery
and the notify/pause failure action are configured on your Obico server.

Obico's SMTP service, sender, recipient addresses, and enabled email events are
independent of **Settings → Integrations → Notifications** in The Print Farm.
For camera-detected print failures only, enable Obico's failure-alert emails
and disable its other email events. Adding recipients does not change which
events are enabled. See [notification setup](bambu-obico.md#email-notifications).

The connection test verifies authentication and fetches the selected printer,
so an invalid ID or unavailable endpoint is reported before saving. A masked
saved password is reused only when the server and username are unchanged.
For Bambu it also checks that the agent token belongs to the selected printer;
this test does not open a WebSocket or interrupt an existing agent. Saved tokens
are masked and must be re-entered when the server or printer ID changes.
Saving or disabling Obico updates the live printer client immediately; no
service restart is required. Connection state and diagnostic errors appear in
Printer Details.

**Test Connection** verifies credentials and printer access; it does not test
camera uploads, the AI model, SMTP, or recipient delivery. Verify those with a
short supervised print and a separate notification test before relying on
alerts. Ordinary farm printing remains available if Obico is unavailable.

Bambu monitoring keeps the shared camera connection alive while printing,
even with no dashboard viewers. Idle camera connections still stop normally.
Frames older than fifteen seconds, or already uploaded, are not submitted.
Printer telemetry older than ninety seconds is treated as unknown; a network
outage does not report a successful print completion. The current Obico print
identity is persisted under `data/obico` (beside `queue.db_path`); persist this
directory across restarts and Docker deployments. `queue.obico_state_dir` can
override the location. State files contain job identity, not credentials.

## Camera Display Rotation

Printer-card and full-screen camera controls rotate the displayed image in
90-degree steps. The selected value is saved per printer in browser local
storage, not in `config.yaml`, so different workstations may use different
orientations.

## Cameras and the Camera Wall

Each printer has a single camera connection that every viewer shares. Printer
cards and the full-screen view refresh by polling snapshots (about one frame
per second in full screen), so open cameras no longer tie up web-server
threads. A printer's camera stops automatically about two minutes after the
last viewer leaves and restarts when someone opens the dashboard again.

- **Hide** on a camera feed hides it on your screen only. Staff can still
  force-stop a camera for everyone through `POST /api/camera/<name>/stop`.
- Students cannot view cameras on staff-only printers.
- The legacy MJPEG endpoint `/api/camera/<name>/stream` is limited to four
  concurrent viewers for up to ten minutes each.

**Camera Wall** (`/the-print-farm/cameras`, linked from the dashboard tabs)
shows every printer the viewer can access in a grid with status, progress,
time remaining, and plate-check warnings, which is useful for a classroom
screen. Use **Full screen**, choose a column count, or open
`/the-print-farm/cameras?cols=3`. The page keeps the screen awake while open
and signs in with SSO like the dashboard.

## Build Plate Check

When a print finishes or fails, the printer card shows a warning and the
printer will not accept another job until someone confirms the plate is clear
with **Plate cleared**. This applies to jobs sent from the queue, reprints,
the API, and pool auto-dispatch. Staff and approved students can confirm; a
print started directly on the printer also counts as confirmation. The state
is stored in the database, so it survives restarts.

While a finished print is on the plate the combined status button shows
**Finished · clear plate**. After **Plate cleared**, an otherwise ready printer
shows **Ready to print**. Bambu printers keep reporting `FINISH` until their
next job starts, so readiness is the dashboard's interpretation rather than a
change to the printer's reported state.

Staff can turn the check off for a printer in its **Details** panel under
**Printer settings → Build plate check**. The card then shows an amber **Plate
check off** chip. This saves:

```yaml
printers:
  - name: P1S-01
    require_plate_clear: false   # default: true
```

## Retired Build-Plate Detection

Camera-based build-plate detection was removed in `v1.0.11` to keep dispatch
lightweight and predictable. Current setup upgrades remove the retired
`plate_detection` configuration and `plate_blocked` notification event while
creating a private pre-migration configuration backup.

## Notifications

Email and Discord alerts for print events:

- **Email (SMTP)** — Configurable SMTP host, port, TLS, authentication, and recipient list
- **Discord webhook** — Sends rich embed messages to any Discord channel; the
  full configured URL is visible to admins in **Settings → Integrations →
  Notifications**
- **Four events** — Job submitted, print completed, print paused, and print failed — each independently toggleable
- **Error context** — Failed and paused notifications include the reason (error code, HMS messages, filament runout) in the subject line
- **Smart deduplication** — Pause notifications only fire on state transition (RUNNING → PAUSED), not on every poll cycle
- **Test buttons** — Send a test email or Discord message from the Settings UI to verify your setup
- **Hot-reloadable** — Config changes take effect immediately, no restart required

```yaml
notifications:
  enabled: true
  events:
    job_submitted: true
    print_completed: true
    print_paused: true
    print_failed: true
  email:
    enabled: true
    smtp_host: smtp.gmail.com
    smtp_port: 587
    use_tls: true
    username: you@gmail.com
    password: app-password
    from_address: you@gmail.com
    to_addresses:
      - recipient@example.com
  discord:
    enabled: true
    webhook_url: https://discord.com/api/webhooks/...
```

## Printer Settings in Details

Each printer's **Details** panel has a **Printer settings** section for staff:

- **Staff only** — students can't see the printer or send jobs to it
  (`staff_only: true`).
- **Build plate check** — see [Build Plate Check](#build-plate-check)
  (`require_plate_clear`).

## Klipper Pinned Macros

Staff pin macros to a Klipper printer's card with ☆ in **All macros…**. Up to
12 are saved per printer:

```yaml
printers:
  - name: Voron-01
    type: klipper
    pinned_macros:
      - NOZZLE_WIPE
      - PREHEAT
```

See [Printers and OrcaSlicer](printers-and-orcaslicer.md#klipper-macros).

## Happy Hare

No configuration needed — Happy Hare MMU is auto-detected on Klipper printers that have it installed. The MMU section appears on printer cards automatically with gate status, active tool, and filament state. See [Printers and OrcaSlicer](printers-and-orcaslicer.md) for full Happy Hare feature details.

## REST API

See [API Reference](api-reference.md) for the full endpoint list, authentication details, and usage examples.
