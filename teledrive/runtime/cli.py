import argparse
import logging
import os
import signal
import sys

from ..config import AppConfig
from ..services.crypto import CRYPTO_AVAILABLE
from ..utils import env_bool
from ..web.app import create_app
from .lock import InstanceLock

log = logging.getLogger("teledrive")


def print_banner(ctx, host, port):
    tg_state = (
        f"configured ({ctx.cfg.telegram_source})"
        if ctx.cfg.telegram_configured
        else "not configured - owner must finish /setup once"
    )
    url_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    lines = [
        "",
        "  " + "=" * 62,
        f"   {ctx.cfg.app_name} {ctx.cfg.version} - build {ctx.cfg.build_stamp}",
        "  " + "-" * 62,
        f"   Local URL        http://{url_host}:{port}/",
        f"   Telegram         {tg_state}",
        f"   Storage dir      {ctx.storage.root}",
        f"   Encryption       {'available' if CRYPTO_AVAILABLE else 'unavailable (install cryptography)'}",
        f"   Debug mode       {'ON' if ctx.cfg.debug else 'off'}",
        f"   Accounts         {ctx.auth.count()}",
        "  " + "=" * 62,
        "   Data, session files, and JSON indexes are never served by Flask.",
        "   Telegram sessions are stored per account on this server.",
        "",
    ]
    print("\n".join(lines), flush=True)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="teledrive",
        add_help=True,
        description="TeleDrive - Telegram-backed personal cloud drive",
    )
    parser.add_argument("--api-id", type=int, help="Telegram API ID")
    parser.add_argument("--api-hash", help="Telegram API Hash")
    parser.add_argument("--host", help="Bind address")
    parser.add_argument("--port", type=int, help="Port number")
    parser.add_argument("--data-dir", help="Data directory path")
    return parser


def main(argv=None):
    parser = build_parser()
    args, _ = parser.parse_known_args(argv)

    cfg = AppConfig(data_dir=args.data_dir)
    if args.api_id and args.api_hash:
        cfg.set_env_credentials(args.api_id, args.api_hash)
    cfg.load_api_file(extra_dirs=[os.getcwd()])

    host = args.host or cfg.host
    port = args.port or cfg.port

    app = create_app(config=cfg)
    ctx = app.extensions["teledrive"]
    lock = InstanceLock(ctx.storage.root)

    if not env_bool("TELEDRIVE_ALLOW_MULTI", False):
        blocked = lock.acquire()
        if blocked:
            sys.stderr.write(
                f"\n[teledrive] {blocked}.\n"
                "            Stop the other instance first or set TELEDRIVE_ALLOW_MULTI=1.\n\n"
            )
            ctx.shutdown()
            return 2

    if not ctx.cfg.telegram_configured:
        sys.stderr.write(
            "\n[teledrive] No Telegram API credentials configured.\n"
            "            Create the first account in the browser and complete /setup.\n\n"
        )
    if not CRYPTO_AVAILABLE:
        sys.stderr.write(
            "[teledrive] cryptography is not installed; encryption features are disabled.\n"
        )

    for username, user in ctx.auth.list_users().items():
        try:
            ctx.uploads.ensure_loaded(user["id"])
        except Exception:
            log.warning("could not restore upload queue for %s", username)

    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except (ValueError, OSError):
        pass

    print_banner(ctx, host, port)
    try:
        app.run(host=host, port=port, debug=ctx.cfg.debug, threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        ctx.shutdown()
        lock.release()
    return 0
