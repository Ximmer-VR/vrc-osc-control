# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import logging
import threading

from app_config import SHARED_PARAMETERS_FILE
from osc_core import (
    Parameter,
    coerce_control_value, extract_oscquery_values, flatten_oscquery_parameters,
    load_avatar_name, load_shared_parameters, match_vrcfury_parameters,
    save_shared_parameters, vrcfury_parameter_suffix,
)

logger = logging.getLogger("osccontrol")
WAITING_FOR_VRCHAT = "Waiting for VRChat"


class ParameterManager:
    def __init__(self, shared_parameters_file=SHARED_PARAMETERS_FILE):
        self._lock = threading.RLock()
        self._shared_parameters_file = shared_parameters_file
        self._active_avatar = WAITING_FOR_VRCHAT
        self._avatar_generation = 0
        self._avatar_name = ""
        self._parameters: dict[str, Parameter] = {}
        self._available_parameters = []
        self._values = {}

    @property
    def active_avatar(self):
        with self._lock:
            return self._active_avatar

    @property
    def avatar_name(self):
        with self._lock:
            return self._avatar_name

    @property
    def parameters(self):
        with self._lock:
            return dict(self._parameters)

    @property
    def available_parameters(self):
        with self._lock:
            return list(self._available_parameters)

    @property
    def values(self):
        with self._lock:
            return dict(self._values)

    def activate_avatar(self, avatar_id):
        with self._lock:
            if not isinstance(avatar_id, str) or not avatar_id or avatar_id == self._active_avatar:
                return False
            self._active_avatar = avatar_id
            self._avatar_generation += 1
            self._avatar_name = ""
            self._parameters = {}
            self._available_parameters = []
            self._values.clear()
            parameters = load_shared_parameters(self._shared_parameters_file, avatar_id)
            avatar_name = load_avatar_name(self._shared_parameters_file, avatar_id)
            self._parameters = {parameter.path: parameter for parameter in parameters}
            self._avatar_name = avatar_name
            return True

    def load_avatar_name(self, avatar_id):
        return load_avatar_name(self._shared_parameters_file, avatar_id)

    def save(self, avatar_name):
        with self._lock:
            save_shared_parameters(
                self._shared_parameters_file, self._active_avatar,
                list(self._parameters.values()), avatar_name,
            )
            self._avatar_name = avatar_name.strip()

    def replace_parameters(self, parameters):
        with self._lock:
            self._parameters = {parameter.path: parameter for parameter in parameters}

    def update_parameter(self, parameter, editing_path=None):
        with self._lock:
            if editing_path is None:
                self._parameters[parameter.path] = parameter
                return
            original = self._parameters[editing_path]
            self._parameters = {
                parameter.path if key == editing_path else key:
                parameter if key == editing_path else item
                for key, item in self._parameters.items()
            }
            if editing_path == parameter.path and original.type != parameter.type:
                self._values.pop(parameter.path, None)

    def remove_parameters(self, paths):
        with self._lock:
            for path in paths:
                self._parameters.pop(path, None)

    def reorder_parameters(self, paths):
        with self._lock:
            self._parameters = {path: self._parameters[path] for path in paths}

    def apply_remap(self, avatar_id, generation, replacements, originals):
        with self._lock:
            if generation != self._avatar_generation or (avatar_id and self._active_avatar != avatar_id):
                return False
            updated = []
            changed = False
            for parameter in self._parameters.values():
                replacement = replacements.get(parameter.path)
                if (
                    replacement is not None
                    and parameter == originals[parameter.path]
                    and replacement.path not in self._parameters
                ):
                    updated.append(replacement)
                    changed = True
                else:
                    updated.append(parameter)
            if changed:
                self._parameters = {parameter.path: parameter for parameter in updated}
            return changed

    def set_value(self, path, value):
        with self._lock:
            self._values[path] = value

    def update_from_osc(self, address, *args):
        with self._lock:
            parameter = self._parameters.get(address)
            if parameter is None or not args:
                return None
            raw_value = args[0] if len(args) == 1 else list(args)
            try:
                value = coerce_control_value(raw_value, parameter.type)
            except (TypeError, ValueError) as error:
                logger.warning("Ignored invalid OSC value for %s: %s", address, error)
                return None
            self._values[address] = value
        logger.debug("Observed OSC parameter path=%r type=%s", address, parameter.type)
        return value

    def update_from_oscquery(self, parameters, values):
        with self._lock:
            self._available_parameters = list(parameters)
            parameter_types = dict(parameters)
            for path, value in (values or {}).items():
                if path not in parameter_types:
                    continue
                try:
                    self._values[path] = coerce_control_value(value, parameter_types[path])
                except (TypeError, ValueError):
                    logger.debug("Ignoring invalid OSCQuery value for %s", path, exc_info=True)

    def read_registration_state(self, parameters, fallback_avatar_id, query, url, on_remap):
        with self._lock:
            values = dict(self._values)
            generation = self._avatar_generation
        avatar_id = None
        available = []
        try:
            state = query.read_document(url)
            available = flatten_oscquery_parameters(state)
            values.update(extract_oscquery_values(state))
            avatar_id = values.get("/avatar/change")
        except Exception:
            logger.debug("Could not read OSCQuery root state before registration", exc_info=True)

        if not isinstance(avatar_id, str) or not avatar_id:
            try:
                avatar_id = query.read_value(url, "/avatar/change")
            except Exception:
                logger.debug("Could not query current avatar ID", exc_info=True)
        if not isinstance(avatar_id, str) or not avatar_id:
            avatar_id = fallback_avatar_id
        if not isinstance(avatar_id, str) or not avatar_id or avatar_id == "Waiting for VRChat":
            raise RuntimeError("Could not determine the current avatar ID from OSCQuery or /avatar/change")

        if available:
            available_paths = {path for path, _ in available}
            for parameter in parameters:
                if vrcfury_parameter_suffix(parameter.path) and parameter.path not in available_paths:
                    values.pop(parameter.path, None)
        for parameter in parameters:
            if parameter.path not in values:
                try:
                    values[parameter.path] = query.read_value(url, parameter.path)
                except Exception:
                    logger.debug("Could not query current value for %s", parameter.path, exc_info=True)
            if values.get(parameter.path) is None:
                values.pop(parameter.path, None)
                continue
            values[parameter.path] = coerce_control_value(
                values[parameter.path], parameter.type
            )
        self._remap_vrcfury_parameters(
            parameters, values, available, avatar_id, generation, query, url, on_remap
        )
        return avatar_id, values

    def _remap_vrcfury_parameters(
        self, parameters, values, available, avatar_id, generation, query, url, on_remap,
        discovered_values=None,
    ):
        missing = [parameter for parameter in parameters if parameter.path not in values]
        if not any(vrcfury_parameter_suffix(parameter.path) for parameter in missing):
            return
        with self._lock:
            if generation != self._avatar_generation or (avatar_id and self._active_avatar != avatar_id):
                logger.warning("Cannot match parameters for an inactive avatar")
                return
            selected = dict(self._parameters)
        selected.update({parameter.path: parameter for parameter in parameters})
        matches = match_vrcfury_parameters(selected.values(), available)
        replacements = {}
        for parameter in missing:
            replacement = matches.get(parameter.path)
            if replacement is None:
                continue
            value = values.get(replacement.path)
            if value is None and discovered_values is not None:
                value = discovered_values.get(replacement.path)
            if value is None:
                try:
                    value = query.read_value(url, replacement.path)
                except (OSError, ValueError, TypeError):
                    logger.debug("Could not query matched parameter %s", replacement.path, exc_info=True)
                    continue
            if value is None:
                continue
            values[replacement.path] = coerce_control_value(value, replacement.type)
            replacements[parameter.path] = replacement
            logger.info("Matched VRCFury parameter %s to %s", parameter.path, replacement.path)
        if not replacements:
            return
        with self._lock:
            if generation != self._avatar_generation:
                logger.warning("Cannot apply parameter matches after the avatar changed")
                return
            originals = {parameter.path: parameter for parameter in parameters}
            parameters[:] = [replacements.get(parameter.path, parameter) for parameter in parameters]

        on_remap(avatar_id, generation, replacements, originals)

    def read_parameter_values(self, parameters, avatar_id, resolve_missing, query, url, on_remap):
        with self._lock:
            generation = self._avatar_generation
        values = {}
        for parameter in parameters:
            try:
                value = query.read_value(url, parameter.path)
            except Exception:
                logger.debug("Could not query current value for %s", parameter.path, exc_info=True)
                value = (
                    None if resolve_missing and vrcfury_parameter_suffix(parameter.path)
                    else self.values.get(parameter.path)
                )
            if value is None:
                continue
            values[parameter.path] = coerce_control_value(value, parameter.type)
        if resolve_missing and any(
            parameter.path not in values and vrcfury_parameter_suffix(parameter.path)
            for parameter in parameters
        ):
            try:
                state = query.read_document(url)
                discovered_values = extract_oscquery_values(state)
                current_avatar = discovered_values.get("/avatar/change")
                if avatar_id and current_avatar and avatar_id != current_avatar:
                    logger.warning("Cannot match parameters: OSCQuery avatar changed")
                else:
                    self._remap_vrcfury_parameters(
                        parameters, values, flatten_oscquery_parameters(state),
                        avatar_id, generation, query, url, on_remap, discovered_values,
                    )
            except (OSError, ValueError, TypeError):
                logger.warning("Could not discover VRCFury parameter replacements", exc_info=True)
        return values
