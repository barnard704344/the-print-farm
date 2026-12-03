"""
Flask Web Server + REST API for The Print Farm.

Provides a dashboard and API endpoints to monitor printers,
manage the job queue, and control individual printers.
"""

import json
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import wraps
from urllib.parse import urlsplit

from itsdangerous import BadSignature, URLSafeSerializer
from flask import Flask, Response, g, jsonify, render_template, request, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from .config_store import load_config as load_yaml_config, save_config as save_yaml_config, update_config
from .access_requests import AccessRequests
from .discovery import discover_printers, scan_subnet, get_local_subnets, test_bambu_connection, test_klipper_connection, scan_moonraker_port
from .printer_models import printer_model_details
from .job_names import printer_file_name
from .gcode_to_3mf import wrap_gcode_as_3mf, parse_gcode_filaments, parse_gcode_model_name
from .ldap_auth import authenticate_user, test_ad_connection, lookup_user
from .file_library import parse_gcode_metadata
from .file_validation import InvalidPrintFile, validate_print_file
from .image_validation import save_normalized_image
from .api_v1 import create_api_v1
from .farm_manager import create_printer_client

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {"gcode", "3mf"}
MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024
PRINTER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()-]{0,63}$")


def _load_or_create_secret_key(config):
    """Keep Flask sessions valid across service restarts."""
    configured = (
        os.environ.get("THE_PRINT_FARM_SECRET_KEY")
        or os.environ.get("FLASK_SECRET_KEY")
        or config.get("web", {}).get("secret_key")
        or config.get("secret_key")
    )
    if configured:
        return configured

    secret_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "flask_secret.key"))
    try:
        if os.path.exists(secret_path):
            with open(secret_path, "r", encoding="utf-8") as fh:
                existing = fh.read().strip()
            if existing:
                return existing

        os.makedirs(os.path.dirname(secret_path), exist_ok=True)
        secret = secrets.token_hex(32)
        with open(secret_path, "w", encoding="utf-8") as fh:
            fh.write(secret + "\n")
        os.chmod(secret_path, 0o600)
        return secret
    except OSError as exc:
        logger.warning("Unable to persist Flask secret key: %s", exc)
        return secrets.token_hex(32)


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _valid_printer_name(name: str) -> bool:
    return bool(PRINTER_NAME_RE.fullmatch(name))


def _save_valid_thumbnail(upload, destination: str) -> None:
    """Decode and rewrite a small uploaded image so active content is discarded."""
    payload = upload.stream.read(MAX_THUMBNAIL_BYTES + 1)
    save_normalized_image(
        payload,
        destination,
        max_bytes=MAX_THUMBNAIL_BYTES,
    )


def create_app(farm_manager, job_queue, camera_manager=None, admin_api_key=None, admin_password=None, config=None, file_library=None, spoolman_client=None, vp_manager=None, obico_manager=None):
    """Create the Flask app with references to farm manager, job queue, and camera manager."""
    if config is None:
        config = {}
    app_config = config
    failure_timeout_minutes = max(
        0.0, float(app_config.get("ui", {}).get("failed_printer_timeout_minutes", 5))
    )
    if hasattr(farm_manager, "set_failure_timeout"):
        farm_manager.set_failure_timeout(failure_timeout_minutes * 60)

    app = Flask(
        __name__,
        template_folder=os.path.join(os.path.dirname(__file__), "..", "templates"),
        static_folder=os.path.join(os.path.dirname(__file__), "..", "static"),
    )
    web_config = app_config.get("web", {})
    # An explicit browser-facing origin supports TLS termination upstream
    # without trusting client-supplied X-Forwarded-* headers.
    public_origin = str(web_config.get("public_origin") or "").strip().rstrip("/")
    public_origin_parts = urlsplit(public_origin)
    if public_origin and (
        public_origin_parts.scheme not in {"http", "https"}
        or not public_origin_parts.hostname
        or public_origin_parts.username is not None
        or public_origin_parts.password is not None
        or public_origin_parts.path
        or public_origin_parts.query
        or public_origin_parts.fragment
    ):
        raise ValueError("web.public_origin must be an http(s) origin without a path")
    orca_upload_key = str(web_config.get("orca_api_key") or "")
    max_upload_mb = max(1, min(int(web_config.get("max_upload_mb", 1024)), 4096))
    app.config["MAX_CONTENT_LENGTH"] = max_upload_mb * 1024 * 1024
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(web_config.get("session_cookie_secure", False)),
        PERMANENT_SESSION_LIFETIME=12 * 60 * 60,
    )
    app.secret_key = _load_or_create_secret_key(app_config)
    orca_credentials = URLSafeSerializer(
        app.secret_key, salt="orca-upload-user-v1:" + orca_upload_key,
    )
    config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
    login_attempts = defaultdict(deque)
    login_attempts_lock = threading.Lock()
    login_window_seconds = 300
    max_login_attempts = 5

    credentials_migrated = False
    for local_user in app_config.get("local_users") or []:
        if "password" in local_user:
            local_user["password_hash"] = generate_password_hash(str(local_user.pop("password")))
            credentials_migrated = True
    legacy_web_password = app_config.get("web", {}).get("admin_password")
    if legacy_web_password:
        app_config["web"]["admin_password_hash"] = generate_password_hash(str(legacy_web_password))
        app_config["web"].pop("admin_password", None)
        credentials_migrated = True
    if credentials_migrated:
        try:
            save_yaml_config(config_path, app_config)
            logger.info("Migrated plaintext local credentials to password hashes")
        except OSError as exc:
            logger.error("Could not persist password-hash migration: %s", exc)

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob: http: https:; "
            "connect-src 'self' http: https:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'self'; "
            "frame-ancestors 'none'; form-action 'self'",
        )
        return response

    # Full config reference for AD settings management
    _vp_manager = vp_manager  # VirtualPrinterManager, may be None
    prefix = os.environ.get("APP_PREFIX", "/the-print-farm")

    def _get_ad_config():
        return app_config.get("active_directory", {})

    def _ad_enabled():
        return _get_ad_config().get("enabled", False)

    def _get_student_access_config():
        return app_config.get("student_access", {})

    access_request_lock = threading.RLock()
    access_request_store = None

    def _access_requests():
        nonlocal access_request_store
        with access_request_lock:
            if access_request_store is None:
                access_request_store = AccessRequests(getattr(
                    job_queue, "db_path", app_config.get("queue", {}).get("db_path", "data/farm.db")
                ))
            return access_request_store

    def _normalise_access_name(value):
        return re.sub(r"\s+", " ", str(value or "").strip()).lower()

    def _access_entries(values):
        if not isinstance(values, list):
            return set()
        return {_normalise_access_name(v) for v in values if _normalise_access_name(v)}

    def _current_access_names():
        names = {
            _normalise_access_name(session.get("username", "")),
            _normalise_access_name(session.get("display_name", "")),
        }
        return {n for n in names if n}

    def _current_user_in_entries(values):
        entries = _access_entries(values)
        return bool(entries and _current_access_names().intersection(entries))

    def _is_student_banned():
        if is_admin():
            return False
        return _current_user_in_entries(_get_student_access_config().get("banlist", []))

    def has_print_access():
        if is_admin() or _check_admin_api_key():
            return True
        if not is_authenticated() or session.get("role") != "student":
            return False
        access = _get_student_access_config()
        if _current_user_in_entries(access.get("banlist", [])):
            return False
        return _current_user_in_entries(access.get("allowlist", []))

    def is_queue_operator():
        """Approved (allowlisted, not banned) students may work on the shared queue."""
        if is_admin() or _check_admin_api_key():
            return False
        return session.get("role") == "student" and has_print_access()

    def _print_access_denied_response():
        if not is_authenticated() and not _check_admin_api_key():
            return jsonify({"error": "Login required"}), 401
        if _is_student_banned():
            return jsonify({"error": "Print access has been removed for this student"}), 403
        return jsonify({"error": "Student print access has not been approved"}), 403

    def _is_staff_only_printer(printer_name):
        """Check if a printer is restricted to staff only."""
        for p in app_config.get("printers", []):
            if p.get("name") == printer_name:
                return p.get("staff_only", False)
        return False

    def _printer_availability_error(printer_name):
        printer = farm_manager.get_printer(printer_name)
        if not printer:
            return f"Printer '{printer_name}' not found", 404
        if not printer.is_connected():
            return f"Printer '{printer_name}' is not connected", 409
        status = (
            farm_manager.get_effective_status(printer_name)
            if hasattr(farm_manager, "get_effective_status")
            else getattr(getattr(printer, "state", None), "status", None)
        )
        status_value = getattr(status, "value", str(status or "")).upper()
        if status_value not in ("IDLE", "FINISH"):
            return f"Printer '{printer_name}' is not idle ({status_value or 'unknown'})", 409
        if hasattr(farm_manager, "plate_needs_clearing") and farm_manager.plate_needs_clearing(printer_name):
            return (
                f"The build plate on '{printer_name}' has not been confirmed clear. "
                "Remove the last print, then press 'Plate cleared' on the printer card.",
                409,
            )
        if any(j.get("printer_name") == printer_name for j in job_queue.get_active_jobs()):
            return f"Printer '{printer_name}' already has an active job", 409
        return None

    def _save_config():
        """Write the current app_config to the YAML file."""
        save_yaml_config(config_path, app_config)

    def _next_orca_port():
        """Return the next available OrcaSlicer port (starting at 5001)."""
        used = {p.get("orca_port") for p in app_config.get("printers", []) if p.get("orca_port")}
        port = 5001
        while port in used:
            port += 1
        return port

    def _local_ipv4_addresses():
        """Return IPv4 addresses currently bound on this host."""
        addresses = set()
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip and not ip.startswith("127."):
                    addresses.add(ip)
        except Exception:
            pass
        try:
            result = subprocess.run(
                ["ip", "-o", "-4", "addr", "show"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            for match in re.finditer(r"\binet\s+([0-9.]+)/", result.stdout):
                ip = match.group(1)
                if ip and not ip.startswith("127."):
                    addresses.add(ip)
        except Exception:
            pass
        return addresses

    def _local_ipv4_networks():
        """Return canonical non-loopback IPv4 networks attached to this host."""
        networks = []
        try:
            result = subprocess.run(
                ["ip", "-o", "-4", "addr", "show"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            for value in re.findall(r"\binet\s+([0-9.]+/[0-9]+)", result.stdout):
                interface = ipaddress.ip_interface(value)
                if interface.ip.is_loopback:
                    continue
                network = str(interface.network)
                if network not in networks:
                    networks.append(network)
        except Exception:
            pass
        return networks

    def _filter_discovery_results(printers):
        """Hide configured printers and this host's virtual Bambu endpoints."""
        configured_serials = {
            str(p.get("serial", "")).strip()
            for p in app_config.get("printers", [])
            if str(p.get("serial", "")).strip()
        }
        configured_hosts = {
            str(p.get("host", "")).strip()
            for p in app_config.get("printers", [])
            if str(p.get("host", "")).strip()
        }
        local_ips = _local_ipv4_addresses()
        filtered = []
        for p in printers:
            host = str(p.get("host", "")).strip()
            serial = str(p.get("serial", "")).strip()
            if host in local_ips:
                continue
            if host in configured_hosts:
                continue
            if serial and serial in configured_serials:
                continue
            filtered.append(p)
        return filtered

    def _printer_config(name):
        """Return a configured printer by name without exposing its secrets."""
        return next(
            (p for p in (app_config.get("printers") or []) if p.get("name") == name),
            None,
        )

    def _scan_subnet_prefixes(value):
        """Expand a small IPv4 network into the /24 prefixes scanners use."""
        value = str(value or "").strip()
        if not value:
            return []
        candidate = value if "/" in value else (
            value + ".0/24" if value.count(".") == 2 else value + "/24"
        )
        network = ipaddress.ip_network(candidate, strict=False)
        if network.version != 4 or not 21 <= network.prefixlen <= 24:
            raise ValueError(
                "Scan subnet must be an IPv4 /21 to /24, such as 10.136.32.0/21"
            )
        return [
            ".".join(str(subnet.network_address).split(".")[:3])
            for subnet in network.subnets(new_prefix=24)
        ]

    def _configured_scan_subnets():
        """Return configured printer VLANs expanded to scanner /24 prefixes."""
        values = (app_config.get("discovery") or {}).get("scan_subnets") or []
        if isinstance(values, str):
            values = [values]
        prefixes = []
        for value in values:
            try:
                prefixes.extend(_scan_subnet_prefixes(value))
            except ValueError as exc:
                logger.warning("Ignoring invalid discovery.scan_subnets entry %r: %s", value, exc)
        return list(dict.fromkeys(prefixes))

    def _normalise_scan_subnets(values):
        """Validate and canonicalise saved discovery networks."""
        if not isinstance(values, list):
            raise ValueError("VLAN ranges must be a list")
        networks = []
        expanded_count = 0
        for value in values:
            value = str(value or "").strip()
            if not value:
                continue
            candidate = value if "/" in value else (
                value + ".0/24" if value.count(".") == 2 else value + "/24"
            )
            try:
                network = ipaddress.ip_network(candidate, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid VLAN range '{value}': {exc}") from exc
            if network.version != 4 or not 21 <= network.prefixlen <= 24:
                raise ValueError(
                    f"VLAN range '{value}' must be an IPv4 /21 to /24"
                )
            canonical = str(network)
            if canonical in networks:
                continue
            expanded_count += 1 << (24 - network.prefixlen)
            if expanded_count > 32:
                raise ValueError(
                    "Configured VLAN ranges may cover at most 32 /24 networks"
                )
            networks.append(canonical)
        return networks

    def _run_privileged_helper(*args, timeout=90):
        """Run one validated deployment operation through the fixed helper."""
        helper = os.environ.get(
            "FARM_PRIVILEGED_HELPER",
            "/usr/local/sbin/the-print-farm-helper",
        )
        if not os.path.isfile(helper) or not os.access(helper, os.X_OK):
            raise RuntimeError("Privileged helper is not installed; rerun setup.sh")
        command = [helper, *[str(arg) for arg in args]]
        if os.geteuid() != 0:
            sudo = shutil.which("sudo")
            if not sudo:
                raise RuntimeError("sudo is required to run the privileged helper")
            command = [sudo, "-n", *command]
        result = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout,
            text=True,
            check=False,
        )
        output = (result.stdout + result.stderr).strip()
        if result.returncode != 0:
            raise RuntimeError(output or "Privileged helper operation failed")
        return result.stdout.strip()

    def _create_orca_vhost(printer_name, port):
        """Create an Apache VirtualHost for a per-printer OrcaSlicer port."""
        try:
            _run_privileged_helper("orca-upsert", printer_name, int(port))
            logger.info(f"Created Apache vhost for {printer_name} on port {port}")
            return True
        except Exception as e:
            logger.error(f"Failed to create Apache vhost for {printer_name}: {e}")
            return False

    def _remove_orca_vhost(printer_name, port):
        """Remove the Apache VirtualHost for a printer."""
        try:
            _run_privileged_helper("orca-remove", printer_name)
            logger.info(f"Removed Apache vhost for {printer_name}")
            return True
        except Exception as e:
            logger.error(f"Failed to remove Apache vhost for {printer_name}: {e}")
            return False

    def is_admin():
        """True when user has staff role (AD) or legacy admin session."""
        return session.get("role") == "staff" or session.get("admin") is True

    def is_authenticated():
        """True when user is logged in with any role."""
        return session.get("role") in ("staff", "student") or session.get("admin") is True

    def admin_required(f):
        """Require staff / legacy admin role, or a valid API key."""
        @wraps(f)
        def decorated(*args, **kwargs):
            if not is_admin() and not _check_admin_api_key():
                return jsonify({"ok": False, "error": "Admin login required", "message": "Admin login required"}), 403
            return f(*args, **kwargs)
        return decorated

    def staff_session_required(f):
        """Require an authenticated staff session for deployment-sensitive actions."""
        @wraps(f)
        def decorated(*args, **kwargs):
            if not is_admin():
                return jsonify({
                    "ok": False,
                    "error": "Staff login required",
                    "message": "Staff login required",
                }), 403
            return f(*args, **kwargs)
        return decorated

    def authenticated_session_required(f):
        """Require a logged-in student or staff browser session."""
        @wraps(f)
        def decorated(*args, **kwargs):
            if not is_authenticated():
                return jsonify({
                    "ok": False,
                    "error": "Login required",
                    "message": "Login required",
                }), 401
            return f(*args, **kwargs)
        return decorated

    def _check_admin_api_key():
        """Check the hidden administrator integration key."""
        if not admin_api_key:
            return False
        return secrets.compare_digest(
            request.headers.get("X-Api-Key", ""),
            str(admin_api_key),
        )

    # ── Single-user mode (login disabled) ─────────────────
    # Small farms with one operator can turn login off. Every visitor is then
    # treated as the staff admin, so all existing permission checks pass
    # unchanged. Sessions created this way are marked and dropped as soon as
    # login is turned back on.
    SINGLE_USER_SESSION = {
        "role": "staff",
        "admin": True,
        "username": "admin",
        "display_name": "Admin",
        "auth_bypass": True,
    }

    def auth_disabled():
        return (app_config.get("web") or {}).get("auth_enabled", True) is False

    @app.before_request
    def apply_auth_mode():
        if auth_disabled():
            if not session.get("auth_bypass"):
                session.clear()
                session.update(SINGLE_USER_SESSION)
                session.permanent = True
        elif session.get("auth_bypass"):
            session.clear()
        return None

    def _staff_login_available(cfg=None):
        """True when someone could still sign in as staff with login enabled."""
        cfg = cfg if cfg is not None else app_config
        for user in cfg.get("local_users") or []:
            if user.get("role", "staff") == "staff" and (user.get("password_hash") or user.get("password")):
                return True
        web = cfg.get("web") or {}
        if web.get("admin_password_hash") or admin_password:
            return True
        return bool((cfg.get("active_directory") or {}).get("enabled"))

    @app.before_request
    def reject_cross_site_state_changes():
        """Block browser CSRF while leaving API-key integrations unaffected."""
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        if _check_admin_api_key():
            return None
        if request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            return jsonify({"ok": False, "error": "Cross-site request rejected", "message": "Cross-site request rejected"}), 403
        origin = request.headers.get("Origin")
        if origin:
            expected = {request.host_url.rstrip("/")}
            # Only use the configured external origin for its own host. Keep
            # direct LAN access working and reject unrelated browser origins.
            if public_origin and public_origin_parts.netloc.lower() == request.host.lower():
                expected.add(public_origin)
            if origin.rstrip("/") not in expected:
                return jsonify({"ok": False, "error": "Request origin rejected", "message": "Request origin rejected"}), 403
        return None

    def login_required(f):
        """Require any authenticated user (student or staff), or a valid API key."""
        @wraps(f)
        def decorated(*args, **kwargs):
            if not is_authenticated() and not _check_admin_api_key():
                return jsonify({"ok": False, "error": "Login required", "message": "Login required"}), 401
            return f(*args, **kwargs)
        return decorated

    def print_access_required(f):
        """Require staff/admin/API key or an approved student account."""
        @wraps(f)
        def decorated(*args, **kwargs):
            if not has_print_access():
                return _print_access_denied_response()
            return f(*args, **kwargs)
        return decorated

    def _is_job_owner(job):
        """True when the current user submitted this job."""
        uname = session.get("username", "")
        return uname and job.get("submitted_by") == uname

    def owner_or_admin_required(f):
        """Require admin OR ownership of the job (job_id must be a route param)."""
        @wraps(f)
        def decorated(*args, **kwargs):
            if is_admin() or _check_admin_api_key():
                return f(*args, **kwargs)
            if not is_authenticated():
                return jsonify({"error": "Login required"}), 401
            if not has_print_access():
                return _print_access_denied_response()
            job_id = kwargs.get("job_id")
            if job_id:
                job = job_queue.get_job(job_id)
                if job and _is_job_owner(job):
                    return f(*args, **kwargs)
            return jsonify({"error": "Not authorised"}), 403
        return decorated

    def queue_operator_or_owner_required(f):
        """Owner/admin access, plus approved students for jobs still in the queue.

        Queue operators may view, send, or cancel any queued job that is not
        tied to a staff-only printer. Jobs already printing stay owner/staff only.
        """
        @wraps(f)
        def decorated(*args, **kwargs):
            if is_admin() or _check_admin_api_key():
                return f(*args, **kwargs)
            if not is_authenticated():
                return jsonify({"error": "Login required"}), 401
            if not has_print_access():
                return _print_access_denied_response()
            job_id = kwargs.get("job_id")
            job = job_queue.get_job(job_id) if job_id else None
            if job and _is_job_owner(job):
                return f(*args, **kwargs)
            if (
                job
                and is_queue_operator()
                and job.get("status") == "queued"
                and not _is_staff_only_printer(job.get("printer_name") or "")
            ):
                return f(*args, **kwargs)
            return jsonify({"error": "Not authorised"}), 403
        return decorated

    def _has_active_job_on_printer(printer_name):
        """True when the current user has an active job on the given printer."""
        uname = session.get("username", "")
        if not uname:
            return False
        for job in job_queue.get_active_jobs():
            if job.get("printer_name") == printer_name and job.get("submitted_by") == uname:
                return True
        return False

    def printer_owner_or_admin_required(f):
        """Require admin OR having an active job on the printer (name must be a route param)."""
        @wraps(f)
        def decorated(*args, **kwargs):
            if is_admin() or _check_admin_api_key():
                return f(*args, **kwargs)
            if not is_authenticated():
                return jsonify({"error": "Login required"}), 401
            name = kwargs.get("name")
            if name and (_has_active_job_on_printer(name) or _can_operate_printer(name)):
                return f(*args, **kwargs)
            return jsonify({"error": "Not authorised"}), 403
        return decorated

    def _can_operate_printer(name):
        """Approved students may operate printers that are not staff-only."""
        return bool(
            name
            and is_queue_operator()
            and farm_manager.get_printer(name)
            and not _is_staff_only_printer(name)
        )

    def printer_control_required(f):
        """Staff, or an approved student on a printer that is not staff-only."""
        @wraps(f)
        def decorated(*args, **kwargs):
            if is_admin() or _check_admin_api_key():
                return f(*args, **kwargs)
            if not is_authenticated():
                return jsonify({"error": "Login required"}), 401
            if _can_operate_printer(kwargs.get("name")):
                return f(*args, **kwargs)
            return jsonify({"error": "Printer controls are read-only for this account"}), 403
        return decorated

    @app.route(prefix + "/")
    @app.route(prefix)
    @app.route("/")
    def dashboard():
        return render_template("dashboard.html", prefix=prefix)

    @app.route(prefix + "/cameras")
    @app.route("/cameras")
    def camera_wall():
        """Grid of every visible printer camera, e.g. for a classroom screen.

        The page itself is public; it signs in (or uses SSO) through the same
        APIs as the dashboard, and every data request is access-checked.
        """
        return render_template("camera_wall.html", prefix=prefix)

    @app.route(prefix + "/api/auth/status")
    @app.route("/api/auth/status")
    def auth_status():
        role = session.get("role")
        print_allowed = has_print_access()
        print_denied_reason = ""
        if is_authenticated() and not print_allowed and role == "student":
            print_denied_reason = (
                "Print access has been removed for this student"
                if _is_student_banned()
                else "Student print access has not been approved"
            )
        return jsonify({
            "auth_enabled": not auth_disabled(),
            "admin": is_admin(),
            "authenticated": is_authenticated(),
            "role": role,
            "display_name": session.get("display_name", ""),
            "username": session.get("username", ""),
            "queue_operator": is_queue_operator(),
            "ad_enabled": _ad_enabled(),
            "has_local_users": bool(app_config.get("local_users")),
            "print_allowed": print_allowed,
            "print_denied_reason": print_denied_reason,
            "can_request_access": role == "student" and not print_allowed and not _is_student_banned(),
        })

    @app.route(prefix + "/api/orca/api-key")
    @app.route("/api/orca/api-key")
    @authenticated_session_required
    def get_orca_api_key():
        """Return a signed, upload-only credential identifying this user."""
        if not has_print_access():
            return _print_access_denied_response()
        username = session.get("username", "")
        configured = bool(orca_upload_key and username)
        key = orca_credentials.dumps({
            "username": username,
            "display_name": session.get("display_name", ""),
            "role": "staff" if is_admin() else "student",
        }) if configured else ""
        response = jsonify({
            "ok": True,
            "api_key": key,
            "configured": configured,
            "username": username,
        })
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route(prefix + "/api/auth/login", methods=["POST"])
    @app.route("/api/auth/login", methods=["POST"])
    def auth_login():
        if auth_disabled():
            return jsonify({"ok": True, "role": "staff", "display_name": session.get("display_name", "Admin")})
        data = request.get_json(silent=True) or {}
        username = data.get("username", "").strip()
        password = data.get("password", "")
        throttle_key = (request.remote_addr or "unknown", username.lower())

        now = time.monotonic()
        with login_attempts_lock:
            attempts = login_attempts[throttle_key]
            while attempts and now - attempts[0] > login_window_seconds:
                attempts.popleft()
            if len(attempts) >= max_login_attempts:
                return jsonify({
                    "ok": False,
                    "error": "Too many failed login attempts. Try again in a few minutes.",
                }), 429

        def _record_failure():
            with login_attempts_lock:
                login_attempts[throttle_key].append(time.monotonic())

        def _record_success():
            with login_attempts_lock:
                login_attempts.pop(throttle_key, None)

        # Check local users first (works regardless of AD)
        local_users = app_config.get("local_users") or []
        for lu in local_users:
            if lu.get("username") != username:
                continue
            password_hash = lu.get("password_hash", "")
            legacy_password = lu.get("password")
            password_ok = (
                bool(password_hash) and check_password_hash(password_hash, password)
            ) or (
                legacy_password is not None and secrets.compare_digest(str(legacy_password), password)
            )
            if password_ok:
                role = lu.get("role", "staff")
                session["role"] = role
                session["display_name"] = lu.get("display_name", username)
                session["username"] = username
                if role == "staff":
                    session["admin"] = True
                else:
                    session.pop("admin", None)
                session.permanent = True
                _record_success()
                if legacy_password is not None:
                    lu["password_hash"] = generate_password_hash(password)
                    lu.pop("password", None)
                    try:
                        _save_config()
                    except OSError as exc:
                        logger.error("Could not migrate local password hash: %s", exc)
                return jsonify({"ok": True, "role": role, "display_name": session["display_name"]})

        if _ad_enabled():
            # AD login
            if not username or not password:
                return jsonify({"ok": False, "error": "Username and password required"}), 400
            result = authenticate_user(username, password, _get_ad_config())
            if result["ok"]:
                session["role"] = result["role"]
                session["display_name"] = result.get("display_name", username)
                session["username"] = result.get("username", username)
                session.pop("admin", None)
                session.permanent = True
                _record_success()
                return jsonify({"ok": True, "role": result["role"], "display_name": result.get("display_name", username)})
            _record_failure()
            return jsonify({"ok": False, "error": result.get("error", "Authentication failed")}), 401
        else:
            # Legacy single-password login (no username needed)
            legacy_hash = app_config.get("web", {}).get("admin_password_hash", "")
            legacy_ok = (
                bool(legacy_hash) and check_password_hash(legacy_hash, password)
            ) or (
                bool(admin_password) and secrets.compare_digest(str(admin_password), password)
            )
            if legacy_ok:
                session["admin"] = True
                session["role"] = "staff"
                session.permanent = True
                _record_success()
                return jsonify({"ok": True, "role": "staff"})
            _record_failure()
            return jsonify({"ok": False, "error": "Invalid credentials"}), 401

    @app.route(prefix + "/api/auth/logout", methods=["POST"])
    @app.route("/api/auth/logout", methods=["POST"])
    def auth_logout():
        if auth_disabled():
            return jsonify({"ok": True, "message": "Login is disabled (single-user mode)"})
        session.pop("admin", None)
        session.pop("role", None)
        session.pop("display_name", None)
        session.pop("username", None)
        return jsonify({"ok": True})

    @app.route(prefix + "/api/auth/sso", methods=["POST"])
    @app.route("/api/auth/sso", methods=["POST"])
    def auth_sso():
        """Create an SSO session from a trusted reverse-proxy identity header."""
        if not _ad_enabled():
            return jsonify({"ok": False, "error": "AD not enabled"}), 400

        sso_config = _get_ad_config().get("sso", {})
        if not sso_config.get("enabled", False):
            return jsonify({"ok": False, "error": "SSO not enabled"}), 404
        trusted_proxies = set(sso_config.get("trusted_proxies", ["127.0.0.1", "::1"]))
        if request.remote_addr not in trusted_proxies:
            logger.warning("Rejected SSO request from untrusted proxy %s", request.remote_addr)
            return jsonify({"ok": False, "error": "Untrusted SSO proxy"}), 403
        header_name = sso_config.get("identity_header", "X-Remote-User")
        username = request.headers.get(header_name, "").split("@", 1)[0].strip().lower()
        if not username:
            return jsonify({"ok": False, "error": "No verified SSO identity"}), 401

        # Verify user in AD and determine role (prevents spoofed usernames)
        result = lookup_user(username, _get_ad_config())
        if not result["ok"]:
            logger.warning(f"SSO lookup failed for {username}: {result.get('error')}")
            return jsonify({"ok": False, "error": result.get("error", "SSO lookup failed")}), 401

        session["role"] = result["role"]
        session["display_name"] = result.get("display_name", username)
        session["username"] = result.get("username", username)
        session.pop("admin", None)
        if result["role"] == "staff":
            session["admin"] = True
        session.permanent = True

        logger.info(f"SSO auth: {username} -> role={result['role']}")
        return jsonify({"ok": True, "role": result["role"], "display_name": result.get("display_name", username)})

    @app.route(prefix + "/static/<path:filename>")
    def prefixed_static(filename):
        return send_from_directory(app.static_folder, filename)

    # ── Farm API ──────────────────────────────────────────

    def _get_printer_orca_port(printer_name):
        """Get the OrcaSlicer port for a printer from config."""
        for p in app_config.get("printers", []):
            if p.get("name") == printer_name:
                return p.get("orca_port")
        return None

    def _get_printer_config_fields(printer_name):
        """Return virtual_ip (live from vp_manager), serial, and access_code."""
        serial = ""
        access_code = ""
        for p in app_config.get("printers", []):
            if p.get("name") == printer_name:
                serial = p.get("serial", "")
                access_code = p.get("access_code", "")
                break
        # Live virtual IP from running server (DHCP-assigned)
        virtual_ip = None
        if _vp_manager:
            for srv in _vp_manager._servers:
                if srv.printer_name == printer_name:
                    virtual_ip = srv.virtual_ip
                    break
        return {"virtual_ip": virtual_ip, "serial": serial, "access_code": access_code}

    @app.route(prefix + "/api/farm/status")
    @app.route("/api/farm/status")
    @login_required
    def farm_status():
        """Full status of all printers + farm summary."""
        states = farm_manager.get_all_states()
        # Merge config fields into each printer state
        staff = is_admin()
        for name in states:
            states[name]["staff_only"] = _is_staff_only_printer(name)
            printer_config = _printer_config(name) or {"type": states[name].get("type", "bambulab")}
            states[name].update(printer_model_details(name, printer_config))
            states[name]["orca_port"] = _get_printer_orca_port(name)
            states[name]["pinned_macros"] = _pinned_macros(name)
            cfg = _get_printer_config_fields(name)
            if staff:
                states[name].update(cfg)
            else:
                # Do not expose virtual_ip / serial / access_code to students
                states[name]["virtual_ip"] = None
                states[name]["serial"] = ""
                states[name]["access_code"] = ""
        return jsonify({
            "summary": farm_manager.get_farm_summary(),
            "printers": states,
            "spoolman_configured": bool(
                app_config.get("spoolman", {}).get("url", "").strip()
            ),
        })

    @app.route(prefix + "/api/farm/summary")
    @app.route("/api/farm/summary")
    @login_required
    def farm_summary():
        return jsonify(farm_manager.get_farm_summary())

    # ── Printer API ───────────────────────────────────────

    @app.route(prefix + "/api/printer/<name>/status")
    @app.route("/api/printer/<name>/status")
    @login_required
    def printer_status(name):
        states = farm_manager.get_all_states()
        if name not in states:
            return jsonify({"error": "Printer not found"}), 404
        return jsonify(states[name])

    def _control_response(client, ok, **extra):
        command = dict(getattr(getattr(client, "state", None), "command_status", {}) or {})
        message = command.get("message") or ("Command sent" if ok else "The printer did not confirm the requested change")
        return jsonify({"ok": bool(ok), "message": message, "command_status": command, **extra}), (200 if ok else 502)

    def _cancel_stopped_job(job):
        # A confirmed stop can reach the state callback before this request
        # finishes. Keep the operator's cancellation distinct from FINISH/FAILED.
        if hasattr(job_queue, "cancel_stopped_job"):
            return job_queue.cancel_stopped_job(job["id"], copies_done=job.get("copies_done"))
        return job_queue.cancel_job(job["id"])

    @app.route(prefix + "/api/printer/<name>/pause", methods=["POST"])
    @app.route("/api/printer/<name>/pause", methods=["POST"])
    @printer_owner_or_admin_required
    def printer_pause(name):
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        ok = client.pause_print()
        return _control_response(client, ok)

    @app.route(prefix + "/api/printer/<name>/resume", methods=["POST"])
    @app.route("/api/printer/<name>/resume", methods=["POST"])
    @printer_owner_or_admin_required
    def printer_resume(name):
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        ok = client.resume_print()
        return _control_response(client, ok)

    @app.route(prefix + "/api/printer/<name>/stop", methods=["POST"])
    @app.route("/api/printer/<name>/stop", methods=["POST"])
    @printer_owner_or_admin_required
    def printer_stop(name):
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        active_jobs = [job for job in job_queue.get_active_jobs() if job.get("printer_name") == name]
        ok = client.stop_print()
        # Mark any active job on this printer as cancelled (user-initiated stop)
        if ok:
            for job in active_jobs:
                _cancel_stopped_job(job)
        return _control_response(client, ok)

    @app.route(prefix + "/api/printer/<name>/light", methods=["POST"])
    @app.route("/api/printer/<name>/light", methods=["POST"])
    @printer_control_required
    def printer_light(name):
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        current = client.state.chamber_light
        ok = client.set_chamber_light(not current)
        return jsonify({"ok": ok, "light": not current})

    @app.route(prefix + "/api/printer/<name>/led", methods=["POST"])
    @app.route("/api/printer/<name>/led", methods=["POST"])
    @printer_control_required
    def printer_led(name):
        """Toggle a specific LED or output pin on a Klipper printer."""
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        if farm_manager.get_printer_type(name) != "klipper":
            return jsonify({"ok": False, "message": "LED control only available for Klipper printers"}), 400
        data = request.get_json(silent=True) or {}
        led_object = data.get("object", "")
        on = data.get("on")
        if not led_object:
            return jsonify({"error": "Missing 'object' parameter"}), 400
        # Validate the object is a known LED/pin on this printer
        known = [l["object"] for l in client.state.klipper_leds]
        if led_object not in known:
            return jsonify({"error": "Unknown LED object"}), 400
        if on is None:
            # Toggle based on current state
            current = next((l for l in client.state.klipper_leds if l["object"] == led_object), {})
            on = not current.get("on", False)
        ok = client.set_led(led_object, bool(on))
        return jsonify({"ok": ok, "on": bool(on)})

    @app.route(prefix + "/api/printer/<name>/fan_speed", methods=["POST"])
    @app.route("/api/printer/<name>/fan_speed", methods=["POST"])
    @printer_control_required
    def printer_fan_speed(name):
        """Set speed of a fan_generic on a Klipper printer."""
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        if farm_manager.get_printer_type(name) != "klipper":
            return jsonify({"ok": False, "message": "Fan control only available for Klipper printers"}), 400
        data = request.get_json(silent=True) or {}
        fan_object = data.get("object", "")
        speed = data.get("speed")
        if not fan_object or speed is None:
            return jsonify({"error": "Missing 'object' and/or 'speed' parameter"}), 400
        # Validate the object is a known controllable fan
        known = [f["object"] for f in client.state.klipper_fans if f.get("controllable")]
        if fan_object not in known:
            return jsonify({"error": "Unknown or non-controllable fan object"}), 400
        speed = max(0.0, min(1.0, float(speed)))
        ok = client.set_fan_speed(fan_object, speed)
        return jsonify({"ok": ok, "speed": speed})

    @app.route(prefix + "/api/printer/<name>/emergency_stop", methods=["POST"])
    @app.route("/api/printer/<name>/emergency_stop", methods=["POST"])
    @admin_required
    def printer_emergency_stop(name):
        """Emergency stop — Klipper only."""
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        if farm_manager.get_printer_type(name) != "klipper":
            return jsonify({"ok": False, "message": "Emergency stop only available for Klipper printers"}), 400
        ok = client.emergency_stop()
        return jsonify({"ok": ok})

    @app.route(prefix + "/api/printer/<name>/bed_temp", methods=["POST"])
    @app.route("/api/printer/<name>/bed_temp", methods=["POST"])
    @printer_control_required
    def printer_bed_temp(name):
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        data = request.get_json(silent=True) or {}
        try:
            temp = int(data.get("temp", 0))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Temperature must be a number"}), 400
        ok = client.set_bed_temperature(temp)
        return _control_response(client, ok, temp=temp)

    @app.route(prefix + "/api/printer/<name>/nozzle_temp", methods=["POST"])
    @app.route("/api/printer/<name>/nozzle_temp", methods=["POST"])
    @printer_control_required
    def printer_nozzle_temp(name):
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        data = request.get_json(silent=True) or {}
        try:
            temp = int(data.get("temp", 0))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Temperature must be a number"}), 400
        heater = str(data.get("heater", "") or "")
        if farm_manager.get_printer_type(name) == "klipper":
            ok = client.set_nozzle_temperature(temp, heater=heater)
        else:
            ok = client.set_nozzle_temperature(temp)
        return _control_response(client, ok, temp=temp, heater=heater)

    # ── Klipper macros ────────────────────────────────────

    def _printer_config(name):
        return next((p for p in app_config.get("printers", []) if p.get("name") == name), None)

    def _pinned_macros(name):
        cfg = _printer_config(name) or {}
        pinned = cfg.get("pinned_macros") or []
        return [str(m).upper() for m in pinned if isinstance(m, str)][:12]

    def _klipper_client_or_error(name):
        client = farm_manager.get_printer(name)
        if not client:
            return None, (jsonify({"ok": False, "message": "Printer not found"}), 404)
        if farm_manager.get_printer_type(name) != "klipper" or not hasattr(client, "run_macro"):
            return None, (jsonify({"ok": False, "message": "Macros are only available on Klipper printers"}), 400)
        return client, None

    @app.route(prefix + "/api/printer/<name>/macros", methods=["GET"])
    @app.route("/api/printer/<name>/macros", methods=["GET"])
    @printer_control_required
    def printer_macros(name):
        client, error = _klipper_client_or_error(name)
        if error:
            return error
        try:
            macros = client.list_macros(refresh=request.args.get("refresh") == "1")
        except Exception as e:
            logger.warning("Could not list macros on %s: %s", name, e)
            return jsonify({"ok": False, "message": "Could not read macros from the printer"}), 502
        return jsonify({"ok": True, "macros": macros, "pinned": _pinned_macros(name)})

    @app.route(prefix + "/api/printer/<name>/macros/run", methods=["POST"])
    @app.route("/api/printer/<name>/macros/run", methods=["POST"])
    @printer_control_required
    def printer_run_macro(name):
        client, error = _klipper_client_or_error(name)
        if error:
            return error
        data = request.get_json(silent=True) or {}
        params = data.get("params") or {}
        if not isinstance(params, dict) or len(params) > 20:
            return jsonify({"ok": False, "message": "Invalid parameters"}), 400
        try:
            ok, message = client.run_macro(str(data.get("macro") or ""), params)
        except Exception as e:
            logger.warning("Macro on %s failed: %s", name, e)
            return jsonify({"ok": False, "message": "Could not reach the printer"}), 502
        logger.info("Macro %s on %s by %s: %s", data.get("macro"), name, session.get("username", "?"), message)
        return jsonify({"ok": ok, "message": message}), (200 if ok else 400)

    @app.route(prefix + "/api/printer/<name>/macros/pinned", methods=["POST"])
    @app.route("/api/printer/<name>/macros/pinned", methods=["POST"])
    @admin_required
    def printer_pin_macros(name):
        cfg = _printer_config(name)
        if not cfg:
            return jsonify({"ok": False, "message": "Printer not found"}), 404
        pinned = (request.get_json(silent=True) or {}).get("pinned")
        if not isinstance(pinned, list) or len(pinned) > 12:
            return jsonify({"ok": False, "message": "Pin up to 12 macros"}), 400
        clean = []
        for macro in pinned:
            macro = str(macro).strip().upper()
            if not re.match(r"^[A-Z0-9_]{1,64}$", macro):
                return jsonify({"ok": False, "message": f"Invalid macro name: {macro}"}), 400
            if macro not in clean:
                clean.append(macro)
        cfg["pinned_macros"] = clean
        try:
            _save_config()
        except OSError as e:
            logger.error("Could not save pinned macros: %s", e)
            return jsonify({"ok": False, "message": "Could not save the config file"}), 500
        return jsonify({"ok": True, "pinned": clean})

    def _filament_change_error(name):
        """(client, error_response) for a load/unload request on this printer."""
        client = farm_manager.get_printer(name)
        if not client:
            return None, (jsonify({"ok": False, "message": "Printer not found"}), 404)
        if farm_manager.get_printer_type(name) == "klipper" or not hasattr(client, "filament_change_blocked"):
            return None, (jsonify({"ok": False, "message": "Filament load/unload is only available on Bambu Lab printers"}), 400)
        reason = client.filament_change_blocked()
        if reason:
            return None, (jsonify({"ok": False, "message": reason}), 409)
        return client, None

    def _filament_result(ok, message, client=None):
        if client is not None:
            return _control_response(client, ok)
        if ok:
            return jsonify({"ok": True, "message": message})
        return jsonify({"ok": False, "message": "The printer did not accept the command"}), 502

    @app.route(prefix + "/api/printer/<name>/unload_filament", methods=["POST"])
    @app.route("/api/printer/<name>/unload_filament", methods=["POST"])
    @printer_control_required
    def printer_unload_filament(name):
        client, error = _filament_change_error(name)
        if error:
            return error
        return _filament_result(client.unload_filament(), "Unloading filament", client)

    @app.route(prefix + "/api/printer/<name>/load_filament", methods=["POST"])
    @app.route("/api/printer/<name>/load_filament", methods=["POST"])
    @printer_control_required
    def printer_load_filament(name):
        """Load from the external spool (printers without an AMS)."""
        client, error = _filament_change_error(name)
        if error:
            return error
        return _filament_result(client.load_filament(), "Loading filament from the external spool", client)

    @app.route(prefix + "/api/printer/<name>/ams_load", methods=["POST"])
    @app.route("/api/printer/<name>/ams_load", methods=["POST"])
    @printer_control_required
    def printer_ams_load(name):
        """Load filament from an AMS tray (0-15, AMS Lite 64-67, AMS HT 128-135),
        254 for the external spool, or 255 to unload."""
        data = request.get_json(silent=True) or {}
        try:
            tray_id = int(data.get("tray_id"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "message": "tray_id required"}), 400
        if not (0 <= tray_id <= 15 or 64 <= tray_id <= 67 or 128 <= tray_id <= 135 or tray_id in (254, 255)):
            return jsonify({"ok": False, "message": "Invalid tray_id"}), 400
        client, error = _filament_change_error(name)
        if error:
            return error
        if tray_id == 255:
            return _filament_result(client.unload_filament(), "Unloading filament", client)
        if tray_id == 254:
            target = "the external spool"
        elif tray_id >= 128:
            target = f"HT-{chr(ord('A') + tray_id - 128)}"
        elif tray_id >= 64:
            target = f"AMS Lite slot {tray_id - 63}"
        else:
            target = f"{chr(ord('A') + tray_id // 4)}{tray_id % 4 + 1}"
        return _filament_result(client.ams_load_tray(tray_id), f"Loading filament from {target}", client)

    @app.route(prefix + "/api/printer/<name>/ams_recovery", methods=["POST"])
    @app.route("/api/printer/<name>/ams_recovery", methods=["POST"])
    @printer_control_required
    def printer_ams_recovery(name):
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"ok": False, "message": "Printer not found"}), 404
        if not hasattr(client, "ams_recover"):
            return jsonify({"ok": False, "message": "AMS recovery is only available on Bambu Lab printers"}), 400
        data = request.get_json(silent=True) or {}
        action = data.get("action")
        if action not in ("retry", "confirm_extrusion"):
            return jsonify({"ok": False, "message": "Choose retry or confirm_extrusion"}), 400
        if action == "confirm_extrusion" and data.get("confirmed") is not True:
            return jsonify({"ok": False, "message": "Confirm visible filament extrusion before continuing"}), 400
        return _control_response(client, client.ams_recover(action, confirmed=data.get("confirmed") is True))

    @app.route(prefix + "/api/printer/<name>/tray_config", methods=["POST"])
    @app.route("/api/printer/<name>/tray_config", methods=["POST"])
    @printer_control_required
    def printer_tray_config(name):
        """Set filament type/color for an AMS tray."""
        client = farm_manager.get_printer(name)
        if not client:
            return jsonify({"error": "Printer not found"}), 404
        if farm_manager.get_printer_type(name) == "klipper":
            return jsonify({"ok": False, "message": "AMS not supported on Klipper printers"}), 400
        data = request.get_json(silent=True) or {}
        tray_id = data.get("tray_id")
        tray_type = data.get("type", "PLA")
        color = data.get("color", "#FFFFFF")
        nozzle_temp_min = int(data.get("nozzle_temp_min", 190))
        nozzle_temp_max = int(data.get("nozzle_temp_max", 230))
        if tray_id is None:
            return jsonify({"ok": False, "message": "tray_id required"}), 400
        ok = client.set_tray_info(int(tray_id), tray_type, color, nozzle_temp_min, nozzle_temp_max)
        if not ok:
            return jsonify({
                "ok": False,
                "message": "Printer rejected AMS tray update. Try again when the printer is idle, or when that AMS tray is not active.",
            }), 409
        return jsonify({"ok": True})

    # ── Job Queue API ─────────────────────────────────────

    @app.route(prefix + "/api/jobs", methods=["GET"])
    @app.route("/api/jobs", methods=["GET"])
    @login_required
    def list_jobs():
        jobs = job_queue.get_all_jobs()
        privileged = is_admin() or _check_admin_api_key()
        if not privileged:
            jobs = [j for j in jobs if _is_job_owner(j)]
        jobs = [{k: v for k, v in j.items() if k not in ("file_path", "filename")} for j in jobs]
        if privileged:
            stats = job_queue.get_stats()
        else:
            stats = {"total": len(jobs)}
            for status in ("queued", "printing", "completed", "failed", "cancelled"):
                stats[status] = sum(1 for job in jobs if job.get("status") == status)
        return jsonify({
            "jobs": jobs,
            "stats": stats,
        })

    @app.route(prefix + "/api/jobs/queued")
    @app.route("/api/jobs/queued")
    @login_required
    def queued_jobs():
        jobs = job_queue.get_queued_jobs()
        if is_queue_operator():
            jobs = [j for j in jobs if _is_job_owner(j) or not _is_staff_only_printer(j.get("printer_name") or "")]
        elif not (is_admin() or _check_admin_api_key()):
            jobs = [j for j in jobs if _is_job_owner(j)]
        return jsonify([{k: v for k, v in j.items() if k not in ("file_path", "filename")} for j in jobs])

    @app.route(prefix + "/api/jobs/active")
    @app.route("/api/jobs/active")
    @login_required
    def active_jobs():
        jobs = job_queue.get_active_jobs()
        if not (is_admin() or _check_admin_api_key()):
            jobs = [j for j in jobs if _is_job_owner(j)]
        return jsonify([{k: v for k, v in j.items() if k not in ("file_path", "filename")} for j in jobs])

    @app.route(prefix + "/api/jobs/<int:job_id>")
    @app.route("/api/jobs/<int:job_id>")
    @queue_operator_or_owner_required
    def get_job(job_id):
        job = job_queue.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        return jsonify({k: v for k, v in job.items() if k not in ("file_path", "filename")})

    @app.route(prefix + "/api/jobs/upload", methods=["POST"])
    @app.route("/api/jobs/upload", methods=["POST"])
    @login_required
    @print_access_required
    def upload_job():
        """Upload a G-code/3MF file and add it to the queue."""
        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        file = request.files["file"]
        if not file.filename or not allowed_file(file.filename):
            return jsonify({"error": "Invalid file type. Allowed: .gcode, .3mf"}), 400

        try:
            copies = int(request.form.get("copies", 1))
            priority = int(request.form.get("priority", 0))
        except (TypeError, ValueError):
            return jsonify({"error": "Copies and priority must be integers"}), 400
        if not 1 <= copies <= 100:
            return jsonify({"error": "Copies must be between 1 and 100"}), 400
        if not -100 <= priority <= 100:
            return jsonify({"error": "Priority must be between -100 and 100"}), 400
        notes = request.form.get("notes", "")[:2000]
        printer = request.form.get("printer", "").strip()
        if printer and not (is_admin() or _check_admin_api_key()) and _is_staff_only_printer(printer):
            return jsonify({"error": f"Printer '{printer}' is restricted to staff"}), 403
        if printer:
            availability_error = _printer_availability_error(printer)
            if availability_error:
                return jsonify({"error": availability_error[0]}), availability_error[1]

        original_name = secure_filename(file.filename)
        if not original_name:
            return jsonify({"error": "Invalid filename"}), 400
        unique_name = f"{uuid.uuid4().hex}_{original_name}"
        file_path = os.path.join(job_queue.upload_dir, unique_name)
        file.save(file_path)
        try:
            validate_print_file(file_path)
        except InvalidPrintFile as exc:
            try:
                os.unlink(file_path)
            except OSError:
                pass
            return jsonify({"error": str(exc)}), 400

        # If filename looks like an OrcaSlicer temp name (e.g. 97188.0.gcode),
        # try to extract the real model name from gcode metadata
        if re.match(r"^\d+\.\d+\.gcode$", original_name) and original_name.endswith(".gcode"):
            model_name = parse_gcode_model_name(file_path)
            if model_name:
                original_name = secure_filename(str(model_name))[:200] + ".gcode"
        meta = parse_gcode_metadata(file_path)

        job_id = job_queue.add_job(
            filename=unique_name,
            original_name=original_name,
            file_path=file_path,
            copies=copies,
            priority=priority,
            notes=notes,
            submitted_by=session.get("username", ""),
            print_time_seconds=meta.get("print_time_seconds"),
        )

        # Notify
        from .notifications import NotificationManager
        NotificationManager(app_config).notify(
            "job_submitted",
            f"New Job — {original_name}",
            f"Job #{job_id} submitted by {session.get('username', 'unknown')}.\nFile: {original_name}",
        )

        # Add to file library for persistent storage
        # Save uploaded thumbnail if provided
        uploaded_thumb_path = None
        if "thumbnail" in request.files:
            thumb = request.files["thumbnail"]
            if thumb.filename:
                thumb_dir = os.path.join(job_queue.upload_dir, "thumbnails")
                os.makedirs(thumb_dir, exist_ok=True)
                uploaded_thumb_path = os.path.join(thumb_dir, f"{unique_name}.thumb.png")
                try:
                    _save_valid_thumbnail(thumb, uploaded_thumb_path)
                except (OSError, ValueError) as exc:
                    uploaded_thumb_path = None
                    logger.warning("Discarded invalid uploaded thumbnail: %s", exc)

        if file_library:
            try:
                file_library.add_file(
                    original_name=original_name,
                    stored_name=unique_name,
                    file_path=file_path,
                    file_size=os.path.getsize(file_path),
                    uploaded_by=session.get("username", ""),
                    metadata=meta,
                    thumbnail_override=uploaded_thumb_path,
                )
            except Exception as e:
                logger.warning(f"Failed to add file to library: {e}")

        # If a specific printer was requested, assign and send immediately
        if printer:
            ok = job_queue.assign_job(job_id, printer)
            if ok:
                t = threading.Thread(target=_send_job_to_printer, args=(job_id, printer), daemon=True)
                t.start()

        return jsonify({"ok": True, "job_id": job_id})

    def _send_job_to_printer(job_id, printer_name):
        """Background task: upload file to printer and start print."""
        generated_paths = set()
        try:
            job = job_queue.get_job(job_id)
            if not job:
                logger.error(f"Send job #{job_id}: job not found")
                return
            printer = farm_manager.get_printer(printer_name)
            if not printer:
                logger.error(f"Send job #{job_id}: printer '{printer_name}' not found")
                job_queue.mark_failed(job_id)
                return

            file_path = job["file_path"]
            printer_type = farm_manager.get_printer_type(printer_name)

            # Printers show the uploaded file name as the job name, so send a
            # short readable one rather than the UUID-prefixed stored name.
            remote_name = printer_file_name(job.get("original_name") or "", job["filename"])

            # BambuLab printers need .gcode wrapped in .3mf
            # Klipper printers take raw .gcode directly
            if printer_type == "bambulab" and remote_name.lower().endswith(".gcode"):
                threemf_path = file_path + ".3mf"
                try:
                    wrap_gcode_as_3mf(file_path, threemf_path)
                    generated_paths.add(threemf_path)
                    file_path = threemf_path
                    remote_name = remote_name.rsplit(".", 1)[0] + ".3mf"
                    logger.info(f"Wrapped gcode as 3mf: {remote_name}")
                except Exception as e:
                    logger.error(f"Failed to wrap gcode as 3mf: {e}")
                    job_queue.mark_failed(job_id)
                    return
            elif printer_type == "klipper" and remote_name.lower().endswith(".3mf"):
                # Klipper can't print .3mf files — need the raw gcode
                logger.error(f"Cannot send .3mf to Klipper printer '{printer_name}'")
                job_queue.mark_failed(job_id)
                return

            from .bambu_client import build_3mf_ams_mapping, read_3mf_first_extruder, sanitize_3mf_external_spool
            num_ams = len(printer.state.ams_trays) if printer.state.ams_trays else 4
            first_ext = read_3mf_first_extruder(file_path) if file_path.lower().endswith(".3mf") else None
            ams_mapping = build_3mf_ams_mapping(file_path, num_ams) if file_path.lower().endswith(".3mf") else None
            use_ams = True if ams_mapping else (None if (first_ext is None or first_ext < num_ams) else False)
            upload_path = sanitize_3mf_external_spool(file_path) if ams_mapping else file_path
            if upload_path != file_path:
                generated_paths.add(upload_path)

            # Upload the file to the printer
            try:
                ok = printer.upload_file(upload_path, remote_name)
            finally:
                for generated_path in generated_paths:
                    try:
                        os.unlink(generated_path)
                    except OSError:
                        pass
            if ok:
                # Wait for file to be ready before starting print
                time.sleep(2 if printer_type == "bambulab" else 0.5)
                started = printer.start_print(remote_name, use_ams=use_ams, ams_mapping=ams_mapping)
                if started:
                    job_queue.mark_printing(job_id)
                    logger.info(f"Started printing job #{job_id} on {printer_name}")
                else:
                    job_queue.mark_failed(job_id)
                    logger.error(f"Failed to start job #{job_id} on {printer_name}")
            else:
                job_queue.mark_failed(job_id)
                logger.error(f"Failed to upload job #{job_id} to {printer_name}")
        except Exception as e:
            logger.error(f"Send job #{job_id} to {printer_name} failed: {e}")
            try:
                job_queue.mark_failed(job_id)
            except Exception:
                pass
        finally:
            for generated_path in generated_paths:
                try:
                    os.unlink(generated_path)
                except OSError:
                    pass

    @app.route(prefix + "/api/jobs/<int:job_id>/filaments")
    @app.route("/api/jobs/<int:job_id>/filaments")
    @queue_operator_or_owner_required
    def job_filaments(job_id):
        """Get filament requirements for a job (parsed from gcode)."""
        job = job_queue.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        file_path = job["file_path"]
        if not file_path.lower().endswith(".gcode"):
            return jsonify({"filaments": [], "used_slots": [], "used_filaments": []})
        try:
            info = parse_gcode_filaments(file_path)
            return jsonify(info)
        except Exception as e:
            logger.error(f"Failed to parse filaments for job #{job_id}: {e}")
            return jsonify({"filaments": [], "used_slots": [], "used_filaments": []})

    @app.route(prefix + "/api/jobs/<int:job_id>/check_filament", methods=["POST"])
    @app.route("/api/jobs/<int:job_id>/check_filament", methods=["POST"])
    @queue_operator_or_owner_required
    def check_filament(job_id):
        """Check if a printer's AMS/MMU has the filaments a job needs.

        Returns match status and details for each required filament.
        """
        data = request.get_json(silent=True) or {}
        printer_name = data.get("printer")
        if not printer_name:
            return jsonify({"error": "printer required"}), 400

        job = job_queue.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        printer = farm_manager.get_printer(printer_name)
        if not printer:
            return jsonify({"error": "Printer not found"}), 404

        # Parse gcode filament requirements
        file_path = job["file_path"]
        required = []
        if file_path.lower().endswith(".gcode"):
            try:
                info = parse_gcode_filaments(file_path)
                required = info.get("used_filaments", [])
            except Exception:
                pass

        if not required:
            return jsonify({"ok": True, "match": True, "details": [], "message": "No filament requirements detected"})

        printer_type = farm_manager.get_printer_type(printer_name)

        # ── Klipper printer ───────────────────────────────────
        if printer_type == "klipper":
            state = printer.state
            if not getattr(state, "has_mmu", False):
                # No AMS, no MMU — skip the filament check entirely
                return jsonify({
                    "ok": True, "match": True, "details": [],
                    "message": "Klipper printer without MMU — filament check skipped",
                })

            # MMU printer: use the state overlay (which already merges persisted gate
            # configs on top of whatever Happy Hare is currently reporting) so that
            # gate assignments are visible even after HH clears them post-print.
            all_states = farm_manager.get_all_states()
            mmu = all_states.get(printer_name, {}).get("mmu") or {}
            gates = mmu.get("gates", [])

            # Build a set of materials available across all non-empty gates.
            # A gate is considered available if its live status != 0 (empty) OR if
            # we have a persisted material for it (filament is still physically loaded).
            available_materials = set()
            for g in gates:
                gate_idx = g.get("gate", -1)
                live_status = g.get("status", 0)  # 0=empty, 1=unknown, 2=loaded
                material = (g.get("material") or "").upper().strip()
                # Also check persisted config directly in case live gate list is stale
                persisted = farm_manager.get_gate_config(printer_name, gate_idx)
                persisted_material = (persisted.get("material") or "").upper().strip()
                if live_status != 0 or persisted_material:
                    if material:
                        available_materials.add(material)
                    if persisted_material:
                        available_materials.add(persisted_material)

            details = []
            all_match = True
            for fil in required:
                slot = fil["slot"]
                needed_type = (fil["type"] or "").upper()
                needed_color = fil["color"][:7] if fil["color"] else ""

                if not needed_type or needed_type in available_materials:
                    details.append({
                        "slot": slot, "needed_type": needed_type,
                        "needed_color": needed_color,
                        "match": True, "reason": "",
                    })
                else:
                    all_match = False
                    available_list = ", ".join(sorted(available_materials)) or "none"
                    details.append({
                        "slot": slot, "needed_type": needed_type,
                        "needed_color": needed_color,
                        "match": False,
                        "reason": f"Slot {slot + 1}: need {needed_type}, gates have {available_list}",
                    })

            message = "All filaments match" if all_match else "Filament mismatch detected"
            return jsonify({"ok": True, "match": all_match, "details": details, "message": message})

        # ── BambuLab AMS printer ──────────────────────────────
        state = printer.state
        ams_trays = state.ams_trays or []

        details = []
        all_match = True
        for fil in required:
            slot = fil["slot"]
            needed_type = fil["type"]
            needed_color = fil["color"][:7] if fil["color"] else ""  # Strip alpha

            # Find matching AMS tray
            tray = next((t for t in ams_trays if t["id"] == slot), None)
            if not tray or not tray.get("loaded"):
                details.append({
                    "slot": slot,
                    "needed_type": needed_type,
                    "needed_color": needed_color,
                    "ams_type": None,
                    "ams_color": None,
                    "match": False,
                    "reason": f"Tray {slot + 1} is empty",
                })
                all_match = False
            else:
                type_match = (tray["type"].upper() == needed_type.upper()) if tray["type"] else False
                tray_color = (tray["color"] or "")[:7]
                match = type_match  # Type must match; color is informational
                if not match:
                    all_match = False
                details.append({
                    "slot": slot,
                    "needed_type": needed_type,
                    "needed_color": needed_color,
                    "ams_type": tray["type"],
                    "ams_color": tray_color,
                    "match": match,
                    "reason": "" if match else f"Tray {slot + 1}: need {needed_type}, have {tray['type'] or 'unknown'}",
                })

        message = "All filaments match" if all_match else "Filament mismatch detected"
        return jsonify({"ok": True, "match": all_match, "details": details, "message": message})

    @app.route(prefix + "/api/jobs/<int:job_id>/assign", methods=["POST"])
    @app.route("/api/jobs/<int:job_id>/assign", methods=["POST"])
    @queue_operator_or_owner_required
    def assign_job(job_id):
        data = request.get_json(silent=True) or {}
        printer_name = data.get("printer")
        printers = data.get("printers", [])
        job = job_queue.get_job(job_id)

        if not job:
            return jsonify({"error": "Job not found"}), 404

        file_path = job.get("file_path", "")
        if not file_path or not os.path.exists(file_path):
            return jsonify({"error": "Job source file is missing; re-upload the file to print again"}), 400

        # Support single printer (backward compat) or list
        if printer_name and not printers:
            printers = [printer_name]
        if not printers:
            return jsonify({"error": "printer or printers required"}), 400

        # Validate all printers first
        for pname in printers:
            p = farm_manager.get_printer(pname)
            if not p:
                return jsonify({"error": f"Printer '{pname}' not found"}), 404
            availability_error = _printer_availability_error(pname)
            if availability_error:
                return jsonify({"error": availability_error[0]}), availability_error[1]
            if not (is_admin() or _check_admin_api_key()) and _is_staff_only_printer(pname):
                return jsonify({"error": f"Printer '{pname}' is restricted to staff"}), 403

        results = []
        # First printer gets the original job
        first = printers[0]
        ok = job_queue.assign_job(job_id, first)
        if ok:
            t = threading.Thread(target=_send_job_to_printer, args=(job_id, first), daemon=True)
            t.start()
            results.append({"printer": first, "job_id": job_id, "ok": True})
        else:
            results.append({"printer": first, "job_id": job_id, "ok": False})

        # Additional printers get cloned jobs
        for pname in printers[1:]:
            clone_id = job_queue.clone_job_for_printer(job_id)
            if clone_id:
                ok2 = job_queue.assign_job(clone_id, pname)
                if ok2:
                    t = threading.Thread(target=_send_job_to_printer, args=(clone_id, pname), daemon=True)
                    t.start()
                    results.append({"printer": pname, "job_id": clone_id, "ok": True})
                else:
                    results.append({"printer": pname, "job_id": clone_id, "ok": False})
            else:
                results.append({"printer": pname, "job_id": None, "ok": False})

        return jsonify({"ok": all(r["ok"] for r in results), "results": results})

    @app.route(prefix + "/api/jobs/<int:job_id>/reprint", methods=["POST"])
    @app.route("/api/jobs/<int:job_id>/reprint", methods=["POST"])
    @owner_or_admin_required
    def reprint_job(job_id):
        """Create a new copy of an existing job, optionally sending to printers."""
        data = request.get_json(silent=True) or {}
        printer_name = data.get("printer")
        printers = data.get("printers", [])
        original_job = job_queue.get_job(job_id)

        if not original_job:
            return jsonify({"error": "Job not found"}), 404

        source_path = original_job.get("file_path", "")
        if not source_path or not os.path.exists(source_path):
            return jsonify({"error": "Job source file is missing; re-upload the file to print again"}), 400

        # Support single printer (backward compat) or list
        if printer_name and not printers:
            printers = [printer_name]

        # Validate all printers first when immediate send is requested
        for pname in printers:
            p = farm_manager.get_printer(pname)
            if not p:
                return jsonify({"error": f"Printer '{pname}' not found"}), 404
            availability_error = _printer_availability_error(pname)
            if availability_error:
                return jsonify({"error": availability_error[0]}), availability_error[1]
            if not (is_admin() or _check_admin_api_key()) and _is_staff_only_printer(pname):
                return jsonify({"error": f"Printer '{pname}' is restricted to staff"}), 403

        new_id = job_queue.reprint_job(job_id)
        if new_id is None:
            return jsonify({"error": "Job not found"}), 404

        # No printers selected: keep previous behavior (new queued job only)
        if not printers:
            return jsonify({"ok": True, "job_id": new_id})

        results = []
        first = printers[0]
        ok = job_queue.assign_job(new_id, first)
        if ok:
            t = threading.Thread(target=_send_job_to_printer, args=(new_id, first), daemon=True)
            t.start()
            results.append({"printer": first, "job_id": new_id, "ok": True})
        else:
            results.append({"printer": first, "job_id": new_id, "ok": False})

        # Additional printers get cloned jobs so multiple copies can run in parallel
        for pname in printers[1:]:
            clone_id = job_queue.clone_job_for_printer(new_id)
            if clone_id:
                ok2 = job_queue.assign_job(clone_id, pname)
                if ok2:
                    t = threading.Thread(target=_send_job_to_printer, args=(clone_id, pname), daemon=True)
                    t.start()
                    results.append({"printer": pname, "job_id": clone_id, "ok": True})
                else:
                    results.append({"printer": pname, "job_id": clone_id, "ok": False})
            else:
                results.append({"printer": pname, "job_id": None, "ok": False})

        return jsonify({"ok": all(r["ok"] for r in results), "job_id": new_id, "results": results})

    @app.route(prefix + "/api/jobs/<int:job_id>/cancel", methods=["POST"])
    @app.route("/api/jobs/<int:job_id>/cancel", methods=["POST"])
    @queue_operator_or_owner_required
    def cancel_job(job_id):
        job = job_queue.get_job(job_id)
        if job and job["status"] == "printing" and job.get("printer_name"):
            printer = farm_manager.get_printer(job["printer_name"])
            if printer:
                if not printer.stop_print():
                    return _control_response(printer, False)
                return jsonify({"ok": _cancel_stopped_job(job)})
        ok = job_queue.cancel_job(job_id)
        return jsonify({"ok": ok})

    @app.route(prefix + "/api/jobs/<int:job_id>/requeue", methods=["POST"])
    @app.route("/api/jobs/<int:job_id>/requeue", methods=["POST"])
    @admin_required
    def requeue_job(job_id):
        job = job_queue.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        file_path = job.get("file_path", "")
        if not file_path or not os.path.exists(file_path):
            return jsonify({"error": "Job source file is missing; re-upload the file to print again"}), 400

        ok = job_queue.requeue_job(job_id)
        return jsonify({"ok": ok})

    @app.route(prefix + "/api/jobs/<int:job_id>/delete", methods=["POST", "DELETE"])
    @app.route("/api/jobs/<int:job_id>/delete", methods=["POST", "DELETE"])
    @app.route(prefix + "/api/jobs/<int:job_id>", methods=["DELETE"])
    @app.route("/api/jobs/<int:job_id>", methods=["DELETE"])
    @admin_required
    def delete_job(job_id):
        job = job_queue.get_job(job_id)
        if job and job["status"] == "printing" and job.get("printer_name"):
            printer = farm_manager.get_printer(job["printer_name"])
            if printer:
                printer.stop_print()
        ok = job_queue.delete_job(job_id)
        # Optionally delete the matching library file
        delete_lib = request.args.get("delete_library", "").lower() == "true"
        library_kept = []
        if ok and delete_lib and job:
            library_kept = _delete_library_copy(job)
        return jsonify({"ok": ok, "library_kept": library_kept})

    def _delete_library_copy(job):
        """Delete the library entry for a deleted job's file.

        Returns a list with the reason when the library refuses, e.g. because
        another queued or printing job still uses the file.
        """
        file_path = job.get("file_path", "")
        lib_file = file_library.find_by_path(file_path) if (file_library and file_path) else None
        if not lib_file:
            return []
        result = file_library.delete_file(lib_file["id"])
        if result.get("ok"):
            return []
        return [{"name": lib_file.get("original_name", ""), "error": result.get("error", "Could not delete")}]

    # ── File Library API ──────────────────────────────────

    @app.route(prefix + "/api/jobs/bulk_delete", methods=["POST"])
    @app.route("/api/jobs/bulk_delete", methods=["POST"])
    @admin_required
    def bulk_delete_jobs():
        data = request.get_json(silent=True) or {}
        ids = data.get("ids", [])
        delete_lib = bool(data.get("delete_library", False))
        if not ids or not isinstance(ids, list):
            return jsonify({"ok": False, "error": "No ids provided"}), 400
        deleted = 0
        library_kept = []
        for job_id in ids[:1000]:
            try:
                job_id = int(job_id)
            except (TypeError, ValueError):
                continue
            job = job_queue.get_job(job_id)
            if job and job["status"] == "printing" and job.get("printer_name"):
                printer = farm_manager.get_printer(job["printer_name"])
                if printer:
                    printer.stop_print()
            ok = job_queue.delete_job(job_id)
            if ok:
                deleted += 1
                if delete_lib and job:
                    library_kept.extend(_delete_library_copy(job))
        return jsonify({"ok": True, "deleted": deleted, "library_kept": library_kept})

    @app.route(prefix + "/api/library/files")
    @app.route("/api/library/files")
    @login_required
    def library_list_files():
        if not file_library:
            return jsonify({"files": [], "folders": []})
        folder_id = request.args.get("folder_id")
        if folder_id is not None:
            folder_id = int(folder_id)
        files = [
            {k: v for k, v in f.items() if k not in ("file_path", "stored_name")}
            for f in file_library.get_files(folder_id)
        ]
        folders = file_library.get_folders(folder_id)
        return jsonify({"files": files, "folders": folders})

    @app.route(prefix + "/api/library/files/search")
    @app.route("/api/library/files/search")
    @login_required
    def library_search_files():
        if not file_library:
            return jsonify({"files": []})
        q = request.args.get("q", "")[:200]
        files = [
            {k: v for k, v in f.items() if k not in ("file_path", "stored_name")}
            for f in file_library.search_files(q)
        ]
        return jsonify({"files": files})

    @app.route(prefix + "/api/library/files/<int:file_id>")
    @app.route("/api/library/files/<int:file_id>")
    @login_required
    def library_get_file(file_id):
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        f = file_library.get_file(file_id)
        if not f:
            return jsonify({"error": "File not found"}), 404
        return jsonify({k: v for k, v in f.items() if k not in ("file_path", "stored_name")})

    @app.route(prefix + "/api/library/files/<int:file_id>/thumbnail")
    @app.route("/api/library/files/<int:file_id>/thumbnail")
    @login_required
    def library_file_thumbnail(file_id):
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        f = file_library.get_file(file_id)
        if not f or not f.get("thumbnail_path"):
            return Response(status=404)
        thumb_path = f["thumbnail_path"]
        if not os.path.exists(thumb_path):
            return Response(status=404)
        abs_path = os.path.abspath(thumb_path)
        return send_from_directory(
            os.path.dirname(abs_path),
            os.path.basename(abs_path),
            mimetype="image/png",
        )

    @app.route(prefix + "/api/library/files/<int:file_id>/toolpath")
    @app.route("/api/library/files/<int:file_id>/toolpath")
    @login_required
    def library_file_toolpath(file_id):
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        if request.args.get("format") == "bin":
            payload = file_library.get_toolpath_binary(file_id)
            if not payload:
                return jsonify({"error": "No toolpath data available"}), 404
            return Response(
                payload,
                mimetype="application/octet-stream",
                headers={"Cache-Control": "private, max-age=300"},
            )
        data = file_library.get_toolpath_data(file_id)
        if not data:
            return jsonify({"error": "No toolpath data available"}), 404
        return jsonify(data)

    @app.route(prefix + "/api/library/files/<int:file_id>/move", methods=["POST"])
    @app.route("/api/library/files/<int:file_id>/move", methods=["POST"])
    @admin_required
    def library_move_file(file_id):
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        data = request.get_json(silent=True) or {}
        folder_id = data.get("folder_id")  # None = root
        return jsonify(file_library.move_file(file_id, folder_id))

    @app.route(prefix + "/api/library/files/<int:file_id>/delete", methods=["POST", "DELETE"])
    @app.route("/api/library/files/<int:file_id>/delete", methods=["POST", "DELETE"])
    @app.route(prefix + "/api/library/files/<int:file_id>", methods=["DELETE"])
    @app.route("/api/library/files/<int:file_id>", methods=["DELETE"])
    @admin_required
    def library_delete_file(file_id):
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        return jsonify(file_library.delete_file(file_id))

    @app.route(prefix + "/api/library/files/<int:file_id>/print", methods=["POST"])
    @app.route("/api/library/files/<int:file_id>/print", methods=["POST"])
    @login_required
    @print_access_required
    def library_print_file(file_id):
        """Create a job from a library file, optionally sending it straight to a printer."""
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        data = request.get_json(silent=True) or {}
        printer = str(data.get("printer_name") or "").strip()
        try:
            copies = int(data.get("copies", 1))
        except (TypeError, ValueError):
            return jsonify({"error": "Copies must be a number"}), 400
        if not 1 <= copies <= 100:
            return jsonify({"error": "Copies must be between 1 and 100"}), 400
        if printer and not (is_admin() or _check_admin_api_key()) and _is_staff_only_printer(printer):
            return jsonify({"error": f"Printer '{printer}' is restricted to staff"}), 403
        if printer:
            availability_error = _printer_availability_error(printer)
            if availability_error:
                return jsonify({"error": availability_error[0]}), availability_error[1]

        lib_file = file_library.get_file(file_id)
        if not lib_file:
            return jsonify({"error": "File not found"}), 404
        if not os.path.exists(lib_file["file_path"]):
            return jsonify({"error": "File missing from disk"}), 404

        new_job_id = job_queue.add_job(
            filename=lib_file["stored_name"],
            original_name=lib_file["original_name"],
            file_path=lib_file["file_path"],
            copies=copies,
            priority=0,
            notes=f"Reprinted from library (file #{file_id})",
            submitted_by=session.get("username", ""),
            print_time_seconds=lib_file.get("print_time_seconds"),
        )
        file_library.increment_print_count(file_id)

        from .notifications import NotificationManager
        NotificationManager(app_config).notify(
            "job_submitted",
            f"New Job — {lib_file['original_name']}",
            f"Job #{new_job_id} submitted from library by {session.get('username', 'unknown')}.\nFile: {lib_file['original_name']}",
        )

        sent_to = None
        if printer and job_queue.assign_job(new_job_id, printer):
            threading.Thread(target=_send_job_to_printer, args=(new_job_id, printer), daemon=True).start()
            sent_to = printer
        return jsonify({"ok": True, "job_id": new_job_id, "printer_name": sent_to})

    def _library_file_ids(data):
        ids = data.get("file_ids")
        if not isinstance(ids, list) or not ids or len(ids) > 500:
            return None
        try:
            return [int(i) for i in ids]
        except (TypeError, ValueError):
            return None

    @app.route(prefix + "/api/library/files/bulk-move", methods=["POST"])
    @app.route("/api/library/files/bulk-move", methods=["POST"])
    @admin_required
    def library_bulk_move_files():
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        data = request.get_json(silent=True) or {}
        ids = _library_file_ids(data)
        if ids is None:
            return jsonify({"ok": False, "error": "file_ids must be a list of 1-500 file ids"}), 400
        folder_id = data.get("folder_id")
        if folder_id is not None:
            try:
                folder_id = int(folder_id)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "Invalid folder_id"}), 400
        result = file_library.move_files(ids, folder_id)
        return jsonify(result), (200 if result.get("ok") else 400)

    @app.route(prefix + "/api/library/files/bulk-delete", methods=["POST"])
    @app.route("/api/library/files/bulk-delete", methods=["POST"])
    @admin_required
    def library_bulk_delete_files():
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        ids = _library_file_ids(request.get_json(silent=True) or {})
        if ids is None:
            return jsonify({"ok": False, "error": "file_ids must be a list of 1-500 file ids"}), 400
        return jsonify(file_library.delete_files(ids))

    @app.route(prefix + "/api/library/folders", methods=["POST"])
    @app.route("/api/library/folders", methods=["POST"])
    @admin_required
    def library_create_folder():
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        data = request.get_json(silent=True) or {}
        name = data.get("name", "").strip()
        parent_id = data.get("parent_id")
        return jsonify(file_library.create_folder(name, parent_id))

    @app.route(prefix + "/api/library/folders/tree")
    @app.route("/api/library/folders/tree")
    @login_required
    def library_folder_tree():
        if not file_library:
            return jsonify({"folders": []})
        return jsonify({"folders": file_library.get_all_folders()})

    @app.route(prefix + "/api/library/folders/<int:folder_id>/rename", methods=["POST"])
    @app.route("/api/library/folders/<int:folder_id>/rename", methods=["POST"])
    @admin_required
    def library_rename_folder(folder_id):
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        data = request.get_json(silent=True) or {}
        name = data.get("name", "").strip()
        return jsonify(file_library.rename_folder(folder_id, name))

    @app.route(prefix + "/api/library/folders/<int:folder_id>/move", methods=["POST"])
    @app.route("/api/library/folders/<int:folder_id>/move", methods=["POST"])
    @admin_required
    def library_move_folder(folder_id):
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        data = request.get_json(silent=True) or {}
        parent_id = data.get("parent_id")
        return jsonify(file_library.move_folder(folder_id, parent_id))

    @app.route(prefix + "/api/library/folders/<int:folder_id>/delete", methods=["POST", "DELETE"])
    @app.route("/api/library/folders/<int:folder_id>/delete", methods=["POST", "DELETE"])
    @app.route(prefix + "/api/library/folders/<int:folder_id>", methods=["DELETE"])
    @app.route("/api/library/folders/<int:folder_id>", methods=["DELETE"])
    @admin_required
    def library_delete_folder(folder_id):
        if not file_library:
            return jsonify({"error": "Library not available"}), 500
        return jsonify(file_library.delete_folder(folder_id))

    # ── Discovery API ─────────────────────────────────────

    @app.route(prefix + "/api/discovery/config", methods=["GET"])
    @app.route("/api/discovery/config", methods=["GET"])
    @admin_required
    def discovery_get_config():
        """Return the routed VLAN ranges included in automatic scans."""
        values = (app_config.get("discovery") or {}).get("scan_subnets") or []
        if isinstance(values, str):
            values = [values]
        local_networks = _local_ipv4_networks()
        effective_networks = [
            *({"network": network, "source": "direct"} for network in local_networks),
            *(
                {"network": network, "source": "configured"}
                for network in values if network not in local_networks
            ),
        ]
        return jsonify({
            "scan_subnets": values,
            "local_subnets": local_networks,
            "effective_subnets": effective_networks,
        })

    @app.route(prefix + "/api/discovery/config", methods=["POST"])
    @app.route("/api/discovery/config", methods=["POST"])
    @admin_required
    def discovery_save_config():
        """Validate and save the routed VLAN ranges used by discovery."""
        data = request.get_json(silent=True) or {}
        try:
            networks = _normalise_scan_subnets(data.get("scan_subnets", []))
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            file_config = load_yaml_config(config_path)
            discovery = file_config.get("discovery") or {}
            if not isinstance(discovery, dict):
                discovery = {}
            discovery["scan_subnets"] = networks
            file_config["discovery"] = discovery
            save_yaml_config(config_path, file_config)
            app_config["discovery"] = discovery
            return jsonify({
                "ok": True,
                "scan_subnets": networks,
                "message": "Discovery VLAN ranges saved",
            })
        except Exception as exc:
            logger.error("Failed to save discovery config: %s", exc)
            return jsonify({"ok": False, "message": str(exc)}), 500

    @app.route(prefix + "/api/discover/scan", methods=["POST"])
    @app.route("/api/discover/scan", methods=["POST"])
    @admin_required
    def discover_scan():
        """Listen for Bambu UDP broadcasts + optionally scan subnet for Bambu and Klipper."""
        data = request.get_json(silent=True) or {}
        timeout = min(float(data.get("timeout", 5)), 15)
        do_port_scan = data.get("port_scan", False)
        try:
            requested_subnets = _scan_subnet_prefixes(data.get("subnet", ""))
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

        # UDP broadcast discovery (Bambu only)
        printers = _filter_discovery_results(discover_printers(timeout=timeout))

        # Optional port scan fallback
        scan_results = []
        if do_port_scan:
            subnets = requested_subnets or list(dict.fromkeys([
                *_configured_scan_subnets(), *get_local_subnets(),
            ]))
            for s in subnets:
                # Scan for Bambu (8883) and Klipper/Moonraker (7125)
                hosts = [
                    h for h in scan_subnet(s, timeout=1.0)
                    if h not in _local_ipv4_addresses()
                ]
                klipper_hosts = scan_moonraker_port(s, timeout=1.0)
                known_ips = {p["host"] for p in printers}
                for h in hosts:
                    if h not in known_ips:
                        scan_results.append({"host": h, "name": f"Unknown ({h})", "serial": "", "model": "Detected via port scan (MQTT 8883)", "type": "bambulab"})
                for h in klipper_hosts:
                    if h not in known_ips:
                        scan_results.append({"host": h, "name": f"Klipper ({h})", "serial": "", "model": "Detected via port scan (Moonraker 7125)", "type": "klipper"})

        return jsonify({
            "discovered": printers,
            "port_scan": scan_results,
            "subnets": get_local_subnets(),
        })

    @app.route(prefix + "/api/discover/reconnect/scan", methods=["POST"])
    @app.route("/api/discover/reconnect/scan", methods=["POST"])
    @staff_session_required
    def discover_reconnect_scan():
        """Find possible new addresses for an existing offline printer."""
        data = request.get_json(silent=True) or {}
        name = str(data.get("name", "")).strip()
        if not name:
            return jsonify({"ok": False, "message": "name is required"}), 400

        printer_cfg = _printer_config(name)
        if not printer_cfg:
            return jsonify({"ok": False, "message": f"Printer '{name}' not found"}), 404

        timeout = min(max(float(data.get("timeout", 8)), 1), 15)
        deep_scan = bool(data.get("port_scan", True))
        printer_type = str(printer_cfg.get("type", "bambulab")).lower()
        current_host = str(printer_cfg.get("host", "")).strip()
        serial = str(printer_cfg.get("serial", "")).strip()
        local_ips = _local_ipv4_addresses()
        configured_hosts = {
            str(configured.get("host", "")).strip()
            for configured in (app_config.get("printers") or [])
            if configured.get("name") != name and str(configured.get("host", "")).strip()
        }
        candidates = []
        seen_hosts = set()

        if printer_type == "bambulab":
            for found in discover_printers(timeout=timeout):
                host = str(found.get("host", "")).strip()
                if (
                    not host or host in local_ips or host == current_host
                    or host in configured_hosts or host in seen_hosts
                ):
                    continue
                found_serial = str(found.get("serial", "")).strip()
                # Broadcast discovery exposes a stable serial, so never offer a
                # different Bambu printer merely because it is on the same VLAN.
                if serial and found_serial != serial:
                    continue
                candidates.append({
                    "host": host,
                    "name": found.get("name") or f"BambuLab ({host})",
                    "model": found.get("model") or "BambuLab",
                    "serial": found_serial,
                    "type": "bambulab",
                    "match": bool(serial and found_serial == serial),
                })
                seen_hosts.add(host)

        try:
            requested_subnets = _scan_subnet_prefixes(data.get("subnet", ""))
            saved_subnets = _scan_subnet_prefixes(current_host) if current_host else []
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

        scanned_subnets = []
        if deep_scan:
            # A reconnect normally needs the printer VLAN, not the server LAN.
            # Use an explicit range when supplied; otherwise scan the /24 from
            # the cached printer address and the server's directly attached LANs.
            subnets = (
                requested_subnets
                if requested_subnets else
                list(dict.fromkeys([
                    *_configured_scan_subnets(), *saved_subnets, *get_local_subnets(),
                ]))
            )
            scanned_subnets = subnets
            scan = scan_subnet if printer_type == "bambulab" else scan_moonraker_port
            # Scan VLAN ranges concurrently so recovery finishes before the
            # web proxy times out. Each subnet scanner already bounds its ports.
            with ThreadPoolExecutor(max_workers=4) as executor:
                scan_results = list(executor.map(
                    lambda subnet_prefix: scan(subnet_prefix, timeout=1.0), subnets,
                ))
            for hosts in scan_results:
                for host in hosts:
                    if (
                        host in local_ips or host == current_host
                        or host in configured_hosts or host in seen_hosts
                    ):
                        continue
                    candidates.append({
                        "host": host,
                        "name": f"{('BambuLab' if printer_type == 'bambulab' else 'Klipper')} ({host})",
                        "model": "Detected by port scan",
                        "serial": "",
                        "type": printer_type,
                        "match": False,
                    })
                    seen_hosts.add(host)

        if printer_type == "bambulab":
            # Routed VLAN scans only reveal open MQTT ports, not printer serials.
            # Authenticate the unassigned endpoints concurrently and require a
            # report on the cached serial topic before showing them to staff.
            unverified = [candidate for candidate in candidates if not candidate["match"]]
            if unverified:
                verified_hosts = set()
                with ThreadPoolExecutor(max_workers=min(8, len(unverified))) as executor:
                    futures = {
                        executor.submit(
                            test_bambu_connection,
                            candidate["host"],
                            str(printer_cfg.get("access_code", "")),
                            serial,
                            timeout=5.0,
                            require_report=True,
                        ): candidate
                        for candidate in unverified
                    }
                    for future in as_completed(futures):
                        candidate = futures[future]
                        try:
                            if future.result().get("ok"):
                                verified_hosts.add(candidate["host"])
                        except Exception as exc:
                            logger.debug(
                                "Reconnect identity check failed for %s at %s: %s",
                                name, candidate["host"], exc,
                            )
                for candidate in candidates:
                    if candidate["host"] in verified_hosts:
                        candidate["match"] = True
                        candidate["name"] = name
                        candidate["model"] = "Saved serial and access code verified"
                candidates = [candidate for candidate in candidates if candidate["match"]]

        candidates.sort(key=lambda item: (not item["match"], item["host"]))
        return jsonify({
            "ok": True,
            "name": name,
            "type": printer_type,
            "current_host": current_host,
            "candidates": candidates,
            "scanned_subnets": scanned_subnets,
            "subnets": get_local_subnets(),
        })

    @app.route(prefix + "/api/discover/reconnect", methods=["POST"])
    @app.route("/api/discover/reconnect", methods=["POST"])
    @staff_session_required
    def discover_reconnect():
        """Move an existing printer to a verified address, preserving its config."""
        data = request.get_json(silent=True) or {}
        name = str(data.get("name", "")).strip()
        host = str(data.get("host", "")).strip()
        if not name or not host:
            return jsonify({"ok": False, "message": "name and host are required"}), 400

        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            config = load_yaml_config(config_path)
            printer_cfg = next(
                (p for p in (config.get("printers") or []) if p.get("name") == name),
                None,
            )
            if not printer_cfg:
                return jsonify({"ok": False, "message": f"Printer '{name}' not found"}), 404

            old_host = str(printer_cfg.get("host", "")).strip()
            if host == old_host:
                return jsonify({"ok": False, "message": "Select a different printer address"}), 400

            printer_type = str(printer_cfg.get("type", "bambulab")).lower()
            if printer_type == "klipper":
                result = test_klipper_connection(
                    host,
                    int(printer_cfg.get("moonraker_port", 7125)),
                    str(printer_cfg.get("api_key", "")),
                )
            else:
                result = test_bambu_connection(
                    host,
                    str(printer_cfg.get("access_code", "")),
                    str(printer_cfg.get("serial", "")),
                    require_report=True,
                )
            if not result.get("ok"):
                return jsonify({
                    "ok": False,
                    "message": result.get("message") or "The saved printer settings did not authenticate at that address",
                }), 409

            # Build and connect the replacement before committing the address.
            # Only the host changes; all other cached options are carried over.
            printer_cfg["host"] = host
            old_client = farm_manager.get_printer(name)
            if old_client:
                old_client.disconnect()

            new_client = create_printer_client(printer_cfg)
            connected = new_client.connect(timeout=10)
            if not connected:
                if old_client:
                    old_client.connect(timeout=3)
                return jsonify({
                    "ok": False,
                    "message": f"Verified {host}, but the live printer connection could not be started; no settings were changed",
                }), 409

            try:
                save_yaml_config(config_path, config)
            except Exception:
                new_client.disconnect()
                if old_client:
                    old_client.connect(timeout=3)
                raise

            app_config["printers"] = config["printers"]
            if camera_manager and camera_manager.is_streaming(name):
                camera_manager.stop_camera(name)
            with farm_manager._lock:
                farm_manager._printers[name] = new_client
                farm_manager._printer_types[name] = printer_type

            logger.info(
                "Reconnected printer %s from %s to %s (connected=%s)",
                name, old_host, host, connected,
            )
            return jsonify({
                "ok": True,
                "connected": True,
                "old_host": old_host,
                "host": host,
                "message": f"Printer '{name}' reconnected at {host}",
            })
        except Exception as exc:
            logger.exception("Failed to reconnect printer %s", name)
            return jsonify({"ok": False, "message": str(exc)}), 500

    @app.route(prefix + "/api/discover/test", methods=["POST"])
    @app.route("/api/discover/test", methods=["POST"])
    @admin_required
    def discover_test():
        """Test connection to a printer (Bambu MQTT or Klipper Moonraker)."""
        data = request.get_json(silent=True) or {}
        printer_type = data.get("type", "bambulab").lower()
        host = data.get("host", "")

        if printer_type == "klipper":
            moonraker_port = int(data.get("moonraker_port", 7125))
            api_key = data.get("api_key", "")
            if not host:
                return jsonify({"ok": False, "message": "host is required"}), 400
            result = test_klipper_connection(host, moonraker_port, api_key)
            logger.info(
                "Discovery test for Klipper host %s:%s: ok=%s message=%s",
                host, moonraker_port, result.get("ok"), result.get("message", ""),
            )
            return jsonify(result)
        else:
            access_code = data.get("access_code", "")
            serial = data.get("serial", "")
            if not host or not access_code or not serial:
                return jsonify({"ok": False, "message": "host, access_code, and serial are required"}), 400
            result = test_bambu_connection(host, access_code, serial)
            logger.info(
                "Discovery test for Bambu host %s serial %s: ok=%s message=%s",
                host, serial, result.get("ok"), result.get("message", ""),
            )
            return jsonify(result)

    @app.route(prefix + "/api/discover/add", methods=["POST"])
    @app.route("/api/discover/add", methods=["POST"])
    @staff_session_required
    def discover_add():
        """Add a printer to the config and connect to it."""
        data = request.get_json(silent=True) or {}
        name = data.get("name", "").strip()
        host = data.get("host", "").strip()
        printer_type = data.get("type", "bambulab").lower().strip()

        if not name or not host:
            return jsonify({"ok": False, "message": "name and host are required"}), 400
        if not _valid_printer_name(name):
            return jsonify({
                "ok": False,
                "message": "Printer names may contain letters, numbers, spaces, dots, underscores, parentheses, and hyphens",
            }), 400

        if printer_type == "klipper":
            # Klipper printer — only needs name, host, and optional moonraker_port/api_key
            moonraker_port = int(data.get("moonraker_port", 7125))
            api_key = data.get("api_key", "").strip()
            camera_url = data.get("camera_url", "").strip()

            existing = farm_manager.get_printer(name)
            if existing:
                return jsonify({"ok": False, "message": f"Printer '{name}' already exists"}), 400

            config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
            try:
                config = load_yaml_config(config_path)
                if not config.get("printers"):
                    config["printers"] = []

                new_printer = {
                    "name": name,
                    "type": "klipper",
                    "host": host,
                    "moonraker_port": moonraker_port,
                }
                if api_key:
                    new_printer["api_key"] = api_key
                if camera_url:
                    new_printer["camera_url"] = camera_url
                orca_port = _next_orca_port()
                new_printer["orca_port"] = orca_port
                config["printers"].append(new_printer)

                save_yaml_config(config_path, config)
                # Update live config
                app_config["printers"] = config["printers"]

                _create_orca_vhost(name, orca_port)

                # Hot-add
                from .klipper_client import KlipperClient
                client = KlipperClient(
                    name=name, host=host, port=moonraker_port,
                    api_key=api_key, camera_url=camera_url,
                )
                farm_manager._printers[name] = client
                farm_manager._printer_types[name] = "klipper"
                connected = client.connect(timeout=10)

                return jsonify({"ok": True, "connected": connected, "message": f"Klipper printer '{name}' added"})
            except Exception as e:
                logger.error(f"Failed to add Klipper printer: {e}")
                return jsonify({"ok": False, "message": str(e)}), 500
        else:
            # BambuLab printer
            access_code = data.get("access_code", "").strip()
            serial = data.get("serial", "").strip()
            ams_serial = data.get("ams_serial", "").strip()

            if not access_code or not serial:
                return jsonify({"ok": False, "message": "access_code and serial are required for BambuLab printers"}), 400

            existing = farm_manager.get_printer(name)
            if existing:
                return jsonify({"ok": False, "message": f"Printer '{name}' already exists"}), 400

            config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
            try:
                config = load_yaml_config(config_path)
                if not config.get("printers"):
                    config["printers"] = []

                new_printer = {
                    "name": name,
                    "type": "bambulab",
                    "host": host,
                    "access_code": access_code,
                    "serial": serial,
                    "mqtt_port": int(data.get("mqtt_port", 8883)),
                    "ftp_port": int(data.get("ftp_port", 990)),
                    "camera_port": int(data.get("camera_port", 6000)),
                }
                if ams_serial:
                    new_printer["ams_serial"] = ams_serial
                orca_port = _next_orca_port()
                new_printer["orca_port"] = orca_port
                config["printers"].append(new_printer)

                save_yaml_config(config_path, config)
                # Update live config
                app_config["printers"] = config["printers"]

                _create_orca_vhost(name, orca_port)

                # Hot-add
                from .bambu_client import BambuClient
                client = BambuClient(
                    name=name, host=host, access_code=access_code,
                    serial=serial, port=new_printer["mqtt_port"],
                    ftp_port=new_printer["ftp_port"],
                    camera_port=new_printer["camera_port"],
                    ams_serial=ams_serial,
                )
                farm_manager._printers[name] = client
                farm_manager._printer_types[name] = "bambulab"
                connected = client.connect(timeout=10)

                return jsonify({"ok": True, "connected": connected, "message": f"Printer '{name}' added"})
            except Exception as e:
                logger.error(f"Failed to add printer: {e}")
                return jsonify({"ok": False, "message": str(e)}), 500

    @app.route(prefix + "/api/discover/remove", methods=["POST"])
    @app.route("/api/discover/remove", methods=["POST"])
    @staff_session_required
    def discover_remove():
        """Remove a printer from the config and disconnect."""
        data = request.get_json(silent=True) or {}
        name = data.get("name", "").strip()
        if not name:
            return jsonify({"ok": False, "message": "name is required"}), 400

        # Disconnect
        client = farm_manager.get_printer(name)
        if client:
            client.disconnect()
            del farm_manager._printers[name]
            farm_manager._printer_types.pop(name, None)

        # Remove from config
        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            config = load_yaml_config(config_path)
            # Find the printer entry to get its orca_port before removing
            orca_port = None
            for p in (config.get("printers") or []):
                if p.get("name") == name:
                    orca_port = p.get("orca_port")
                    break
            config["printers"] = [p for p in (config.get("printers") or []) if p.get("name") != name]
            save_yaml_config(config_path, config)
            app_config["printers"] = config["printers"]

            job_queue.fail_orphaned_jobs(p["name"] for p in config["printers"])
            _remove_orca_vhost(name, orca_port)

            return jsonify({"ok": True, "message": f"Printer '{name}' removed"})
        except Exception as e:
            return jsonify({"ok": False, "message": str(e)}), 500

    @app.route(prefix + "/api/discover/rename", methods=["POST"])
    @app.route("/api/discover/rename", methods=["POST"])
    @staff_session_required
    def discover_rename():
        """Rename a printer in the config and live state."""
        data = request.get_json(silent=True) or {}
        old_name = data.get("old_name", "").strip()
        new_name = data.get("new_name", "").strip()
        if not old_name or not new_name:
            return jsonify({"ok": False, "message": "old_name and new_name are required"}), 400
        if not _valid_printer_name(new_name):
            return jsonify({
                "ok": False,
                "message": "Printer names may contain letters, numbers, spaces, dots, underscores, parentheses, and hyphens",
            }), 400
        if old_name == new_name:
            return jsonify({"ok": True, "message": "Name unchanged"})

        # Check new name doesn't conflict
        if farm_manager.get_printer(new_name):
            return jsonify({"ok": False, "message": f"Printer '{new_name}' already exists"}), 400

        client = farm_manager.get_printer(old_name)
        if not client:
            return jsonify({"ok": False, "message": f"Printer '{old_name}' not found"}), 404

        # Update live state
        client.name = new_name
        farm_manager._printers[new_name] = farm_manager._printers.pop(old_name)

        # Update camera manager if active
        if camera_manager and hasattr(camera_manager, '_cameras'):
            if old_name in camera_manager._cameras:
                camera_manager._cameras[new_name] = camera_manager._cameras.pop(old_name)

        # Update any active jobs referencing the old name
        try:
            for job in job_queue.get_active_jobs():
                if job.get("printer_name") == old_name:
                    conn = job_queue._get_conn()
                    conn.execute(
                        "UPDATE jobs SET printer_name = ? WHERE id = ?",
                        (new_name, job["id"]),
                    )
                    conn.commit()
                    conn.close()
        except Exception as e:
            logger.warning(f"Failed to update job printer names: {e}")

        # Update config file
        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            config = load_yaml_config(config_path)
            orca_port = None
            for p in config.get("printers", []):
                if p.get("name") == old_name:
                    p["name"] = new_name
                    orca_port = p.get("orca_port")
                    break
            save_yaml_config(config_path, config)
            app_config["printers"] = config["printers"]

            # Recreate Apache vhost with new name
            if orca_port:
                _remove_orca_vhost(old_name, None)  # Don't remove the Listen port
                _create_orca_vhost(new_name, orca_port)

            return jsonify({"ok": True, "message": f"Printer renamed to '{new_name}'"})
        except Exception as e:
            logger.error(f"Failed to rename printer in config: {e}")
            return jsonify({"ok": False, "message": str(e)}), 500

    @app.route(prefix + "/api/printer/<name>/staff_only", methods=["POST"])
    @app.route("/api/printer/<name>/staff_only", methods=["POST"])
    @admin_required
    def set_staff_only(name):
        """Toggle the staff_only flag for a printer."""
        data = request.get_json(silent=True) or {}
        staff_only = bool(data.get("staff_only", False))
        found = False
        for p in app_config.get("printers", []):
            if p.get("name") == name:
                p["staff_only"] = staff_only
                found = True
                break
        if not found:
            return jsonify({"ok": False, "error": "Printer not found"}), 404
        try:
            _save_config()
        except Exception as e:
            logger.error(f"Failed to save staff_only setting: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500
        return jsonify({"ok": True, "staff_only": staff_only})

    # ── Build plate confirmation ─────────────────────────

    @app.route(prefix + "/api/printer/<name>/plate_cleared", methods=["POST"])
    @app.route("/api/printer/<name>/plate_cleared", methods=["POST"])
    @printer_control_required
    def printer_plate_cleared(name):
        """Confirm the build plate is clear so the printer can take a new job."""
        who = session.get("username") or ("api" if _check_admin_api_key() else "staff")
        if not farm_manager.confirm_plate_clear(name, who):
            return jsonify({"ok": False, "error": "Printer not found"}), 404
        return jsonify({"ok": True, **farm_manager.get_plate_state(name)})

    @app.route(prefix + "/api/printer/<name>/plate_clear_required", methods=["POST"])
    @app.route("/api/printer/<name>/plate_clear_required", methods=["POST"])
    @admin_required
    def set_plate_clear_required(name):
        """Turn the 'confirm plate is clear' step on or off for one printer."""
        data = request.get_json(silent=True) or {}
        required = bool(data.get("required", True))
        printer_cfg = next(
            (p for p in app_config.get("printers", []) if p.get("name") == name), None
        )
        if not printer_cfg:
            return jsonify({"ok": False, "error": "Printer not found"}), 404
        printer_cfg["require_plate_clear"] = required
        try:
            _save_config()
        except Exception as e:
            logger.error(f"Failed to save require_plate_clear setting: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500
        farm_manager.set_plate_clear_required(name, required)
        return jsonify({"ok": True, **farm_manager.get_plate_state(name)})

    # ── Authentication mode API ───────────────────────────

    @app.route(prefix + "/api/auth/config", methods=["GET"])
    @app.route("/api/auth/config", methods=["GET"])
    @staff_session_required
    def auth_get_config():
        return jsonify({
            "auth_enabled": not auth_disabled(),
            "staff_login_available": _staff_login_available(),
        })

    @app.route(prefix + "/api/auth/config", methods=["POST"])
    @app.route("/api/auth/config", methods=["POST"])
    @staff_session_required
    def auth_save_config():
        """Turn login on or off. Turning it on needs a way for staff to sign in,
        so a staff account can be created in the same request."""
        data = request.get_json(silent=True) or {}
        enable = bool(data.get("auth_enabled", True))
        try:
            file_config = load_yaml_config(config_path)
        except Exception as exc:
            logger.error("Could not read config: %s", exc)
            return jsonify({"ok": False, "message": "Could not read the config file"}), 500

        new_user = None
        if enable and not _staff_login_available(file_config):
            username = str(data.get("username") or "").strip()
            password = str(data.get("password") or "")
            if not username or not password:
                return jsonify({
                    "ok": False,
                    "needs_account": True,
                    "message": "Create a staff account first, or you would be locked out",
                }), 400
            if not re.match(r"^[A-Za-z0-9._-]{1,64}$", username):
                return jsonify({"ok": False, "message": "Username may contain letters, numbers, dot, underscore, and hyphen"}), 400
            if len(password) < 12:
                return jsonify({"ok": False, "message": "Password must be at least 12 characters"}), 400
            new_user = {
                "username": username,
                "password_hash": generate_password_hash(password),
                "role": "staff",
                "display_name": str(data.get("display_name") or username).strip()[:100] or username,
            }
            file_config.setdefault("local_users", [])
            if not isinstance(file_config["local_users"], list):
                file_config["local_users"] = []
            file_config["local_users"].append(new_user)

        file_config.setdefault("web", {})["auth_enabled"] = enable
        try:
            save_yaml_config(config_path, file_config)
        except OSError as exc:
            logger.error("Could not save auth config: %s", exc)
            return jsonify({"ok": False, "message": "Could not save the config file"}), 500

        app_config.setdefault("web", {})["auth_enabled"] = enable
        if new_user:
            app_config.setdefault("local_users", []).append(dict(new_user))
        if enable:
            # Drop the single-user session; the browser must now sign in.
            session.clear()
            logger.info("Login enabled")
            message = "Login enabled. Sign in to continue."
        else:
            logger.warning("Login DISABLED: every visitor now has full staff access")
            message = "Login disabled. Everyone who can open this page has full control."
        return jsonify({"ok": True, "auth_enabled": enable, "message": message})

    # ── Active Directory Config API ───────────────────────

    @app.route(prefix + "/api/ad/config", methods=["GET"])
    @app.route("/api/ad/config", methods=["GET"])
    @admin_required
    def ad_get_config():
        """Get current AD configuration (password masked)."""
        ad = dict(_get_ad_config())
        if ad.get("bind_password"):
            ad["bind_password"] = "********"
        return jsonify(ad)

    @app.route(prefix + "/api/ad/config", methods=["POST"])
    @app.route("/api/ad/config", methods=["POST"])
    @admin_required
    def ad_save_config():
        """Save AD configuration to config.yaml."""
        data = request.get_json(silent=True) or {}
        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            file_config = load_yaml_config(config_path)

            ad = file_config.get("active_directory", {})
            ad["enabled"] = bool(data.get("enabled", False))
            ad["server"] = data.get("server", "").strip()
            ad["use_ssl"] = bool(data.get("use_ssl", True))
            ad["port"] = int(data.get("port") or (636 if ad["use_ssl"] else 389))
            if not 1 <= ad["port"] <= 65535:
                return jsonify({"ok": False, "message": "AD port must be between 1 and 65535"}), 400
            ad["base_dn"] = data.get("base_dn", "").strip()
            ad["bind_user"] = data.get("bind_user", "").strip()
            # Only update password if not the mask placeholder
            if data.get("bind_password") and data["bind_password"] != "********":
                ad["bind_password"] = data["bind_password"]
            ad["student_ou"] = data.get("student_ou", "").strip()
            ad["staff_ou"] = data.get("staff_ou", "").strip()

            file_config["active_directory"] = ad

            save_yaml_config(config_path, file_config)

            # Update live config
            app_config["active_directory"] = ad

            return jsonify({"ok": True, "message": "AD configuration saved"})
        except Exception as e:
            logger.error(f"Failed to save AD config: {e}")
            return jsonify({"ok": False, "message": str(e)}), 500

    @app.route(prefix + "/api/ad/test", methods=["POST"])
    @app.route("/api/ad/test", methods=["POST"])
    @admin_required
    def ad_test_connection():
        """Test AD connection with provided or saved config."""
        data = request.get_json(silent=True) or {}
        # Use provided values, falling back to saved config
        ad = dict(_get_ad_config())
        if data.get("server"):
            ad["server"] = data["server"].strip()
        if data.get("port"):
            ad["port"] = int(data["port"])
        if "use_ssl" in data:
            ad["use_ssl"] = data["use_ssl"]
        if data.get("bind_user"):
            ad["bind_user"] = data["bind_user"].strip()
        if data.get("bind_password") and data["bind_password"] != "********":
            ad["bind_password"] = data["bind_password"]

        result = test_ad_connection(ad)
        return jsonify(result)

    # ── Student Print Access Config API ───────────────────

    @app.route(prefix + "/api/student-access/requests", methods=["GET"])
    @app.route("/api/student-access/requests", methods=["GET"])
    @login_required
    def student_access_requests():
        if is_admin() or _check_admin_api_key():
            return jsonify({"requests": _access_requests().pending()})
        if session.get("role") != "student":
            return jsonify({"ok": False, "message": "Student login required"}), 403
        allowed = has_print_access()
        return jsonify({
            "request": _access_requests().get(username=session.get("username", "")),
            "can_request": not allowed and not _is_student_banned(),
            "print_allowed": allowed,
        })

    @app.route(prefix + "/api/student-access/requests", methods=["POST"])
    @app.route("/api/student-access/requests", methods=["POST"])
    @login_required
    def student_access_request_submit():
        username = str(session.get("username") or "").strip()
        if session.get("role") != "student" or not username:
            return jsonify({"ok": False, "message": "Student login required"}), 403
        with access_request_lock:
            if _is_student_banned():
                return jsonify({"ok": False, "message": "Print access has been removed. Speak to a staff member."}), 403
            if has_print_access():
                return jsonify({"ok": True, "already_approved": True})
            record = _access_requests().submit(username, str(session.get("display_name") or username))
        return jsonify({"ok": True, "request": record})

    @app.route(prefix + "/api/student-access/requests/<int:request_id>/review", methods=["POST"])
    @app.route("/api/student-access/requests/<int:request_id>/review", methods=["POST"])
    @staff_session_required
    def student_access_request_review(request_id):
        decision = (request.get_json(silent=True) or {}).get("decision")
        if decision not in ("approved", "declined"):
            return jsonify({"ok": False, "message": "Choose Approve or Decline"}), 400
        with access_request_lock:
            store = _access_requests()
            record = store.get(request_id=request_id)
            if not record:
                return jsonify({"ok": False, "message": "Access request not found"}), 404
            if record["status"] != "pending":
                return jsonify({"ok": False, "message": "This request has already been reviewed"}), 409
            if decision == "approved":
                def approve(file_config):
                    access = file_config.setdefault("student_access", {})
                    names = {_normalise_access_name(record["username"]), _normalise_access_name(record["display_name"])}
                    if names.intersection(_access_entries(access.get("banlist", []))):
                        raise ValueError("This student is on the ban list. Update the ban list before approving access.")
                    allowlist = list(access.get("allowlist", []))
                    if _normalise_access_name(record["username"]) not in _access_entries(allowlist):
                        allowlist.append(record["username"])
                    access["allowlist"] = allowlist
                try:
                    saved = update_config(os.environ.get("FARM_CONFIG", "config/config.yaml"), approve)
                except ValueError as exc:
                    return jsonify({"ok": False, "message": str(exc)}), 409
                except Exception:
                    logger.exception("Could not approve student access request %s", request_id)
                    return jsonify({"ok": False, "message": "Could not save approval. Please try again."}), 500
                app_config["student_access"] = saved["student_access"]
            store.review(request_id, decision, str(session.get("username") or "staff"))
            logger.info("Student access request %s for %s %s by %s", request_id,
                        record["username"], decision, session.get("username", "staff"))
        return jsonify({"ok": True, "username": record["username"],
                        "message": "Access approved" if decision == "approved" else "Request declined"})

    @app.route(prefix + "/api/student-access/config", methods=["GET"])
    @app.route("/api/student-access/config", methods=["GET"])
    @admin_required
    def student_access_get_config():
        access = _get_student_access_config()
        return jsonify({
            "allowlist": access.get("allowlist", []),
            "banlist": access.get("banlist", []),
        })

    @app.route(prefix + "/api/student-access/config", methods=["POST"])
    @app.route("/api/student-access/config", methods=["POST"])
    @admin_required
    def student_access_save_config():
        data = request.get_json(silent=True) or {}

        def clean_list(values):
            if not isinstance(values, list):
                return []
            seen = set()
            cleaned = []
            for value in values:
                name = re.sub(r"\s+", " ", str(value or "").strip())
                key = _normalise_access_name(name)
                if name and key not in seen:
                    seen.add(key)
                    cleaned.append(name)
            return cleaned

        access = {
            "allowlist": clean_list(data.get("allowlist", [])),
            "banlist": clean_list(data.get("banlist", [])),
        }

        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            with access_request_lock:
                update_config(config_path, lambda file_config: file_config.update(student_access=access))
                app_config["student_access"] = access
            return jsonify({"ok": True, "message": "Student access lists saved"})
        except Exception as e:
            logger.error(f"Failed to save student access config: {e}")
            return jsonify({"ok": False, "message": str(e)}), 500

    # ── Obico Configuration ───────────────────────────────

    def _obico_printer(name):
        return next((p for p in app_config.get("printers", []) if p.get("name") == name), None)

    def _get_obico_config_for_printer(printer_name):
        printer = _obico_printer(printer_name)
        return dict((printer or {}).get("obico") or {})

    @app.route(prefix + "/api/obico/feedback/<name>", methods=["POST"])
    @app.route("/api/obico/feedback/<name>", methods=["POST"])
    @admin_required
    def obico_feedback(name):
        from .obico_client import ObicoClient
        if not _obico_printer(name):
            return jsonify(ok=False, message="Printer not found"), 404
        data = request.get_json(silent=True) or {}
        print_id, verdict = data.get("print_id"), data.get("verdict")
        if type(print_id) is not int or print_id < 1 or verdict not in ("FAILED", "NOT_FAILED"):
            return jsonify(ok=False, message="Select a print and failure or false alarm"), 400
        cfg = _get_obico_config_for_printer(name)
        if not all(cfg.get(key) for key in ("server", "username", "password", "printer_id")):
            return jsonify(ok=False, message="Obico is not configured for this printer"), 400
        try:
            reader = ObicoClient(cfg["server"], cfg["username"], cfg["password"], cfg["printer_id"])
            alert = reader.submit_feedback(print_id, verdict)
            printer = farm_manager.get_printer(name)
            state = getattr(printer, "state", None)
            status = dict(getattr(state, "obico", {}) or {})
            existing = status.get("alert") or {}
            if (hasattr(printer, "set_obico_status") and alert and existing.get("id") == print_id
                    and existing.get("alerted_at") == alert.get("alerted_at")):
                printer.set_obico_status({**status, "alert": alert})
            return jsonify(ok=True, alert=alert, message="Feedback saved in Obico")
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 502
        except Exception:
            logger.exception("Obico feedback could not be saved")
            return jsonify(ok=False, message="Could not save feedback in Obico"), 502

    @app.route(prefix + "/api/obico/config/<name>", methods=["GET"])
    @app.route("/api/obico/config/<name>", methods=["GET"])
    @admin_required
    def obico_get_config(name):
        printer = _obico_printer(name)
        if not printer:
            return jsonify(ok=False, message="Printer not found"), 404
        cfg = _get_obico_config_for_printer(name)
        cfg["enabled"] = bool(cfg.get("server"))
        cfg["printer_type"] = printer.get("type", "bambulab").lower()
        cfg.pop("registration_key", None)
        for field in ("password", "auth_token"):
            if cfg.get(field):
                cfg[field] = "********"
        return jsonify(cfg)

    def _obico_candidate(name, data):
        from .obico_settings import prepare_obico_config, validate_obico_assignment
        printer = _obico_printer(name)
        if not printer:
            raise LookupError("Printer not found")
        cfg = prepare_obico_config(data, _get_obico_config_for_printer(name),
                                   printer.get("type", "bambulab").lower())
        validate_obico_assignment(name, cfg, app_config.get("printers", []))
        return printer, cfg

    obico_settings_lock = threading.RLock()

    def _store_obico_settings(name, cfg):
        """Serialize per-printer registration/saves so multiple printers are retained."""
        with obico_settings_lock:
            printer = _obico_printer(name)
            if not printer:
                raise LookupError("Printer not found")
            bambu = printer.get("type", "bambulab").lower() != "klipper"
            if bambu and obico_manager is None:
                raise RuntimeError("Bambu Obico bridge is unavailable; restart with the updated service")
            config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
            file_config = load_yaml_config(config_path)
            stored = next((p for p in file_config.get("printers", []) if p.get("name") == name), None)
            if stored is None:
                raise LookupError("Printer not found in saved configuration")
            if cfg:
                from .obico_settings import validate_obico_assignment
                validate_obico_assignment(name, cfg, file_config.get("printers", []))
                stored["obico"] = cfg
            else:
                stored.pop("obico", None)
            save_yaml_config(config_path, file_config)
            if cfg:
                printer["obico"] = cfg
            else:
                printer.pop("obico", None)
            if bambu:
                obico_manager.configure(name, cfg)
            else:
                client = farm_manager.get_printer(name)
                if client and hasattr(client, "configure_obico"):
                    client.configure_obico(cfg)

    @app.route(prefix + "/api/obico/config/<name>", methods=["POST"])
    @app.route("/api/obico/config/<name>", methods=["POST"])
    @admin_required
    def obico_save_config(name):
        data = request.get_json(silent=True) or {}
        enabled = data.get("enabled", False)
        if not isinstance(enabled, bool):
            return jsonify(ok=False, message="Enabled must be true or false"), 400
        try:
            with obico_settings_lock:
                cfg = _obico_candidate(name, data)[1] if enabled else None
                _store_obico_settings(name, cfg)
            return jsonify(ok=True, enabled=enabled, message="Obico configuration saved")
        except LookupError as exc:
            return jsonify(ok=False, message=str(exc)), 404
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(ok=False, message=str(exc)), 503
        except Exception:
            logger.error("Could not save/apply Obico configuration")
            return jsonify(ok=False, message="Could not save/apply Obico configuration; check the service"), 500

    @app.route(prefix + "/api/obico/create/<name>", methods=["POST"])
    @app.route("/api/obico/create/<name>", methods=["POST"])
    @admin_required
    def obico_create_printer(name):
        """Create/connect the selected installed Bambu printer, keeping tokens private."""
        from .bambu_obico import server_url
        from .obico_client import ObicoClient
        from .obico_settings import prepare_obico_config
        data = request.get_json(silent=True) or {}
        try:
            with obico_settings_lock:
                printer = _obico_printer(name)
                if not printer:
                    raise LookupError("Printer not found")
                if printer.get("type", "bambulab").lower() == "klipper":
                    raise ValueError("Klipper printers use their existing Obico agent")
                if obico_manager is None:
                    raise RuntimeError("Bambu Obico bridge is unavailable; restart with the updated service")
                server = server_url(data.get("server"))
                username = str(data.get("username") or "").strip()
                password = str(data.get("password") or "")
                saved = _get_obico_config_for_printer(name)
                if password == "********":
                    if server != saved.get("server") or username != saved.get("username"):
                        raise ValueError("Re-enter the Obico password after changing the server or username")
                    password = saved.get("password", "")
                if not username or not password:
                    raise ValueError("Enter the Obico address, username and password")
                client = ObicoClient(server, username, password, 0)
                # Installation-specific, stable physical identity: names can repeat
                # between sites or change without changing the physical printer.
                salt = str(web_config.get("admin_api_key") or app.secret_key).encode()
                physical_id = str(printer.get("serial") or printer.get("host") or name).encode()
                registration_key = hmac.new(salt, physical_id, hashlib.sha256).hexdigest()[:24]
                try:
                    if (saved.get("server") == server and saved.get("username") == username
                            and saved.get("password") == password and saved.get("printer_id") and saved.get("auth_token")):
                        registered = {"id": saved["printer_id"], "auth_token": saved["auth_token"]}
                        registration_key = saved.get("registration_key")
                    else:
                        registered = client.ensure_printer(printer["name"], registration_key)
                finally:
                    if client._session:
                        client._session.close()
                same = server == saved.get("server") and registered["id"] == saved.get("printer_id")
                cfg = prepare_obico_config({
                    "server": server, "username": username, "password": password,
                    "printer_id": registered["id"], "auth_token": registered["auth_token"],
                    "registration_key": registration_key,
                    "allow_remote_control": saved.get("allow_remote_control", False) if same else False,
                }, {}, "bambulab")
                _store_obico_settings(name, cfg)
            # Tokens never leave the server. Reloading settings returns the usual mask.
            return jsonify(ok=True, enabled=True, printer_id=cfg["printer_id"],
                           message="Printer connected to Obico")
        except LookupError as exc:
            return jsonify(ok=False, message=str(exc)), 404
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(ok=False, message=str(exc)), 503
        except Exception:
            logger.error("Could not register/apply Obico printer")
            return jsonify(ok=False, message="Could not connect the printer to Obico; check the service"), 502

    @app.route(prefix + "/api/obico/test", methods=["POST"])
    @app.route("/api/obico/test", methods=["POST"])
    @admin_required
    def obico_test_connection():
        data = request.get_json(silent=True) or {}
        name = str(data.get("printer_name") or "").strip()
        try:
            printer, cfg = _obico_candidate(name, data)
            if printer.get("type", "bambulab").lower() != "klipper":
                from .bambu_obico import linked_printer
                linked_printer(cfg)
            from .obico_client import ObicoClient
            client = ObicoClient(cfg["server"], cfg["username"], cfg["password"], cfg["printer_id"])
            try:
                status = client.fetch_status()
            finally:
                if client._session:
                    client._session.close()
            if not status.get("connected"):
                return jsonify(ok=False, message="Obico account or printer could not be verified"), 502
            return jsonify(ok=True, state=status.get("state", "unknown"),
                           watching=status.get("watching", False))
        except LookupError as exc:
            return jsonify(ok=False, message=str(exc)), 404
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        except Exception:
            return jsonify(ok=False, message="Could not test the Obico connection"), 502

    # ── UI Preferences API ────────────────────────────────

    @app.route(prefix + "/api/ui/config", methods=["GET"])
    @app.route("/api/ui/config", methods=["GET"])
    @login_required
    def ui_get_config():
        """Get UI preferences (timezone, locale, etc.)."""
        ui = app_config.get("ui", {})
        return jsonify({
            "timezone": ui.get("timezone", ""),
            "locale": ui.get("locale", "en-AU"),
            "job_auto_clear_days": ui.get("job_auto_clear_days", 0),
            "failed_printer_timeout_minutes": ui.get(
                "failed_printer_timeout_minutes", 5
            ),
        })

    @app.route(prefix + "/api/ui/config", methods=["POST"])
    @app.route("/api/ui/config", methods=["POST"])
    @admin_required
    def ui_save_config():
        """Save UI preferences to config.yaml."""
        data = request.get_json(silent=True) or {}
        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            file_config = load_yaml_config(config_path)
            ui = file_config.get("ui", {})
            if "job_auto_clear_days" in data:
                days = data["job_auto_clear_days"]
                if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 3650:
                    return jsonify({
                        "ok": False,
                        "message": "Auto-clear must be a whole number between 0 and 3650 days.",
                    }), 400
                ui["job_auto_clear_days"] = days
            if "timezone" in data:
                ui["timezone"] = data["timezone"].strip()
            if "locale" in data:
                ui["locale"] = data["locale"].strip()
            if "failed_printer_timeout_minutes" in data:
                timeout = float(data["failed_printer_timeout_minutes"])
                if not 0 <= timeout <= 1440:
                    return jsonify({
                        "ok": False,
                        "message": "Failed-printer timeout must be between 0 and 1440 minutes.",
                    }), 400
                ui["failed_printer_timeout_minutes"] = timeout
            file_config["ui"] = ui
            save_yaml_config(config_path, file_config)
            app_config["ui"] = ui
            if hasattr(farm_manager, "set_failure_timeout"):
                farm_manager.set_failure_timeout(
                    float(ui.get("failed_printer_timeout_minutes", 5)) * 60
                )
            return jsonify({"ok": True})
        except Exception as e:
            logger.error(f"Failed to save UI config: {e}")
            return jsonify({"ok": False, "message": str(e)}), 500

    # ── Spoolman Config API ───────────────────────────────

    @app.route(prefix + "/api/spoolman/config", methods=["GET"])
    @app.route("/api/spoolman/config", methods=["GET"])
    @admin_required
    def spoolman_get_config():
        """Get current Spoolman configuration."""
        sm = app_config.get("spoolman", {})
        return jsonify({"url": sm.get("url", "")})

    @app.route(prefix + "/api/spoolman/config", methods=["POST"])
    @app.route("/api/spoolman/config", methods=["POST"])
    @admin_required
    def spoolman_save_config():
        """Save Spoolman configuration to config.yaml."""
        data = request.get_json(silent=True) or {}
        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            file_config = load_yaml_config(config_path)

            sm = file_config.get("spoolman", {})
            url = data.get("url", "").strip().rstrip("/")
            sm["url"] = url
            file_config["spoolman"] = sm

            save_yaml_config(config_path, file_config)

            app_config["spoolman"] = sm

            return jsonify({"ok": True, "message": "Spoolman configuration saved. Restart service to apply."})
        except Exception as e:
            logger.error(f"Failed to save Spoolman config: {e}")
            return jsonify({"ok": False, "message": str(e)}), 500

    @app.route(prefix + "/api/spoolman/test", methods=["POST"])
    @app.route("/api/spoolman/test", methods=["POST"])
    @admin_required
    def spoolman_test_connection():
        """Test connectivity to a Spoolman instance."""
        data = request.get_json(silent=True) or {}
        url = data.get("url", "").strip().rstrip("/")
        if not url:
            return jsonify({"ok": False, "message": "URL is required"}), 400
        try:
            import requests as _requests
            info_res = _requests.get(url + "/api/v1/info", timeout=5)
            info_res.raise_for_status()
            info = info_res.json()

            health_res = _requests.get(url + "/api/v1/health", timeout=5)
            health = health_res.json() if health_res.ok else {}

            return jsonify({
                "ok": True,
                "version": info.get("version", "unknown"),
                "healthy": health.get("status") == "healthy",
                "db_type": info.get("db_type", "unknown"),
            })
        except _requests.ConnectionError:
            return jsonify({"ok": False, "message": f"Cannot connect to {url}"}), 502
        except Exception as e:
            return jsonify({"ok": False, "message": str(e)}), 500

    # ── Camera helpers ────────────────────────────────────

    def _detect_klipper_webcam(printer):
        """Try to auto-detect the webcam URL from Moonraker's /server/webcams/list."""
        try:
            import requests as _requests
            base = f"http://{printer.host}:{printer.port}"
            resp = _requests.get(f"{base}/server/webcams/list", timeout=5)
            if resp.status_code == 200:
                webcams = resp.json().get("result", {}).get("webcams", [])
                for wc in webcams:
                    stream_url = wc.get("stream_url") or wc.get("snapshot_url") or ""
                    if stream_url:
                        # Resolve relative URLs
                        if stream_url.startswith("/"):
                            stream_url = f"http://{printer.host}{stream_url}"
                        return stream_url
        except Exception as e:
            logger.warning(f"Failed to detect Klipper webcam for {printer.name}: {e}")
        return ""

    # ── Camera API ────────────────────────────────────────

    # Long-lived MJPEG streams each hold a web-server thread, so cap them.
    # The dashboard and camera wall use snapshot polling instead.
    mjpeg_stream_slots = threading.BoundedSemaphore(4)
    mjpeg_max_seconds = 600

    def _camera_access_error(name):
        """Students may not view cameras on staff-only printers."""
        if not (is_admin() or _check_admin_api_key()) and _is_staff_only_printer(name):
            return Response("Camera is restricted to staff", status=403)
        return None

    def _ensure_camera(name):
        """Start (or keep alive) the shared upstream camera for a printer.

        Returns (ok, message, status_code).
        """
        printer = farm_manager.get_printer(name)
        if not printer:
            return False, f"Printer '{name}' not found", 404
        printer_type = farm_manager.get_printer_type(name)
        if printer_type == "klipper":
            camera_url = getattr(printer, 'camera_url', '')
            if not camera_url:
                # Try auto-detecting from Moonraker
                camera_url = _detect_klipper_webcam(printer)
            if not camera_url:
                return False, "No camera URL configured or detected for this Klipper printer", 400
            camera_manager.start_http_camera(name, camera_url)
        else:
            camera_manager.start_camera(
                name,
                printer.host,
                printer.access_code,
                getattr(printer, "camera_port", 6000),
                getattr(printer, "tls_fingerprints", {}).get("camera", ""),
            )
        return True, f"Camera started for '{name}'", 200

    @app.route(prefix + "/api/camera/<name>/start", methods=["POST"])
    @app.route("/api/camera/<name>/start", methods=["POST"])
    @login_required
    def camera_start(name):
        """Start (or join) the shared camera stream for a printer."""
        if not camera_manager:
            return jsonify({"ok": False, "message": "Camera manager not available"}), 503
        if _camera_access_error(name):
            return jsonify({"ok": False, "message": "Camera is restricted to staff"}), 403
        ok, message, code = _ensure_camera(name)
        return jsonify({"ok": ok, "message": message}), code

    @app.route(prefix + "/api/camera/<name>/stop", methods=["POST"])
    @app.route("/api/camera/<name>/stop", methods=["POST"])
    @admin_required
    def camera_stop(name):
        """Force-stop a shared camera stream for every viewer (staff only).

        Viewers who just want to hide a feed stop polling locally; idle
        cameras are stopped automatically once nobody is watching.
        """
        if not camera_manager:
            return jsonify({"ok": False, "message": "Camera manager not available"}), 503
        camera_manager.stop_camera(name)
        return jsonify({"ok": True, "message": f"Camera stopped for '{name}'"})

    @app.route(prefix + "/api/camera/<name>/snapshot")
    @app.route("/api/camera/<name>/snapshot")
    @login_required
    def camera_snapshot(name):
        """Return the latest JPEG frame; 304 when the viewer already has it."""
        if not camera_manager:
            return Response("Camera manager not available", status=503)
        denied = _camera_access_error(name)
        if denied:
            return denied
        camera_manager.touch(name)
        frame, frame_at = camera_manager.get_frame_with_time(name)
        if frame is None:
            return Response("No frame available", status=404)
        etag = f'"{int(frame_at * 1000)}"'
        headers = {"Cache-Control": "no-cache", "ETag": etag}
        if request.headers.get("If-None-Match") == etag:
            return Response(status=304, headers=headers)
        return Response(frame, mimetype="image/jpeg", headers=headers)

    @app.route(prefix + "/api/printer/<name>/thumbnail")
    @app.route("/api/printer/<name>/thumbnail")
    @login_required
    def printer_job_thumbnail(name):
        """Thumbnail of the job this printer is currently running, from the file library."""
        denied = _camera_access_error(name)
        if denied:
            return denied
        if not file_library or not farm_manager.get_printer(name):
            return Response(status=404)
        for job in job_queue.get_active_jobs():
            if job.get("printer_name") != name:
                continue
            lib_file = file_library.find_by_path(job.get("file_path") or "")
            thumb_path = (lib_file or {}).get("thumbnail_path")
            if thumb_path and os.path.exists(thumb_path):
                abs_path = os.path.abspath(thumb_path)
                return send_from_directory(
                    os.path.dirname(abs_path),
                    os.path.basename(abs_path),
                    mimetype="image/png",
                    max_age=60,
                )
        return Response(status=404)

    @app.route(prefix + "/api/camera/<name>/stream")
    @app.route("/api/camera/<name>/stream")
    @login_required
    def camera_stream(name):
        """MJPEG stream — multipart/x-mixed-replace boundary push.

        Limited to a few concurrent viewers for at most ten minutes each so
        streams cannot starve the web server's worker threads.
        """
        if not camera_manager:
            return Response("Camera manager not available", status=503)
        denied = _camera_access_error(name)
        if denied:
            return denied
        if not mjpeg_stream_slots.acquire(blocking=False):
            return Response(
                "Too many live camera streams; use the snapshot view",
                status=503,
                headers={"Retry-After": "30"},
            )

        def generate():
            try:
                deadline = time.monotonic() + mjpeg_max_seconds
                last_sent = None
                last_write = 0.0
                while time.monotonic() < deadline:
                    camera_manager.touch(name)
                    frame, frame_at = camera_manager.get_frame_with_time(name)
                    # Send new frames, and resend the current one every few
                    # seconds so a disconnected viewer is noticed (and its
                    # slot freed) even when the camera has stalled.
                    if frame and (frame_at != last_sent or time.monotonic() - last_write > 5):
                        last_sent = frame_at
                        last_write = time.monotonic()
                        yield (b"--frame\r\n"
                               b"Content-Type: image/jpeg\r\n\r\n" +
                               frame + b"\r\n")
                    time.sleep(0.5)
            finally:
                mjpeg_stream_slots.release()

        return Response(generate(),
                        mimetype="multipart/x-mixed-replace; boundary=frame",
                        headers={"Cache-Control": "no-cache"})

    @app.route(prefix + "/api/camera/status")
    @app.route("/api/camera/status")
    @login_required
    def camera_status():
        """Get streaming status for all cameras."""
        if not camera_manager:
            return jsonify({})
        return jsonify(camera_manager.get_status())

    @app.route(prefix + "/api/camera/status/details")
    @app.route("/api/camera/status/details")
    @login_required
    def camera_status_details():
        """Get detailed streaming/stale status for all cameras."""
        if not camera_manager:
            return jsonify({})
        return jsonify(camera_manager.get_detailed_status())

    # ── OctoPrint-Compatible API (for OrcaSlicer) ─────────

    def _check_octoprint_api_key():
        """Accept personal credentials and the legacy shared upload key."""
        g.orca_username = ""
        key = request.headers.get("X-Api-Key", "")
        if not orca_upload_key or not key:
            return False
        if secrets.compare_digest(orca_upload_key, key):
            return True
        try:
            identity = orca_credentials.loads(key)
        except BadSignature:
            return False
        if not isinstance(identity, dict):
            return False
        username = identity.get("username")
        role = identity.get("role")
        if not isinstance(username, str) or not username or role not in ("student", "staff"):
            return False
        if role == "student":
            names = {
                _normalise_access_name(username),
                _normalise_access_name(identity.get("display_name", "")),
            } - {""}
            access = _get_student_access_config()
            if names.intersection(_access_entries(access.get("banlist", []))):
                return False
            if not names.intersection(_access_entries(access.get("allowlist", []))):
                return False
        g.orca_username = username
        return True

    def octoprint_api_key_required(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not _check_octoprint_api_key():
                return jsonify({"error": "Invalid Orca API key"}), 403
            return f(*args, **kwargs)
        return decorated

    @app.route(prefix + "/api/version")
    @app.route("/api/version")
    @octoprint_api_key_required
    def octoprint_version():
        """OctoPrint version endpoint — OrcaSlicer checks this to verify connection."""
        return jsonify({
            "api": "0.1",
            "server": "1.10.0",
            "text": "OctoPrint 1.10.0 (The Print Farm)",
        })

    @app.route(prefix + "/api/connection")
    @app.route("/api/connection")
    @octoprint_api_key_required
    def octoprint_connection():
        """OctoPrint connection status — tells OrcaSlicer we're operational."""
        return jsonify({
            "current": {
                "state": "Operational",
                "port": "VIRTUAL",
                "baudrate": 250000,
                "printerProfile": "_default",
            },
            "options": {
                "ports": ["VIRTUAL"],
                "baudrates": [250000],
                "printerProfiles": [{"id": "_default", "name": "The Print Farm"}],
            },
        })

    @app.route(prefix + "/api/printer")
    @app.route("/api/printer")
    @octoprint_api_key_required
    def octoprint_printer():
        """OctoPrint printer state — minimal response for compatibility."""
        return jsonify({
            "state": {
                "text": "Operational",
                "flags": {
                    "operational": True,
                    "printing": False,
                    "cancelling": False,
                    "pausing": False,
                    "error": False,
                    "paused": False,
                    "ready": True,
                    "sdReady": False,
                    "closedOrError": False,
                },
            },
            "temperature": {},
        })

    @app.route(prefix + "/api/files/local", methods=["POST"])
    @app.route("/api/files/local", methods=["POST"])
    @app.route(prefix + "/api/files/local/<printer_target>", methods=["POST"])
    @app.route("/api/files/local/<printer_target>", methods=["POST"])
    @app.route("/<printer_target>/api/files/local", methods=["POST"])
    @octoprint_api_key_required
    def octoprint_upload(printer_target=None):
        """OctoPrint file upload — receives G-code from OrcaSlicer.
        
        If printer_target is provided in the URL, the job is assigned directly
        to that printer. Otherwise it enters the general queue.
        """
        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        file = request.files["file"]
        if not file.filename or not allowed_file(file.filename):
            return jsonify({"error": "Invalid file type"}), 400

        original_name = secure_filename(file.filename)
        unique_name = f"{uuid.uuid4().hex}_{original_name}"
        file_path = os.path.join(job_queue.upload_dir, unique_name)
        file.save(file_path)
        try:
            validate_print_file(file_path)
        except InvalidPrintFile as exc:
            try:
                os.unlink(file_path)
            except OSError:
                pass
            return jsonify({"error": str(exc)}), 400

        # If filename looks like an OrcaSlicer temp name (e.g. 97188.0.gcode),
        # try to extract the real model name from gcode metadata
        if re.match(r"^\d+\.\d+\.gcode$", original_name) and original_name.endswith(".gcode"):
            model_name = parse_gcode_model_name(file_path)
            if model_name:
                original_name = secure_filename(str(model_name))[:200] + ".gcode"

        # Check if OrcaSlicer wants to print immediately
        print_flag = request.form.get("print", "false").lower() == "true"
        meta = parse_gcode_metadata(file_path)

        job_id = job_queue.add_job(
            filename=unique_name,
            original_name=original_name,
            file_path=file_path,
            copies=1,
            priority=10 if print_flag else 0,
            notes="Uploaded from OrcaSlicer",
            submitted_by=g.orca_username,
            print_time_seconds=meta.get("print_time_seconds"),
        )

        # Notify
        from .notifications import NotificationManager
        NotificationManager(app_config).notify(
            "job_submitted",
            f"New Job — {original_name}",
            f"Job #{job_id} submitted via OrcaSlicer.\nFile: {original_name}",
        )

        # If a printer target is specified (per-printer virtual printer),
        # tag the job with that printer immediately so it shows in the UI
        # before the slow metadata parse below.
        if printer_target:
            client = farm_manager.get_printer(printer_target)
            if not client:
                job_queue.cancel_job(job_id)
                return jsonify({"error": f"Printer '{printer_target}' not found"}), 404
            conn = job_queue._get_conn()
            conn.execute("UPDATE jobs SET printer_name = ? WHERE id = ?",
                         (printer_target, job_id))
            conn.commit()
            conn.close()

        # Add to file library (metadata parsing can be slow on large gcode files)
        if file_library:
            try:
                file_library.add_file(
                    original_name=original_name,
                    stored_name=unique_name,
                    file_path=file_path,
                    file_size=os.path.getsize(file_path),
                    uploaded_by=g.orca_username or "OrcaSlicer",
                    metadata=meta,
                )
            except Exception as e:
                logger.warning(f"OrcaSlicer upload: failed to add to library: {e}")

        logger.info(f"OrcaSlicer upload: {original_name} -> job {job_id}"
                    f" (print={print_flag}, printer={printer_target or 'queue'})")

        # OctoPrint-style response
        return jsonify({
            "files": {
                "local": {
                    "name": original_name,
                    "display": original_name,
                    "path": original_name,
                    "origin": "local",
                },
            },
            "done": True,
        }), 201

    # Per-printer OctoPrint compat routes (version/connection/printer)
    @app.route(prefix + "/api/version/<printer_target>")
    @app.route("/api/version/<printer_target>")
    @app.route("/<printer_target>/api/version")
    @octoprint_api_key_required
    def octoprint_version_printer(printer_target):
        p = farm_manager.get_printer(printer_target)
        name = printer_target if p else "Unknown"
        return jsonify({
            "api": "0.1",
            "server": "1.10.0",
            "text": f"OctoPrint 1.10.0 ({name})",
        })

    @app.route(prefix + "/api/connection/<printer_target>")
    @app.route("/api/connection/<printer_target>")
    @app.route("/<printer_target>/api/connection")
    @octoprint_api_key_required
    def octoprint_connection_printer(printer_target):
        p = farm_manager.get_printer(printer_target)
        connected = p.is_connected() if p else False
        return jsonify({
            "current": {
                "state": "Operational" if connected else "Closed",
                "port": "VIRTUAL",
                "baudrate": 250000,
                "printerProfile": "_default",
            },
            "options": {
                "ports": ["VIRTUAL"],
                "baudrates": [250000],
                "printerProfiles": [{"id": "_default", "name": printer_target}],
            },
        })

    @app.route(prefix + "/api/printer/<printer_target>")
    @app.route("/api/printer/<printer_target>")
    @app.route("/<printer_target>/api/printer")
    @octoprint_api_key_required
    def octoprint_printer_target(printer_target):
        p = farm_manager.get_printer(printer_target)
        connected = p.is_connected() if p else False
        printing = False
        if p and connected:
            from .bambu_client import PrintStatus
            printing = p.state.status == PrintStatus.RUNNING
        return jsonify({
            "state": {
                "text": "Printing" if printing else ("Operational" if connected else "Closed"),
                "flags": {
                    "operational": connected,
                    "printing": printing,
                    "cancelling": False,
                    "pausing": False,
                    "error": False,
                    "paused": False,
                    "ready": connected and not printing,
                    "sdReady": False,
                    "closedOrError": not connected,
                },
            },
            "temperature": {},
        })

    # ── Printer Pool Config ───────────────────────────────
    @app.route(prefix + "/api/pool/config", methods=["GET"])
    @app.route("/api/pool/config", methods=["GET"])
    @admin_required
    def pool_get_config():
        pool = app_config.get("pool", {})
        all_printers = [p["name"] for p in app_config.get("printers", [])]
        return jsonify({
            "enabled": pool.get("enabled", False),
            "printers": pool.get("printers", []),
            "all_printers": all_printers,
        })

    @app.route(prefix + "/api/pool/config", methods=["POST"])
    @app.route("/api/pool/config", methods=["POST"])
    @admin_required
    def pool_save_config():
        data = request.get_json(silent=True) or {}
        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            file_config = load_yaml_config(config_path)

            pool = file_config.get("pool", {})
            pool["enabled"] = bool(data.get("enabled", False))
            pool["printers"] = list(data.get("printers", []))
            file_config["pool"] = pool

            save_yaml_config(config_path, file_config)

            app_config["pool"] = pool

            return jsonify({"ok": True, "message": "Pool configuration saved."})
        except Exception as e:
            logger.error(f"Failed to save pool config: {e}")
            return jsonify({"ok": False, "message": str(e)}), 500

    # ── Notification Config ───────────────────────────────
    @app.route(prefix + "/api/notifications/config", methods=["GET"])
    @app.route("/api/notifications/config", methods=["GET"])
    @admin_required
    def notifications_get_config():
        n = app_config.get("notifications", {})
        saved_discord = n.get("discord", {})
        discord = {k: v for k, v in saved_discord.items() if k != "webhook_url"}
        webhook_configured = bool(saved_discord.get("webhook_url"))
        discord["webhook_configured"] = webhook_configured
        discord["webhook_url"] = saved_discord.get("webhook_url", "")
        return jsonify({
            "enabled": n.get("enabled", False),
            "events": n.get("events", {}),
            "email": {k: v for k, v in n.get("email", {}).items() if k != "password"},
            "discord": discord,
        })

    @app.route(prefix + "/api/notifications/config", methods=["POST"])
    @app.route("/api/notifications/config", methods=["POST"])
    @admin_required
    def notifications_save_config():
        data = request.get_json(silent=True) or {}
        config_path = os.environ.get("FARM_CONFIG", "config/config.yaml")
        try:
            file_config = load_yaml_config(config_path)

            n = file_config.get("notifications", {})
            n["enabled"] = bool(data.get("enabled", False))
            n["events"] = data.get("events", n.get("events", {}))

            # Email settings
            email_data = data.get("email", {})
            email = n.get("email", {})
            email["enabled"] = bool(email_data.get("enabled", False))
            email["smtp_host"] = email_data.get("smtp_host", email.get("smtp_host", ""))
            email["smtp_port"] = int(email_data.get("smtp_port", email.get("smtp_port", 587)))
            email["use_tls"] = bool(email_data.get("use_tls", email.get("use_tls", True)))
            email["username"] = email_data.get("username", email.get("username", ""))
            # Only update password if provided (non-empty)
            if email_data.get("password"):
                email["password"] = email_data["password"]
            email["from_address"] = email_data.get("from_address", email.get("from_address", ""))
            email["to_addresses"] = email_data.get("to_addresses", email.get("to_addresses", []))
            n["email"] = email

            # Discord settings
            discord_data = data.get("discord", {})
            discord = n.get("discord", {})
            discord["enabled"] = bool(discord_data.get("enabled", False))
            webhook_url = str(discord_data.get("webhook_url", "")).strip()
            if webhook_url and webhook_url != "********":
                discord["webhook_url"] = webhook_url
            n["discord"] = discord

            file_config["notifications"] = n
            save_yaml_config(config_path, file_config)

            app_config["notifications"] = n
            return jsonify({"ok": True, "message": "Notification settings saved."})
        except Exception as e:
            logger.error(f"Failed to save notification config: {e}")
            return jsonify({"ok": False, "message": str(e)}), 500

    @app.route(prefix + "/api/notifications/test/email", methods=["POST"])
    @app.route("/api/notifications/test/email", methods=["POST"])
    @admin_required
    def notifications_test_email():
        from .notifications import NotificationManager
        nm = NotificationManager(app_config)
        return jsonify(nm.test_email())

    @app.route(prefix + "/api/notifications/test/discord", methods=["POST"])
    @app.route("/api/notifications/test/discord", methods=["POST"])
    @admin_required
    def notifications_test_discord():
        from .notifications import NotificationManager
        nm = NotificationManager(app_config)
        return jsonify(nm.test_discord())

    # ── Software Update ───────────────────────────────────

    @app.route(prefix + "/api/update/check", methods=["GET"])
    @app.route("/api/update/check", methods=["GET"])
    @staff_session_required
    def update_check():
        """Check for available git updates without applying them."""
        try:
            result = json.loads(
                _run_privileged_helper("update-check", timeout=90)
            )
            return jsonify({
                "ok": True,
                "current_commit": result.get("current_commit", ""),
                "updates_available": int(result.get("updates_available", 0)),
                "commits": result.get("commits", []),
            })
        except subprocess.TimeoutExpired:
            return jsonify({"ok": False, "message": "git fetch timed out"})
        except Exception as e:
            logger.error(f"Update check failed: {e}")
            return jsonify({"ok": False, "message": "Update check failed — see server logs"})

    @app.route(prefix + "/api/update/apply", methods=["POST"])
    @app.route("/api/update/apply", methods=["POST"])
    @staff_session_required
    def update_apply():
        """Run git pull and restart the service."""
        states = farm_manager.get_all_states()
        safe_statuses = {"IDLE", "FINISH", "FAILED"}
        configured_names = {
            str(printer.get("name", "")).strip()
            for printer in app_config.get("printers", [])
            if isinstance(printer, dict) and str(printer.get("name", "")).strip()
        }
        printer_blockers = [
            f"{name} (missing)"
            for name in sorted(configured_names - set(states))
        ]
        printer_blockers.extend(
            f"{name} ({'offline' if not state.get('connected') else str(state.get('status', 'UNKNOWN')).upper()})"
            for name, state in states.items()
            if not state.get("connected")
            or str(state.get("status", "")).upper() not in safe_statuses
        )
        busy_jobs = [
            job
            for job in job_queue.get_active_jobs()
            if str(job.get("status", "")).lower()
            in {"assigned", "uploading", "printing", "paused"}
        ]
        if printer_blockers or busy_jobs:
            details = [f"printer {blocker}" for blocker in printer_blockers]
            details.extend(f"job #{job.get('id')}" for job in busy_jobs)
            return jsonify({
                "ok": False,
                "message": "Update refused because safe idle state could not be confirmed: "
                + ", ".join(details),
            }), 409
        try:
            output = _run_privileged_helper("update-apply", timeout=360)
            # Restart service after the response is delivered
            def _delayed_restart():
                time.sleep(2)
                try:
                    _run_privileged_helper("restart-service", timeout=30)
                except Exception as exc:
                    logger.error("Delayed service restart failed: %s", exc)
            threading.Thread(target=_delayed_restart, daemon=True).start()
            return jsonify({"ok": True, "message": output, "restarting": True})
        except subprocess.TimeoutExpired:
            return jsonify({"ok": False, "message": "git pull timed out"})
        except Exception as e:
            logger.error(f"Update apply failed: {e}")
            return jsonify({"ok": False, "message": "Update apply failed — see server logs"})

    # ── REST API v1 ───────────────────────────────────────
    api_v1 = create_api_v1(
        farm_manager=farm_manager,
        job_queue=job_queue,
        camera_manager=camera_manager,
        api_key=admin_api_key,
        config=config,
        file_library=file_library,
        send_job_fn=_send_job_to_printer,
        parse_filaments_fn=parse_gcode_filaments,
        parse_model_name_fn=parse_gcode_model_name,
        parse_metadata_fn=parse_gcode_metadata,
        wrap_gcode_fn=wrap_gcode_as_3mf,
        spoolman_client=spoolman_client,
    )
    app.register_blueprint(api_v1, url_prefix=prefix + "/api/v1")
    if prefix:
        app.register_blueprint(api_v1, url_prefix="/api/v1", name="api_v1_nopfx")

    app.extensions["print_farm"] = {
        "send_job": _send_job_to_printer,
    }
    return app


def start_web_server(app, host="127.0.0.1", port=5000):
    """Start the production WSGI server in a background daemon thread."""
    from waitress import serve

    thread = threading.Thread(
        target=lambda: serve(
            app,
            host=host,
            port=port,
            threads=16,
            channel_timeout=120,
            clear_untrusted_proxy_headers=True,
        ),
        daemon=True,
        name="web-ui",
    )
    thread.start()
    logger.info(f"Web UI started at http://{host}:{port}")
    return thread
