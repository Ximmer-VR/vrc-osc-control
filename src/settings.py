# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class Settings:
    def __init__(self):
        self.values = {}
        self.filename: Path | None = None

    def load(self, settings_file):
        path = Path(settings_file)
        try:
            with path.open("r", encoding="utf-8") as file:
                values = json.load(file)
        except FileNotFoundError:
            values = {}
        except (OSError, json.JSONDecodeError):
            logger.exception("Could not load settings from %s", path)
            raise
        if not isinstance(values, dict):
            raise ValueError(f"Settings file must contain a JSON object: {path}")
        self.filename = path
        self.values = values
        return self.values

    def save(self):
        if self.filename is None:
            raise RuntimeError("Settings must be loaded before saving")
        try:
            self.filename.parent.mkdir(parents=True, exist_ok=True)
            with self.filename.open("w", encoding="utf-8") as file:
                json.dump(self.values, file, indent=4)
            return True
        except OSError:
            logger.exception("Could not save settings to %s", self.filename)
            return False

    def set(self, key, value):
        if not isinstance(value, (str, int, float, bool, list, dict)) and value is not None:
            value = str(value)
        self.values[key] = value

    def get(self, key, default=None):
        if key not in self.values:
            self.set(key, default)
            self.save()
        return self.values[key]


settings = Settings()
