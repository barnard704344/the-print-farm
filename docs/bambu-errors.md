# Bambu printer alerts

Bambu Lab (BBL) printer cards and Details show English descriptions for current print errors and
HMS alerts, alongside the original codes and Bambu troubleshooting links. Alerts
disappear when the printer clears them. Offline printers do not display stale
alerts as current faults. This feature does not clear faults or control printers.

Bambu descriptions, HMS codes and troubleshooting links appear only for BBL
printers. Klipper cards and Details retain their native `error_message`; they
do not use the Bambu catalogue or show Bambu-specific panels.

The status API exposes these as `alerts` (`kind`, `code`, `message`, `known`, `url`).
The existing raw `print_error` and `hms` fields remain available. For Klipper,
`alerts` is an empty array; use `error_message` for the native error.

Descriptions come from Bambu Lab's English catalogue at
<https://e.bambulab.com/query.php?lang=en>, the lookup service used by Bambu Studio.
The bundled snapshot in `src/bambu_error_catalog.json` records its source,
version and retrieval date. It contains the legacy P1/X1/A1 catalogue; model
specific catalogues for newer printers are not merged into it because the same
code can have a different meaning on different models.

Lookup is local and cached in memory. There are no internet calls in the printer
polling loop. Unknown codes are shown with a Bambu lookup link instead of an
invented description. This is a bundled snapshot, not an automatically refreshing
catalogue. To refresh it, retrieve the official source, retain nonempty `intro`
values keyed by `ecode` in `device_hms` and `device_error`, update the provenance,
and run `tests/test_bambu_errors.py` before restarting the service.
