#!/usr/bin/env python3

# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import argparse
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import ttkbootstrap as ttk

from app_config import APP_DATA_DIRECTORY, SETTINGS_FILE
from osc_control_app import OscControlApp
from settings import settings

logger = logging.getLogger("osccontrol")


def configure_logging():
    configured_level = settings.get("log_level", "INFO")
    level = getattr(logging, configured_level, logging.INFO)
    log_path = Path(APP_DATA_DIRECTORY / "app.log").expanduser()
    handlers = [logging.StreamHandler()]
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.insert(0, RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8"))
    except OSError as error:
        print(f"Could not create log file {log_path}: {error}")
    logging.basicConfig(level=logging.INFO)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    logger.setLevel(level)
    if len(handlers) > 1:
        logger.info("Logging initialized at %s", log_path)
    else:
        logger.warning("File logging unavailable; writing logs to stderr")


def resource_path(relative_path):
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")

    return os.path.join(base_path, relative_path)


def set_application_icon(root):
    icon_path = resource_path("resource/icon.ico")
    try:
        root.iconbitmap(str(icon_path))
        logger.info("Loaded application icon from %s", icon_path)
    except Exception:
        logger.exception("Could not load application icon from %s", icon_path)


def set_windows_app_user_model_id():
    if sys.platform != "win32":
        return

    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Ximmer.VRChatOSCControl")
    except Exception:
        logger.exception("Could not set Windows application identity")


def main(argv=None):
    parser = argparse.ArgumentParser(description="VRChat OSC Control")
    parser.add_argument(
        "--auto-connect",
        action="store_true",
        help="Create a share session when a saved avatar with shared parameters loads",
    )
    args = parser.parse_args(argv)
    settings.load(SETTINGS_FILE)
    configure_logging()
    logger.info("Starting VRChat OSC Control")
    set_windows_app_user_model_id()
    root = ttk.App("VRChat OSC Control", theme=settings.get("theme", "bootstrap-dark"))
    set_application_icon(root)
    OscControlApp(root, auto_connect=args.auto_connect)
    root.mainloop()


if __name__ == "__main__":
    main()
