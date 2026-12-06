"""Command-line entry point for portfolio copying only."""
import argparse
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = PROJECT_ROOT / "instance.yaml"


def _load_project_env() -> None:
    load_dotenv(dotenv_path=PROJECT_ROOT / ".env")


def main() -> int:
    _load_project_env()
    parser = argparse.ArgumentParser(prog="cartel")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    config_path = DEFAULT_CONFIG
    import yaml
    raw_config = yaml.safe_load(config_path.read_text()) or {}
    from .i18n import set_locale
    set_locale(raw_config.get("interface_language", "ru"))
    from .copy import run as run_portfolio
    mode=str(raw_config.get('mode','service')).strip().lower()
    if mode=='standalone':
        return run_portfolio(config_path,once=args.once,check=args.check,standalone=True)
    if mode!='service':
        print("CONFIG: mode must be 'service' or 'standalone'",flush=True)
        return 2
    from .license import LicenseError, LicenseSession
    try:
        with LicenseSession(raw_config.get("instance")) as license_session:
            return run_portfolio(config_path, once=args.once, check=args.check,
                                 license_session=license_session)
    except LicenseError as exc:
        print(f"LICENSE: {exc}", flush=True)
        return 2
