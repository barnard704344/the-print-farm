"""
Main entry point for The Print Farm Manager.

Usage:
    python -m src.main                  # Start the farm manager
    python -m src.main -c config.yaml   # Custom config path
    python -m src.main status           # Check connectivity to all printers
"""

import argparse
import logging
import logging.handlers
import os
import signal
import sys
import threading
import time
from pathlib import Path

import yaml

from .farm_manager import FarmManager
from .job_queue import JobQueue
from .file_library import FileLibrary
from .camera import CameraManager
from .bambu_obico import BambuObicoManager
from .runtime_paths import obico_state_directory
from .config_store import migrate_api_keys, save_config as save_yaml_config
from .spoolman_client import SpoolmanClient
from .notifications import NotificationManager
from .virtual_printer import VirtualPrinterManager
from .web import create_app, start_web_server

logger = logging.getLogger("the_print_farm")

PRINT_START_GRACE_SECONDS = 60


def pause_alert_changed(previous_status, previous_reason, reason):
    """Notify on a new pause or a changed recovery fault, not every poll."""
    previous = getattr(previous_status, "value", previous_status)
    return previous not in ("PAUSED", "PAUSE_FILAMENT") or bool(reason and reason != previous_reason)


def setup_logging(config: dict):
    log_config = config.get("logging", {})
    level = getattr(logging, log_config.get("level", "INFO").upper(), logging.INFO)
    log_file = log_config.get("file", "./logs/farm.log")

    log_dir = Path(log_file).parent
    log_dir.mkdir(parents=True, exist_ok=True)

    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    ))

    file_handler = logging.handlers.RotatingFileHandler(
        log_file,
        maxBytes=log_config.get("max_size_mb", 10) * 1024 * 1024,
        backupCount=log_config.get("backup_count", 3),
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    ))

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(console)
    root.addHandler(file_handler)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("paho.mqtt").setLevel(logging.WARNING)


def load_config(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def _resolve_web_bind(web_config: dict) -> str:
    """Resolve the backend bind address with an explicit remote-access gate."""
    host = str(
        os.environ.get("FARM_WEB_HOST")
        or web_config.get("host")
        or "127.0.0.1"
    ).strip()
    allow_remote = bool(web_config.get("allow_remote_backend", False))
    env_allow_remote = os.environ.get("FARM_ALLOW_REMOTE_BACKEND")
    if env_allow_remote is not None:
        allow_remote = env_allow_remote.strip().lower() in {"1", "true", "yes", "on"}

    if host in ("0.0.0.0", "::") and not allow_remote:  # nosec B104
        logger.warning(
            "Ignoring wildcard web host; binding to 127.0.0.1 behind the reverse "
            "proxy. Set web.allow_remote_backend=true only when direct backend "
            "access is required."
        )
        return "127.0.0.1"
    return host


def _deduct_filament_usage(spoolman, job, farm):
    """After a job completes, report filament usage to Spoolman.

    Looks up spools assigned to the printer (by location) and deducts
    the estimated filament weight parsed from the G-code metadata.
    For Klipper/MMU printers, spool IDs stored in Happy Hare gate map
    are used directly for per-gate deduction.
    """
    try:
        from .gcode_to_3mf import parse_gcode_filaments
        printer_name = job.get("printer_name")
        if not printer_name:
            return

        file_path = job.get("file_path", "")
        gcode_path = file_path
        temporary_gcode_path = None

        # If a .3mf was uploaded directly, look for an embedded gcode inside it
        if file_path.lower().endswith(".3mf"):
            import zipfile as _zf
            import tempfile as _tmp
            try:
                with _zf.ZipFile(file_path) as zf:
                    gcode_entries = [n for n in zf.namelist() if n.lower().endswith(".gcode")]
                    if gcode_entries:
                        entry = zf.getinfo(gcode_entries[0])
                        if entry.file_size > 128 * 1024 * 1024:
                            logger.warning("Embedded G-code is too large for Spoolman deduction")
                            return
                        with _tmp.NamedTemporaryFile(suffix=".gcode", delete=False) as tmp:
                            temporary_gcode_path = tmp.name
                            with zf.open(entry) as source:
                                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                                    tmp.write(chunk)
                            tmp.flush()
                        gcode_path = temporary_gcode_path
                    else:
                        logger.debug(f"No gcode inside {file_path}, skipping Spoolman deduction")
                        return
            except Exception as e:
                if temporary_gcode_path:
                    try:
                        os.unlink(temporary_gcode_path)
                    except OSError:
                        pass
                logger.debug(f"Could not extract gcode from {file_path}: {e}")
                return
        elif not file_path.lower().endswith(".gcode"):
            logger.debug(f"Unsupported file type for Spoolman deduction: {file_path}")
            return

        try:
            info = parse_gcode_filaments(gcode_path)
        finally:
            if temporary_gcode_path:
                try:
                    os.unlink(temporary_gcode_path)
                except OSError:
                    pass
        used_filaments = info.get("used_filaments", [])
        if not used_filaments:
            return

        total_weight_g = float(info.get("filament_used_g", 0))
        if total_weight_g <= 0:
            logger.debug(f"No filament weight in gcode for job #{job.get('id')}, skipping Spoolman deduction")
            return

        # Use per-filament weights when available (MMU gcode has per-slot values)
        per_weights = info.get("per_filament_weights_g", [])
        num_used = len(used_filaments)

        # Check if this is a Klipper/MMU printer with per-gate Spoolman spool IDs
        mmu_gate_map = {}  # gate_index -> spool_id
        tool_spool_map = {}  # tool_number -> spool
        printer = farm.get_printer(printer_name)
        if printer:
            state = printer.state
            mmu = getattr(state, "mmu", None)
            if mmu and isinstance(mmu, dict) and mmu.get("enabled") and mmu.get("gates"):
                for gate in mmu["gates"]:
                    spool_id = gate.get("spool_id", -1)
                    if spool_id > 0:
                        mmu_gate_map[gate.get("gate", -1)] = spool_id

            # Fallback: use persisted gate configs for any gate HH has cleared.
            # HH may reset gate_spool_id when a print finishes, so we fill gaps
            # from the farm's persistent gate config store.
            if mmu and isinstance(mmu, dict) and mmu.get("enabled"):
                for gate_idx, cfg in (farm._gate_configs.get(printer_name) or {}).items():
                    if gate_idx not in mmu_gate_map and cfg.get("spool_id", -1) > 0:
                        mmu_gate_map[gate_idx] = cfg["spool_id"]

            for tool in getattr(state, "klipper_tools", []) or []:
                tool_number = tool.get("tool_number")
                tool_name = tool.get("name")
                if tool_number is None or not tool_name:
                    continue
                spools = spoolman.get_spools_by_location(f"{printer_name}:{tool_name}") or []
                if spools:
                    tool_spool_map[int(tool_number)] = spools[0]

        if mmu_gate_map:
            # MMU printer: deduct from the specific spool assigned to each gate
            for filament_info in used_filaments:
                slot = filament_info.get("slot", -1)

                if per_weights and 0 <= slot < len(per_weights):
                    weight_g = per_weights[slot]
                else:
                    weight_g = total_weight_g / num_used

                if weight_g <= 0:
                    continue

                spool_id = mmu_gate_map.get(slot, -1)
                if spool_id > 0:
                    result = spoolman.use_spool(spool_id, use_weight=weight_g)
                    if result:
                        remaining = result.get("remaining_weight", "?")
                        logger.info(
                            f"Spoolman: deducted {weight_g:.1f}g from spool #{spool_id} "
                            f"(MMU gate {slot}), {remaining}g remaining"
                        )
                    else:
                        logger.warning(f"Spoolman: failed to deduct usage from spool #{spool_id} (MMU gate {slot})")
                else:
                    logger.debug(f"MMU gate {slot} has no Spoolman spool ID, skipping deduction")
        elif tool_spool_map:
            # Klipper toolchanger: Orca tool slots map to T numbers.
            for filament_info in used_filaments:
                slot = filament_info.get("slot", -1)

                if per_weights and 0 <= slot < len(per_weights):
                    weight_g = per_weights[slot]
                else:
                    weight_g = total_weight_g / num_used

                if weight_g <= 0:
                    continue

                spool = tool_spool_map.get(slot)
                if not spool:
                    logger.debug(f"Tool T{slot} has no Spoolman spool assignment, skipping deduction")
                    continue

                result = spoolman.use_spool(spool["id"], use_weight=weight_g)
                if result:
                    remaining = result.get("remaining_weight", "?")
                    logger.info(
                        f"Spoolman: deducted {weight_g:.1f}g from spool #{spool['id']} "
                        f"(tool T{slot}), {remaining}g remaining"
                    )
                else:
                    logger.warning(f"Spoolman: failed to deduct usage from spool #{spool['id']} (tool T{slot})")
        else:
            # Non-MMU path: try AMS per-tray assignment first, then location fallback
            ams_tray_map = farm._ams_tray_configs.get(printer_name) or {}
            # Build {tray_id: spool_id} from live state (slot == global tray id for BBL)
            if ams_tray_map:
                # AMS printer with per-tray Spoolman assignments
                for filament_info in used_filaments:
                    slot = filament_info.get("slot", -1)

                    if per_weights and 0 <= slot < len(per_weights):
                        weight_g = per_weights[slot]
                    else:
                        weight_g = total_weight_g / num_used

                    if weight_g <= 0:
                        continue

                    spool_id = ams_tray_map.get(slot, -1)
                    if spool_id > 0:
                        result = spoolman.use_spool(spool_id, use_weight=weight_g)
                        if result:
                            remaining = result.get("remaining_weight", "?")
                            logger.info(
                                f"Spoolman: deducted {weight_g:.1f}g from spool #{spool_id} "
                                f"(AMS tray {slot}), {remaining}g remaining"
                            )
                        else:
                            logger.warning(f"Spoolman: failed to deduct usage from spool #{spool_id} (AMS tray {slot})")
                    else:
                        logger.debug(f"AMS tray {slot} has no Spoolman spool ID, skipping deduction")
            else:
                # Fallback: use location-based spool matching
                # Get spools assigned to this printer (location = printer name)
                printer_spools = spoolman.get_spools_by_location(printer_name)
                if not printer_spools:
                    logger.debug(f"No Spoolman spools at location '{printer_name}', skipping usage deduction")
                    return

                # For each used filament slot, try to match a spool and deduct weight
                for filament_info in used_filaments:
                    slot = filament_info.get("slot", -1)

                    # Prefer per-slot weight; fall back to splitting total evenly
                    if per_weights and 0 <= slot < len(per_weights):
                        weight_g = per_weights[slot]
                    else:
                        weight_g = total_weight_g / num_used

                    if weight_g <= 0:
                        continue

                    material = (filament_info.get("type") or filament_info.get("material") or "").upper()

                    # Find the best matching spool at this printer
                    matched = None
                    for spool in printer_spools:
                        spool_material = (spool.get("filament", {}).get("material") or "").upper()
                        if material and spool_material == material:
                            matched = spool
                            break
                    # Fallback: use first available spool
                    if not matched and printer_spools:
                        matched = printer_spools[0]

                    if matched:
                        result = spoolman.use_spool(matched["id"], use_weight=weight_g)
                        if result:
                            remaining = result.get("remaining_weight", "?")
                            logger.info(
                                f"Spoolman: deducted {weight_g:.1f}g from spool #{matched['id']} "
                                f"({matched.get('filament', {}).get('name', '?')}), "
                                f"{remaining}g remaining"
                            )
                        else:
                            logger.warning(f"Spoolman: failed to deduct usage from spool #{matched['id']}")
    except Exception as e:
        logger.warning(f"Spoolman filament deduction failed for job #{job.get('id')}: {e}")


def cmd_run(args, config: dict):
    """Start the farm manager — connects to all printers and launches web UI."""
    printers = config.get("printers") or []
    farm = FarmManager(printers)
    queue_cfg = config.get("queue", {})
    queue = JobQueue(
        db_path=queue_cfg.get("db_path", "./data/farm.db"),
        upload_dir=queue_cfg.get("upload_dir", "./uploads"),
    )
    # Reconcile configuration edits made while the service was stopped. An
    # orphan cannot receive completion telemetry and would block updates forever.
    queue.fail_orphaned_jobs(printer["name"] for printer in printers)

    library = FileLibrary(
        db_path=queue_cfg.get("db_path", "./data/farm.db"),
        storage_dir=queue_cfg.get("upload_dir", "./uploads"),
    )
    library.backfill_from_jobs()

    # Load persisted MMU gate configs so spool/material/color assignments survive
    # Happy Hare clearing its state after a print completes.
    farm.load_gate_configs(queue)
    farm.load_ams_tray_configs(queue)
    farm.load_plate_states(queue)

    # Connect to all printers (if any defined)
    if printers:
        print(f"Connecting to {len(printers)} printers...")
        results = farm.connect_all(timeout=10)
        for name, ok in results.items():
            status = "OK" if ok else "FAILED"
            print(f"  [{status}] {name}")
        connected = sum(1 for v in results.values() if v)
        print(f"\n{connected}/{len(results)} printers online\n")
    else:
        print("No printers configured — dashboard will start without printer connections.")
        print("Add printers to config/config.yaml and restart.\n")

    # Start web UI
    web_cfg = config.get("web", {})
    host = _resolve_web_bind(web_cfg)
    port = web_cfg.get("port", 5000)

    # Camera manager — auto-start cameras for connected printers
    camera_mgr = CameraManager()
    if printers:
        for cfg in printers:
            name = cfg.get("name")
            p = farm.get_printer(name)
            if p and p.is_connected():
                printer_type = cfg.get("type", "bambulab").lower()
                if printer_type == "klipper":
                    camera_url = cfg.get("camera_url", "")
                    if not camera_url:
                        # Auto-detect from Moonraker
                        try:
                            import requests as _requests
                            base = f"http://{cfg['host']}:{cfg.get('moonraker_port', 7125)}"
                            resp = _requests.get(f"{base}/server/webcams/list", timeout=5)
                            if resp.status_code == 200:
                                webcams = resp.json().get("result", {}).get("webcams", [])
                                for wc in webcams:
                                    camera_url = wc.get("stream_url") or wc.get("snapshot_url") or ""
                                    if camera_url:
                                        if camera_url.startswith("/"):
                                            camera_url = f"http://{cfg['host']}{camera_url}"
                                        break
                        except Exception:
                            pass
                    if camera_url:
                        camera_mgr.start_http_camera(name, camera_url)
                else:
                    camera_mgr.start_camera(
                        name,
                        cfg["host"],
                        cfg["access_code"],
                        cfg.get("camera_port", 6000),
                        (cfg.get("tls_fingerprints") or {}).get("camera", ""),
                    )

    # Spoolman integration (optional)
    spoolman = None
    spoolman_cfg = config.get("spoolman", {})
    spoolman_url = spoolman_cfg.get("url", "")
    if spoolman_url:
        spoolman = SpoolmanClient(spoolman_url)
        info = spoolman.info()
        if info:
            print(f"Spoolman connected: {spoolman_url} (v{info.get('version', '?')})")
        else:
            print(f"WARNING: Spoolman configured but unreachable at {spoolman_url}")

    # Virtual printers — start first so DHCP IPs are known before web app init
    vp_manager = VirtualPrinterManager()
    uploads_dir = queue_cfg.get("upload_dir", "./uploads")
    vp_manager.start_all(printers, farm, queue, uploads_dir, file_library=library)

    obico_mgr = BambuObicoManager(
        farm, camera_mgr, obico_state_directory(queue_cfg),
    )
    for cfg in printers:
        if cfg.get("type", "bambulab").lower() != "klipper" and cfg.get("obico"):
            try:
                obico_mgr.configure(cfg["name"], cfg["obico"])
            except ValueError:
                logger.warning("[%s] Invalid Bambu Obico configuration; check integration settings", cfg["name"])
                farm.get_printer(cfg["name"]).set_obico_status({
                    "connected": False, "error": "Invalid Obico settings; open Settings → Integrations",
                })

    app = create_app(farm, queue, camera_manager=camera_mgr,
                     admin_api_key=web_cfg.get("admin_api_key", ""),
                     admin_password=web_cfg.get("admin_password", ""),
                     config=config, file_library=library,
                     spoolman_client=spoolman,
                     vp_manager=vp_manager, obico_manager=obico_mgr)
    if web_cfg.get("auth_enabled", True) is False:
        logger.warning("Login is DISABLED (single-user mode): anyone who can reach the "
                       "dashboard has full staff access. Turn it back on in Settings.")
    start_web_server(app, host=host, port=port)
    print(f"Dashboard: http://{host}:{port}")

    # Notifications
    notifier = NotificationManager(config)
    if config.get("notifications", {}).get("enabled"):
        print("Notifications enabled")

    pool_cfg = config.get("pool", {})
    if pool_cfg.get("enabled"):
        print(f"Printer pool enabled: {pool_cfg.get('printers', [])}\n")

    print("=== Farm Manager Running ===")
    print("Press Ctrl+C to stop\n")

    def signal_handler(sig, frame):
        print("\nShutting down...")
        obico_mgr.stop_all()
        vp_manager.stop_all()
        camera_mgr.stop_all()
        farm.disconnect_all()
        summary = farm.get_farm_summary()
        print(f"Disconnected {summary['total']} printers")
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Track previous printer status per job to detect transitions (e.g. RUNNING → PAUSED)
    _job_prev_status = {}
    _job_prev_pause_reason = {}
    _pool_dispatching = set()
    _pool_dispatch_lock = threading.Lock()
    web_services = app.extensions["print_farm"]

    def _dispatch_pool_job(job_id, printer_name):
        """Claim and send one pool job without blocking farm monitoring."""
        try:
            if not queue.assign_job(job_id, printer_name):
                logger.info("Pool dispatch claim lost: job #%s", job_id)
                return
            logger.info("Pool dispatch: job #%s -> %s", job_id, printer_name)
            web_services["send_job"](job_id, printer_name)
        except Exception:
            logger.exception("Pool dispatch failed for job #%s on %s", job_id, printer_name)
        finally:
            with _pool_dispatch_lock:
                _pool_dispatching.discard(printer_name)

    def _get_error_reason(state):
        """Extract a human-readable error reason from printer state."""
        parts = []
        if getattr(state, "error_message", ""):
            parts.append(state.error_message)
        if state.print_error and state.print_error != 0:
            parts.append(f"error code 0x{state.print_error:08X}")
        if state.hms:
            for h in state.hms[:3]:
                if isinstance(h, dict):
                    msg = h.get("msg", h.get("description", ""))
                    if msg:
                        parts.append(msg)
        return "; ".join(parts) if parts else ""

    def _get_pause_reason(state):
        if getattr(state, "error_message", ""):
            return state.error_message
        """Extract a human-readable pause reason from printer state."""
        from .bambu_client import PrintStatus
        if state.status == PrintStatus.PAUSE_FILAMENT:
            return "Filament runout or tangle"
        if state.print_error and state.print_error != 0:
            return f"Error code 0x{state.print_error:08X}"
        if state.hms:
            for h in state.hms[:3]:
                if isinstance(h, dict):
                    msg = h.get("msg", h.get("description", ""))
                    if msg:
                        return msg
        return ""

    next_queue_cleanup = 0.0

    # Main loop — handles pool auto-dispatch and print completion tracking
    try:
        while True:
            if time.monotonic() >= next_queue_cleanup:
                try:
                    queue.clear_expired_jobs(config.get("ui", {}).get("job_auto_clear_days", 0))
                except Exception:
                    logger.exception("Automatic job queue cleanup failed")
                next_queue_cleanup = time.monotonic() + 60

            # Flag build plates that need clearing after a print ends.
            try:
                farm.update_plate_states()
            except Exception:
                logger.exception("Build plate state update failed")

            # Pool auto-dispatch: send unassigned jobs to idle pool printers
            pool_cfg = config.get("pool", {})
            if pool_cfg.get("enabled"):
                pool_list = pool_cfg.get("printers", [])
                with _pool_dispatch_lock:
                    idle_printers = [
                        p for p in farm.get_idle_printers()
                        if p in pool_list and p not in _pool_dispatching
                    ]
                if idle_printers:
                    queued = queue.get_queued_jobs()
                    for job in queued:
                        if not idle_printers:
                            break
                        # Only auto-dispatch unassigned jobs (from generic port)
                        if job.get("printer_name"):
                            continue
                        printer_name = idle_printers.pop(0)
                        with _pool_dispatch_lock:
                            _pool_dispatching.add(printer_name)
                        threading.Thread(
                            target=_dispatch_pool_job,
                            args=(job["id"], printer_name),
                            daemon=True,
                            name=f"pool-dispatch-{printer_name}",
                        ).start()

            # Check for completed prints (only jobs in 'printing' state, not 'uploading')
            active = queue.get_active_jobs()
            for job in active:
                if job["status"] != "printing":
                    continue
                if job["printer_name"]:
                    printer = farm.get_printer(job["printer_name"])
                    if printer and printer.is_connected():
                        state = printer.state
                        from .bambu_client import PrintStatus
                        from datetime import datetime, timezone

                        # Grace period: ignore printer status briefly after job
                        # enters 'printing'. The printer needs time to transition
                        # from its old state (e.g. FAILED) to RUNNING for the new job.
                        started = job.get("started_at")
                        age = None
                        if started:
                            if isinstance(started, str):
                                started = datetime.fromisoformat(started)
                            age = (datetime.now(timezone.utc) - started).total_seconds()
                            if age < PRINT_START_GRACE_SECONDS:
                                continue

                        job_key = job["id"]
                        fname = job.get("original_name", job["filename"])
                        pname = job["printer_name"]

                        if state.status == PrintStatus.FINISH:
                            queue.mark_completed(job_key)
                            logger.info(f"Job #{job_key} completed on {pname}")
                            if spoolman:
                                _deduct_filament_usage(spoolman, job, farm)
                            notifier.notify(
                                "print_completed",
                                f"Print Completed — {fname}",
                                f"Job #{job_key} finished on {pname}.\nFile: {fname}",
                            )
                        elif state.status == PrintStatus.FAILED:
                            farm.reset_failure_timer(pname)
                            queue.mark_failed(job_key)
                            reason = _get_error_reason(state)
                            subj = f"Print Failed — {fname}"
                            if reason:
                                subj += f" ({reason})"
                            logger.warning(f"Job #{job_key} failed on {pname}")
                            notifier.notify(
                                "print_failed", subj,
                                f"Job #{job_key} failed on {pname}.\nFile: {fname}\nReason: {reason or 'Unknown'}",
                            )
                        elif (
                            state.status == PrintStatus.IDLE
                            and state.gcode_state == "cancelled"
                            and farm.get_printer_type(pname) == "klipper"
                        ):
                            if state.error_message:
                                # Blocked by a macro (e.g. a print-area safety
                                # check) before or while starting.
                                queue.mark_failed(job_key)
                                reason = state.error_message
                                logger.warning(f"Job #{job_key} failed on {pname}: {reason}")
                                notifier.notify(
                                    "print_failed",
                                    f"Print Failed — {fname} ({reason})",
                                    f"Job #{job_key} failed on {pname}.\nFile: {fname}\nReason: {reason}",
                                )
                                _job_prev_status[job_key] = state.status
                                continue
                            # Cancelled at the printer (Mainsail, KlipperScreen,
                            # CANCEL_PRINT) with no error behind it.
                            queue.cancel_job(job_key)
                            logger.info(f"Job #{job_key} was cancelled on {pname}")
                            notifier.notify(
                                "print_failed",
                                f"Print Cancelled — {fname}",
                                f"Job #{job_key} was cancelled on {pname}.\nFile: {fname}",
                            )
                        elif (
                            state.status == PrintStatus.IDLE
                            and int(state.mc_percent or 0) <= 0
                            and not state.subtask_name
                        ):
                            queue.mark_failed(job_key)
                            logger.warning(
                                f"Job #{job_key} never started on {pname}: "
                                f"printer stayed idle for {int(age or 0)}s"
                            )
                            notifier.notify(
                                "print_failed",
                                f"Print Did Not Start — {fname}",
                                f"Job #{job_key} did not start on {pname}.\n"
                                f"File: {fname}\n"
                                "Reason: Printer stayed idle after the start command.",
                            )
                        elif state.status in (PrintStatus.PAUSED, PrintStatus.PAUSE_FILAMENT):
                            prev = _job_prev_status.get(job_key)
                            reason = _get_pause_reason(state)
                            if pause_alert_changed(prev, _job_prev_pause_reason.get(job_key), reason):
                                subj = f"Print Paused — {fname}"
                                if reason:
                                    subj += f" ({reason})"
                                logger.info(f"Job #{job_key} paused on {pname}")
                                notifier.notify(
                                    "print_paused", subj,
                                    f"Job #{job_key} paused on {pname}.\nFile: {fname}\nReason: {reason or 'User paused'}",
                                )
                            _job_prev_pause_reason[job_key] = reason

                        _job_prev_status[job_key] = state.status

            # Clean up tracked status for jobs no longer active
            active_ids = {j["id"] for j in active}
            for jid in list(_job_prev_status):
                if jid not in active_ids:
                    del _job_prev_status[jid]
                    _job_prev_pause_reason.pop(jid, None)

            time.sleep(5)
    except KeyboardInterrupt:
        signal_handler(None, None)


def cmd_status(args, config: dict):
    """Check connectivity to all printers."""
    print("=== The Print Farm — Status ===\n")

    printers = config.get("printers") or []
    if not printers:
        print("No printers configured in config/config.yaml")
        return

    farm = FarmManager(printers)
    results = farm.connect_all(timeout=5)

    for name, ok in results.items():
        printer = farm.get_printer(name)
        if ok:
            time.sleep(2)  # Wait for initial status
            s = printer.state
            print(f"[{name}] CONNECTED")
            print(f"  Status: {s.status.value}")
            if s.subtask_name:
                print(f"  Job: {s.subtask_name} ({s.mc_percent}%)")
                print(f"  Layer: {s.layer_num}/{s.total_layers} | ETA: {s.mc_remaining_time}min")
            print(f"  Temps — Nozzle: {s.nozzle_temper:.1f}/{s.nozzle_target_temper:.1f}°C | "
                  f"Bed: {s.bed_temper:.1f}/{s.bed_target_temper:.1f}°C | "
                  f"Chamber: {s.chamber_temper:.1f}°C")
            if s.nozzle_diameter:
                print(f"  Nozzle: {s.nozzle_diameter}mm {s.nozzle_type}")
            print(f"  WiFi: {s.wifi_signal} | Speed: {s.spd_mag}%")
        else:
            print(f"[{name}] OFFLINE — Check IP and access code")
        print()

    farm.disconnect_all()


def main():
    parser = argparse.ArgumentParser(
        prog="print-farm",
        description="The Print Farm — manage BambuLab and Klipper printers",
    )
    parser.add_argument(
        "-c", "--config",
        # Must match the path the web UI saves to (src/web.py reads FARM_CONFIG),
        # otherwise dashboard changes are silently lost on the next restart.
        default=os.environ.get("FARM_CONFIG", "config/config.yaml"),
        help="Path to config file (default: $FARM_CONFIG, else config/config.yaml)",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")
    subparsers.add_parser("run", help="Start the farm manager (default)")
    subparsers.add_parser("status", help="Check connectivity to all printers")

    args = parser.parse_args()

    config = load_config(args.config)
    try:
        if migrate_api_keys(config):
            save_yaml_config(args.config, config)
            print("Migrated API credentials: existing Orca key preserved; new administrator key generated.")
    except (OSError, ValueError) as exc:
        parser.error(f"Could not prepare API credentials: {exc}")
    setup_logging(config)

    if args.command == "status":
        cmd_status(args, config)
    else:
        cmd_run(args, config)


if __name__ == "__main__":
    main()
