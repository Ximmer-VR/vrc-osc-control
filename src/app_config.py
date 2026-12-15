# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import os
from pathlib import Path

APP_DATA_DIRECTORY = Path(os.getenv("LOCALAPPDATA", Path.home())) / "VRChatOSCControl"
SETTINGS_FILE = APP_DATA_DIRECTORY / "settings.json"
SHARED_PARAMETERS_FILE = APP_DATA_DIRECTORY / "shared_parameters.json"
DEFAULT_AVATAR_CHANGE_REFRESH_DELAY_MS = 500
