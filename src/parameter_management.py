# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import json
import logging
import urllib.request
from typing import TYPE_CHECKING

from osc_core import (
    coerce_control_value, extract_oscquery_values, flatten_oscquery_parameters,
    match_vrcfury_parameters, query_oscquery_value, vrcfury_parameter_suffix,
)

if TYPE_CHECKING:
    from osc_control_app import OscControlApp

logger = logging.getLogger("osccontrol")


class ParameterManager:
    def __init__(self):
        self.values = {}

    def update_from_osc(self, parameters, address, *args):
        parameter = parameters.get(address)
        if parameter is None or not args:
            return None
        raw_value = args[0] if len(args) == 1 else list(args)
        try:
            value = coerce_control_value(raw_value, parameter.type)
        except (TypeError, ValueError) as error:
            logger.warning("Ignored invalid OSC value for %s: %s", address, error)
            return None
        self.values[address] = value
        logger.debug("Observed OSC parameter path=%r type=%s", address, parameter.type)
        return value

    def update_from_oscquery(self, parameters, values):
        parameter_types = dict(parameters)
        for path, value in (values or {}).items():
            if path not in parameter_types:
                continue
            try:
                self.values[path] = coerce_control_value(value, parameter_types[path])
            except (TypeError, ValueError):
                logger.debug("Ignoring invalid OSCQuery value for %s", path, exc_info=True)


def _read_registration_state(self: "OscControlApp", parameters, fallback_avatar_id):
    values = dict(self.parameter_manager.values)
    avatar_id = None
    available = []
    try:
        request = urllib.request.Request(
            self.oscquery_url, headers={"Accept": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            state = json.loads(response.read().decode("utf-8"))
        available = flatten_oscquery_parameters(state)
        values.update(extract_oscquery_values(state))
        avatar_id = values.get("/avatar/change")
    except Exception:
        logger.debug("Could not read OSCQuery root state before registration", exc_info=True)

    if not isinstance(avatar_id, str) or not avatar_id:
        try:
            avatar_id = query_oscquery_value(self.oscquery_url, "/avatar/change")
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
                values[parameter.path] = query_oscquery_value(
                    self.oscquery_url, parameter.path
                )
            except Exception:
                logger.debug("Could not query current value for %s", parameter.path, exc_info=True)
        if values.get(parameter.path) is None:
            values.pop(parameter.path, None)
            continue
        values[parameter.path] = coerce_control_value(
            values[parameter.path], parameter.type
        )
    self._remap_vrcfury_parameters(parameters, values, available, avatar_id)
    return avatar_id, values


def _remap_vrcfury_parameters(self: "OscControlApp", parameters, values, available, avatar_id, discovered_values=None):
    missing = [parameter for parameter in parameters if parameter.path not in values]
    if not any(vrcfury_parameter_suffix(parameter.path) for parameter in missing):
        return
    if avatar_id and self.active_avatar != avatar_id:
        logger.warning("Cannot match parameters for an inactive avatar")
        return
    selected = dict(self.parameters)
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
                value = query_oscquery_value(self.oscquery_url, replacement.path)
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
    originals = {parameter.path: parameter for parameter in parameters}
    parameters[:] = [replacements.get(parameter.path, parameter) for parameter in parameters]

    self.root.after(
        0, lambda: self._apply_vrcfury_parameter_remap(avatar_id, replacements, originals)
    )


def _read_parameter_values(self: "OscControlApp", parameters, avatar_id=None, resolve_missing=True):
    values = {}
    for parameter in parameters:
        try:
            value = query_oscquery_value(self.oscquery_url, parameter.path)
        except Exception:
            logger.debug("Could not query current value for %s", parameter.path, exc_info=True)
            value = (
                None if resolve_missing and vrcfury_parameter_suffix(parameter.path)
                else self.parameter_manager.values.get(parameter.path)
            )
        if value is None:
            continue
        values[parameter.path] = coerce_control_value(value, parameter.type)
    if resolve_missing and any(
        parameter.path not in values and vrcfury_parameter_suffix(parameter.path)
        for parameter in parameters
    ):
        try:
            request = urllib.request.Request(
                self.oscquery_url, headers={"Accept": "application/json"}
            )
            with urllib.request.urlopen(request, timeout=3) as response:
                state = json.loads(response.read().decode("utf-8"))
            discovered_values = extract_oscquery_values(state)
            current_avatar = discovered_values.get("/avatar/change")
            if avatar_id and current_avatar and avatar_id != current_avatar:
                logger.warning("Cannot match parameters: OSCQuery avatar changed")
            else:
                self._remap_vrcfury_parameters(
                    parameters, values, flatten_oscquery_parameters(state),
                    avatar_id, discovered_values,
                )
        except (OSError, ValueError, TypeError):
            logger.warning("Could not discover VRCFury parameter replacements", exc_info=True)
    return values


