"""Interactive first-admin setup for Docker, using the mounted private config."""
import getpass
import os
from pathlib import Path
import re

from werkzeug.security import generate_password_hash

from src.config_store import load_config, migrate_api_keys, save_config


def main():
    path = Path(os.environ.get("FARM_CONFIG", "/app/config/config.yaml"))
    template = Path(__file__).with_name("config.example.yaml")
    config = load_config(path if path.exists() else template)
    web = config.setdefault("web", {})
    if config.get("local_users") or web.get("admin_password_hash") or web.get("admin_password"):
        raise SystemExit("Login credentials already exist; this command will not replace them.")

    username = input("Admin username [admin]: ").strip() or "admin"
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", username):
        raise SystemExit("Admin username may contain letters, numbers, dot, underscore and hyphen.")
    password = getpass.getpass("Admin password (at least 12 characters): ")
    if len(password) < 12:
        raise SystemExit("Password must be at least 12 characters.")
    if password != getpass.getpass("Confirm password: "):
        raise SystemExit("Passwords do not match; configuration was not changed.")

    config["local_users"] = [{
        "username": username,
        "password_hash": generate_password_hash(password),
        "role": "staff",
        "display_name": username,
    }]
    migrate_api_keys(config)
    save_config(path, config)
    print(f"Created administrator {username} in {path}. Start or restart the container to load it.")


if __name__ == "__main__":
    main()
