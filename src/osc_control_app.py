# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

from __future__ import annotations

import json
import logging
import math
import threading
import webbrowser
from tkinter import END, LEFT, BooleanVar, StringVar, messagebox
from tkinter import BOTH, RIGHT, VERTICAL, X, Y
import urllib.request

import ttkbootstrap as ttk

from app_config import DEFAULT_AVATAR_CHANGE_REFRESH_DELAY_MS, SHARED_PARAMETERS_FILE
from control_session import ControlSession
from osc_core import (
    SUPPORTED_TYPES, Parameter, UnsupportedProtocolVersion, filter_oscquery_parameters, load_avatar_name,
    load_shared_parameters, save_shared_parameters,
)
from osc_services import OscListener, OscQueryAdvertisement, OscSender, OSCQUERY_SERVICE_TYPE, OSC_SERVICE_NAME, build_oscquery_connection, flatten_oscquery_parameters, extract_oscquery_values, query_oscquery_value
from parameter_management import ParameterManager
from settings import settings

APP_VERSION = "development"

DEFAULT_EXCLUDED_PATHS = [
    "/avatar/parameters/AFK",
    "/avatar/parameters/AngularY",
    "/avatar/parameters/Earmuffs",
    "/avatar/parameters/EyeHeightAsMeters",
    "/avatar/parameters/EyeHeightAsPercent",
    "/avatar/parameters/GestureLeft",
    "/avatar/parameters/GestureLeftWeight",
    "/avatar/parameters/GestureRight",
    "/avatar/parameters/GestureRightWeight",
    "/avatar/parameters/Grounded",
    "/avatar/parameters/InStation",
    "/avatar/parameters/IsAnimatorEnabled",
    "/avatar/parameters/IsOnFriendsList",
    "/avatar/parameters/MuteSelf",
    "/avatar/parameters/PreviewMode",
    "/avatar/parameters/ScaleFactor",
    "/avatar/parameters/ScaleFactorInverse",
    "/avatar/parameters/ScaleModified",
    "/avatar/parameters/Seated",
    "/avatar/parameters/TrackingType",
    "/avatar/parameters/Upright",
    "/avatar/parameters/VRMode",
    "/avatar/parameters/VelocityMagnitude",
    "/avatar/parameters/VelocityX",
    "/avatar/parameters/VelocityY",
    "/avatar/parameters/VelocityZ",
    "/avatar/parameters/Viseme",
    "/avatar/parameters/VisemesEnable",
    "/avatar/parameters/Voice",
    "/avatar/parameters/FT/*",
]

logger = logging.getLogger("osccontrol")


class OscControlApp:
    from parameter_management import (
        _read_registration_state,
        _remap_vrcfury_parameters,
        _read_parameter_values,
    )

    available_list: ttk.Treeview
    registered_list: ttk.Treeview
    category_combo: ttk.Combobox
    add_parameter_button: ttk.Button
    minimum_label: ttk.Label
    minimum_entry: ttk.Entry
    maximum_label: ttk.Label
    maximum_entry: ttk.Entry
    slider_checkbutton: ttk.Checkbutton
    move_up_button: ttk.Button
    move_down_button: ttk.Button
    register_button: ttk.Button
    copy_button: ttk.Button
    open_button: ttk.Button

    def _apply_discovered_connection(self, connection):
        logger.debug("Applying discovered OSCQuery connection: %s", connection.url)
        if not settings.get("oscquery_url"):
            self.oscquery_url = connection.url
        if not settings.get("osc_send_host"):
            self.osc_send_host = connection.osc_host
        if not settings.get("osc_send_port"):
            self.osc_send_port = connection.osc_port
        logger.info("Using OSCQuery URL %s and OSC destination %s:%s", self.oscquery_url, self.osc_send_host, self.osc_send_port)
        self.status_var.set(f"VRChat OSCQuery discovered at {self.oscquery_url}")
        self.refresh_parameters()

    def _on_avatar_change(self, _address, avatar_id, *args):
        if not isinstance(avatar_id, str):
            logger.warning("Ignored /avatar/change message without a string avatar ID")
            return
        logger.debug("VRChat avatar changed")
        self.root.after(0, lambda: self._set_active_avatar(avatar_id))

    def refresh_parameters(self):
        logger.info("Refreshing avatar parameters from %s", self.oscquery_url)
        self.status_var.set("Reading avatar parameters from VRChat OSCQuery...")
        threading.Thread(target=self._load_parameters, daemon=True).start()

    def _start_osc_listener(self):
        try:
            self.osc_listener.start()
        except OSError as error:
            logger.exception("Could not start VRChat OSC listener")
            self.status_var.set(f"Could not listen for VRChat avatar changes: {error}")
            return

    def _on_osc_parameter(self, address, *args):
        value = self.parameter_manager.update_from_osc(self.parameters, address, *args)
        if value is None:
            return
        if self.control_session.ready.is_set():
            self.control_session.updates.put(("update_parameter", address, value))

    def _apply_remote_parameter(self, parameter, value):
        self.osc_sender.send(self.osc_send_host, self.osc_send_port, parameter.path, value)
        self.parameter_manager.values[parameter.path] = value

    def _update_oscquery_endpoints(self):
        self.osc_advertisement.update_endpoints(self.parameters.values())

    def _start_service_discovery(self):
        threading.Thread(target=self._discover_oscquery_service, daemon=True).start()

    def _discover_oscquery_service(self):
        zeroconf_instance = None
        browser = None
        try:
            from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

            app = self

            class OscQueryListener(ServiceListener):
                def add_service(self, zeroconf, service_type, name):
                    self.update_service(zeroconf, service_type, name)

                def update_service(self, zeroconf, service_type, name):
                    if app.discovery_stop.is_set():
                        return
                    if name.startswith(f"{OSC_SERVICE_NAME}."):
                        return
                    service_info = zeroconf.get_service_info(service_type, name, timeout=3000)
                    if service_info is None:
                        logger.warning("Could not resolve OSCQuery service %s", name)
                        return
                    try:
                        connection = build_oscquery_connection(
                            service_info.server,
                            service_info.port,
                            service_info.properties,
                            service_info.parsed_addresses(),
                        )
                    except (TypeError, ValueError) as error:
                        logger.exception("Invalid OSCQuery service advertisement for %s", name)
                        app.root.after(
                            0,
                            lambda error=error: app.status_var.set(
                                f"Invalid VRChat OSCQuery advertisement: {error}"
                            ),
                        )
                        return
                    logger.info("Discovered OSCQuery service %s at %s", name, connection.url)
                    if name.lower().startswith("vrchat-client"):       #TODO: regex fit vrchat service name 'VRChat-Client-000000._oscjson._tcp.local.'
                        app.root.after(0, lambda: app._apply_discovered_connection(connection))

                def remove_service(self, _zeroconf, _service_type, name):
                    logger.info("OSCQuery service removed: %s", name)

            zeroconf_instance = Zeroconf()
            if self.discovery_stop.is_set():
                return
            self.osc_advertisement.register(zeroconf_instance)
            if self.discovery_stop.is_set():
                return
            browser = ServiceBrowser(zeroconf_instance, OSCQUERY_SERVICE_TYPE, OscQueryListener())
            with self.discovery_lock:
                if self.discovery_stop.is_set():
                    return
                self.zeroconf = zeroconf_instance
                self.service_browser = browser
                zeroconf_instance = None
                browser = None
            logger.info("Searching for VRChat OSCQuery services (%s)", OSCQUERY_SERVICE_TYPE)
        except Exception:
            logger.exception("Could not start OSCQuery service discovery")
            if not self.discovery_stop.is_set():
                self.root.after(
                    0,
                    lambda: self.status_var.set(
                        "OSCQuery discovery unavailable; using configured connection defaults."
                    ),
                )
        finally:
            if browser is not None:
                browser.cancel()
            if zeroconf_instance is not None:
                self.osc_advertisement.close()
                zeroconf_instance.close()

    def _load_parameters(self: "OscControlApp"):
        try:
            logger.debug("Loading OSCQuery parameters from %s", self.oscquery_url)
            request = urllib.request.Request(self.oscquery_url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=3) as response:
                document = json.loads(response.read().decode("utf-8"))
            parameters = flatten_oscquery_parameters(document)
            values = extract_oscquery_values(document)
            avatar_id = values.get("/avatar/change")
            if not isinstance(avatar_id, str) or not avatar_id:
                try:
                    avatar_id = query_oscquery_value(self.oscquery_url, "/avatar/change")
                except Exception:
                    logger.debug("OSCQuery did not return the current avatar ID", exc_info=True)
        except Exception as error:
            logger.exception("OSCQuery parameter discovery failed")
            self.root.after(
                0,
                lambda error=error: self.status_var.set(
                    f"OSCQuery unavailable; add a parameter manually. ({error})"
                ),
            )
            return
        self.root.after(0, lambda: self._show_available(parameters, values, avatar_id))

    def _set_active_avatar(self: "OscControlApp", avatar_id):
        if not isinstance(avatar_id, str) or not avatar_id or avatar_id == self.active_avatar:
            return
        previous_avatar = self.active_avatar
        self.active_avatar = avatar_id
        self.avatar_var.set(avatar_id)
        self.parameter_manager.values.clear()
        logger.info("Active avatar changed from %s to %s", previous_avatar, avatar_id)
        try:
            parameters = load_shared_parameters(SHARED_PARAMETERS_FILE, avatar_id)
            avatar_name = load_avatar_name(SHARED_PARAMETERS_FILE, avatar_id)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            logger.exception("Could not load shared parameters for avatar %s", avatar_id)
            self.status_var.set(f"Could not load saved parameters: {error}")
            parameters = []
            avatar_name = ""
        self.avatar_name_var.set(avatar_name)
        self._replace_shared_parameters(parameters)
        if self.control_session.thread and self.control_session.thread.is_alive():
            if self.control_session.ready.is_set():
                logger.info("Replacing active API parameters for avatar %s", avatar_id)
                self.control_session.updates.put(
                    ("replace_parameters", avatar_id, list(parameters), avatar_name or avatar_id)
                )
                self.status_var.set("Synchronizing saved parameters with the active session...")
            else:
                logger.info("Stopping session setup because the avatar changed")
                self.control_session.stop()
        if parameters:
            self.status_var.set(f"Loaded {len(parameters)} saved parameters for this avatar.")
        else:
            self.status_var.set("No saved shared parameters for this avatar.")
        self.root.after(settings.get("avatar_change_refresh_delay", DEFAULT_AVATAR_CHANGE_REFRESH_DELAY_MS), self.refresh_parameters)

    def _replace_shared_parameters(self: "OscControlApp", parameters):
        if self.editing_parameter_path is not None:
            self._cancel_parameter_edit()
        self.parameters = {parameter.path: parameter for parameter in parameters}
        self._update_oscquery_endpoints()
        self.registered_list.delete(*self.registered_list.get_children())
        for parameter in parameters:
            self.registered_list.insert(
                "",
                END,
                iid=parameter.path,
                values=(parameter.name, parameter.path, parameter.type, parameter.category or ""),
            )
        self._update_parameter_move_buttons()

    def _update_parameter_move_buttons(self: "OscControlApp", _event=None):
        selected = self.registered_list.selection()
        paths = self.registered_list.get_children()
        if len(selected) != 1:
            self.move_up_button.configure(state="disabled")
            self.move_down_button.configure(state="disabled")
            return
        index = paths.index(selected[0])
        self.move_up_button.configure(
            state="normal" if index > 0 else "disabled"
        )
        self.move_down_button.configure(
            state="normal" if index < len(paths) - 1 else "disabled"
        )

    def move_selected(self: "OscControlApp", direction):
        selected = self.registered_list.selection()
        if len(selected) != 1 or direction not in (-1, 1):
            return
        paths = list(self.registered_list.get_children())
        index = paths.index(selected[0])
        new_index = index + direction
        if not 0 <= new_index < len(paths):
            return

        paths[index], paths[new_index] = paths[new_index], paths[index]
        self.registered_list.move(selected[0], "", new_index)
        self.registered_list.selection_set(selected[0])
        self.registered_list.focus(selected[0])
        self.parameters = {path: self.parameters[path] for path in paths}
        self._persist_current_shared_parameters()
        if self.control_session.thread and self.control_session.thread.is_alive():
            self.control_session.updates.put(
                (
                    "replace_parameters",
                    self.active_avatar,
                    list(self.parameters.values()),
                    self.avatar_name_var.get().strip() or self.active_avatar,
                )
            )
        logger.info(
            "Moved shared parameter %r from position %s to %s",
            selected[0],
            index + 1,
            new_index + 1,
        )
        self._update_parameter_move_buttons()

    def _show_available(self: "OscControlApp", parameters, values=None, avatar_id=None):
        self.available_parameters = list(parameters)
        if isinstance(avatar_id, str) and avatar_id:
            self._set_active_avatar(avatar_id)
        self.parameter_manager.update_from_oscquery(parameters, values)
        self._filter_available()
        if parameters:
            logger.info("Discovered %s supported avatar parameters", len(parameters))
            self.status_var.set(f"Found {len(parameters)} avatar parameters.")
        else:
            logger.warning("OSCQuery returned no supported avatar parameters")
            self.status_var.set("No supported avatar parameters found in OSCQuery.")
        if (
            self.auto_connect
            and self.active_avatar
            and self.active_avatar != "Waiting for VRChat"
            and self.parameters
            and not (self.control_session.thread and self.control_session.thread.is_alive())
        ):
            self.auto_connect = False
            logger.info("Automatically starting a control session for avatar %s", self.active_avatar)
            self.register_session()

    def _filter_available(self: "OscControlApp", *_args):
        selected = self.available_list.selection()
        selected_path = selected[0] if selected else None
        filtered = filter_oscquery_parameters(
            self.available_parameters,
            self.parameter_filter_var.get(),
            self.excluded_parameter_paths,
        )
        self.available_list.delete(*self.available_list.get_children())
        for path, parameter_type in filtered:
            self.available_list.insert("", END, iid=path, values=(path, parameter_type))
        if selected_path in {path for path, _ in filtered}:
            self.available_list.selection_set(selected_path)
            self.available_list.focus(selected_path)
        visible_parameters = filter_oscquery_parameters(
            self.available_parameters, "", self.excluded_parameter_paths
        )
        self.parameter_count_var.set(f"{len(filtered)} of {len(visible_parameters)}")

    def _select_available(self: "OscControlApp", _event=None):
        selection = self.available_list.selection()
        if not selection:
            return
        if self.editing_parameter_path is not None:
            self._cancel_parameter_edit()
        path = selection[0]
        _, parameter_type = self.available_list.item(path, "values")
        self.path_var.set(path)
        self.type_var.set(parameter_type)
        name_parts = (
            part
            for part in path.removeprefix("/avatar/parameters/").split("/")
            if part and not part.startswith("VF_")
        )
        self.custom_name_var.set(
            " ".join(
                part.replace("_", " ").strip().title()
                for part in name_parts
            )
        )

    def _select_shared_parameter(self: "OscControlApp", _event=None):
        self._update_parameter_move_buttons()
        selection = self.registered_list.selection()
        if not selection:
            if self.editing_parameter_path is not None:
                self._cancel_parameter_edit()
            return
        path = selection[0]
        if path == self.editing_parameter_path:
            return
        parameter = self.parameters.get(path)
        if parameter is None:
            return
        self.available_list.selection_remove(*self.available_list.selection())
        self.editing_parameter_path = path
        self.path_var.set(parameter.path)
        self.custom_name_var.set(parameter.name)
        self.type_var.set(parameter.type)
        self.category_var.set(parameter.category or "")
        self.minimum_var.set("" if parameter.min is None else str(parameter.min))
        self.maximum_var.set("" if parameter.max is None else str(parameter.max))
        self.slider_var.set(parameter.slider)
        self.add_parameter_button.configure(text="Update")

    def _cancel_parameter_edit(self: "OscControlApp"):
        self.editing_parameter_path = None
        self.registered_list.selection_remove(*self.registered_list.selection())
        self.add_parameter_button.configure(text="Add")
        self.path_var.set("")
        self.custom_name_var.set("")
        self.category_var.set("")
        self.type_var.set("float")
        self.minimum_var.set("")
        self.maximum_var.set("")
        self.slider_var.set(False)
        self._update_parameter_move_buttons()

    def add_manual(self: "OscControlApp"):
        self._add_parameter(self.path_var.get(), self.custom_name_var.get(), self.type_var.get())

    def _update_parameter_options(self: "OscControlApp", *_args):
        parameter_type = self.type_var.get()
        self.minimum_label.pack_forget()
        self.minimum_entry.pack_forget()
        self.maximum_label.pack_forget()
        self.maximum_entry.pack_forget()
        self.slider_checkbutton.pack_forget()
        if parameter_type in ("int", "float"):
            self.minimum_label.configure(text="Min (0)")
            self.maximum_label.configure(text="Max (255)" if parameter_type == "int" else "Max (1)")
            self.minimum_label.pack(side=LEFT)
            self.minimum_entry.pack(side=LEFT, padx=(4, 12))
            self.maximum_label.pack(side=LEFT)
            self.maximum_entry.pack(side=LEFT, padx=(4, 12))
        if parameter_type == "int":
            self.slider_checkbutton.pack(side=LEFT)

    def _read_parameter_options(self: "OscControlApp", parameter_type):
        if parameter_type not in ("int", "float"):
            return {"min": None, "max": None, "slider": False}
        minimum_text = self.minimum_var.get().strip()
        maximum_text = self.maximum_var.get().strip()
        if parameter_type == "int":
            parse_bound = int
        else:
            parse_bound = float

        try:
            minimum = parse_bound(minimum_text) if minimum_text else None
            maximum = parse_bound(maximum_text) if maximum_text else None
        except ValueError as error:
            raise ValueError("Min and max must be valid numbers for the selected type.") from error
        if parameter_type == "float":
            if any(
                bound is not None and not math.isfinite(bound)
                for bound in (minimum, maximum)
            ):
                raise ValueError("Min and max must be finite numbers.")
        if minimum is not None and maximum is not None and minimum >= maximum:
            raise ValueError("Min must be less than max.")
        return {
            "min": minimum,
            "max": maximum,
            "slider": parameter_type == "int" and self.slider_var.get(),
        }

    def _add_parameter(self: "OscControlApp", path, name, parameter_type):
        path = path.strip()
        name = name.strip()
        if not path.startswith("/avatar/parameters/") or path.endswith("/"):
            messagebox.showerror("Invalid OSC path", "Use /avatar/parameters/ followed by a name.")
            return
        if not name:
            messagebox.showerror("Name required", "Enter a custom name for this parameter.")
            return
        if parameter_type not in SUPPORTED_TYPES:
            messagebox.showerror("Invalid type", "Choose bool, int, float, or string.")
            return
        try:
            options = self._read_parameter_options(parameter_type)
        except ValueError as error:
            messagebox.showerror("Invalid range", str(error))
            return
        editing_path = self.editing_parameter_path
        if editing_path is not None and editing_path not in self.parameters:
            messagebox.showerror("Parameter unavailable", "The selected parameter no longer exists.")
            self._cancel_parameter_edit()
            return
        if path in self.parameters and path != editing_path:
            messagebox.showerror("Already added", "That OSC parameter is already registered.")
            return
        if any(
            item.path != editing_path and item.name.casefold() == name.casefold()
            for item in self.parameters.values()
        ):
            messagebox.showerror("Name already used", "Each shared name must be unique.")
            return
        category = self.category_var.get().strip()
        parameter = Parameter(
            path=path, name=name, type=parameter_type, category=category or None, **options
        )
        if editing_path is None:
            self.parameters[path] = parameter
            self.registered_list.insert(
                "", END, iid=path, values=(name, path, parameter_type, category)
            )
        else:
            original = self.parameters[editing_path]
            self.parameters = {
                parameter.path if key == editing_path else key:
                parameter if key == editing_path else item
                for key, item in self.parameters.items()
            }
            if editing_path == path:
                self.registered_list.item(path, values=(name, path, parameter_type, category))
            else:
                index = self.registered_list.index(editing_path)
                self.registered_list.delete(editing_path)
                self.registered_list.insert(
                    "", index, iid=path, values=(name, path, parameter_type, category)
                )
            if editing_path == path and original.type != parameter_type:
                self.parameter_manager.values.pop(path, None)
        self._update_oscquery_endpoints()
        if category and category not in self.parameter_categories:
            self.parameter_categories.append(category)
            self.category_combo.configure(values=["", *self.parameter_categories])
            settings.set("parameter_categories", self.parameter_categories)
            if not settings.save():
                messagebox.showwarning(
                    "Could not save categories",
                    "The category is available for this session, but could not be saved to settings.",
                )
        logger.info(
            "%s shared parameter name=%r path=%r type=%s",
            "Added" if editing_path is None else "Updated", name, path, parameter_type,
        )
        self._persist_current_shared_parameters()
        if editing_path is not None:
            if self.control_session.thread and self.control_session.thread.is_alive():
                self.control_session.updates.put(
                    (
                        "replace_parameters",
                        self.active_avatar,
                        list(self.parameters.values()),
                        self.avatar_name_var.get().strip() or self.active_avatar,
                    )
                )
            self._cancel_parameter_edit()
        elif self.control_session.ready.is_set():
            self.control_session.updates.put(("add_parameters", [parameter], self.active_avatar))
        if editing_path is None:
            self.path_var.set("")
            self.custom_name_var.set("")

    def _persist_current_shared_parameters(self: "OscControlApp"):
        if not self.active_avatar or self.active_avatar == "Waiting for VRChat":
            return
        try:
            save_shared_parameters(
                SHARED_PARAMETERS_FILE,
                self.active_avatar,
                list(self.parameters.values()),
                self.avatar_name_var.get(),
            )
        except (OSError, ValueError, json.JSONDecodeError) as error:
            logger.exception("Could not save shared parameters for avatar %s", self.active_avatar)
            self.status_var.set(f"Could not save shared parameters: {error}")

    def save_avatar_name(self: "OscControlApp"):
        if not self.active_avatar or self.active_avatar == "Waiting for VRChat":
            self.status_var.set("Wait for VRChat to detect an avatar before saving its name.")
            return
        avatar_name = self.avatar_name_var.get().strip()
        self.avatar_name_var.set(avatar_name)
        try:
            save_shared_parameters(
                SHARED_PARAMETERS_FILE,
                self.active_avatar,
                list(self.parameters.values()),
                avatar_name,
            )
        except (OSError, ValueError, json.JSONDecodeError) as error:
            logger.exception("Could not save avatar name for %s", self.active_avatar)
            self.status_var.set(f"Could not save avatar name: {error}")
            return
        logger.info("Saved avatar name %r for %s", avatar_name, self.active_avatar)
        if self.control_session.ready.is_set():
            self.control_session.updates.put(
                ("set_avatar_name", avatar_name or self.active_avatar)
            )
        self.status_var.set("Avatar name saved.")

    def remove_selected(self: "OscControlApp"):
        paths = list(self.registered_list.selection())
        if self.editing_parameter_path in paths:
            self._cancel_parameter_edit()
        for path in paths:
            self.parameters.pop(path, None)
            self.registered_list.delete(path)
            logger.info("Removed shared parameter path=%r", path)
        if paths:
            self._update_oscquery_endpoints()
            self._persist_current_shared_parameters()
            if self.control_session.ready.is_set():
                self.control_session.updates.put(("remove_parameters", paths))
        self._update_parameter_move_buttons()

    def _apply_vrcfury_parameter_remap(self, avatar_id, replacements, originals):
        if avatar_id and self.active_avatar != avatar_id:
            return
        updated = []
        changed = False
        for parameter in self.parameters.values():
            replacement = replacements.get(parameter.path)
            if (
                replacement is not None
                and parameter == originals[parameter.path]
                and replacement.path not in self.parameters
            ):
                updated.append(replacement)
                changed = True
            else:
                updated.append(parameter)
        if changed:
            self._replace_shared_parameters(updated)
            self._persist_current_shared_parameters()
            self.status_var.set("Updated saved VRCFury parameter paths.")

    def _report_ignored_parameters(self: "OscControlApp", parameters, avatar_id=None):
        if not parameters:
            return
        parameter_details = ", ".join(
            f"{parameter.name} ({parameter.path})" for parameter in parameters
        )
        logger.warning(
            "Ignoring %s unavailable avatar parameter(s)%s: %s",
            len(parameters),
            f" for avatar {avatar_id}" if avatar_id else "",
            parameter_details,
        )

        def update_ui():
            if avatar_id and self.active_avatar != avatar_id:
                return
            self.status_var.set(
                f"Ignored unavailable avatar parameters (kept in saved list): {parameter_details}"
            )

        self.root.after(0, update_ui)

    def register_session(self: "OscControlApp"):
        settings.set("supporter_key", self.supporter_key_var.get().strip())
        try:
            if not settings.save():
                messagebox.showerror("Could not save settings", "See the log for details.")
                return
        except OSError as error:
            logger.exception("Could not save settings")
            messagebox.showerror("Could not save settings", str(error))
            return

        if not self.parameters:
            logger.warning("Session registration requested with no configured parameters")
            messagebox.showinfo("No parameters", "Add at least one parameter before creating a session.")
            return
        try:
            save_shared_parameters(
                SHARED_PARAMETERS_FILE,
                self.active_avatar,
                list(self.parameters.values()),
                self.avatar_name_var.get(),
            )
            logger.info("Saved %s shared parameters for avatar %s", len(self.parameters), self.active_avatar)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            logger.exception("Could not save shared parameters")
            messagebox.showerror("Could not save parameters", str(error))
            return
        if self.control_session.thread and self.control_session.thread.is_alive():
            messagebox.showinfo("Session active", "A websocket session is already running.")
            return
        self.auto_connect = False
        logger.info("Starting session registration for %s parameters", len(self.parameters))
        parameters = list(self.parameters.values())
        avatar_id = self.active_avatar
        self.register_button.configure(state="disabled")
        self.share_link_var.set("")
        self.copy_button.configure(state="disabled")
        self.open_button.configure(state="disabled")
        self.status_var.set("Connecting to osccontrol.app and registering parameters...")
        self.control_session.start(parameters, avatar_id, self.supporter_password_var.get())

    def _session_ready(self: "OscControlApp", link, ignored_parameters=()):
        self.share_link_var.set(link)
        self.copy_button.configure(state="normal")
        self.open_button.configure(state="normal")
        self.register_button.configure(state="normal", text="End Session", command=self.end_session)
        if ignored_parameters:
            paths = ", ".join(parameter.path for parameter in ignored_parameters)
            self.status_var.set("Session registered; ignored unavailable avatar parameter paths: " f"{paths}")
        else:
            self.status_var.set("Session registered. Incoming websocket controls will be sent to VRChat.")

    def _session_failed(self: "OscControlApp", error):
        if isinstance(error, UnsupportedProtocolVersion):
            message = str(error)
            self.status_var.set(message)
            messagebox.showerror("Client update required", message)
            return
        self.status_var.set(f"Websocket session ended: {error}")

    def end_session(self: "OscControlApp"):
        if self.control_session.stop_event.is_set():
            return
        logger.info("Ending active websocket session")
        self.control_session.stop()
        self.register_button.configure(state="disabled", text="Ending session...")
        self.copy_button.configure(state="disabled")
        self.open_button.configure(state="disabled")
        self.status_var.set("Ending control session...")

    def _session_closed(self: "OscControlApp"):
        ended_by_user = self.control_session.stop_event.is_set()
        self.control_session.stop_event.clear()
        self.register_button.configure(
            state="normal",
            text="Connect and create share link",
            command=self.register_session,
        )
        if ended_by_user:
            self.share_link_var.set("")
            self.copy_button.configure(state="disabled")
            self.open_button.configure(state="disabled")
            self.status_var.set("Control session ended.")

    def _create_control_session(self):
        return ControlSession(
            read_registration_state=lambda *args: self._read_registration_state(*args),
            read_parameter_values=lambda *args: self._read_parameter_values(*args),
            report_ignored_parameters=lambda *args: self._report_ignored_parameters(*args),
            get_parameter_values=lambda: self.parameter_manager.values,
            apply_remote_parameter=lambda parameter, value: self._apply_remote_parameter(parameter, value),
            dispatch=lambda callback: self.root.after(0, callback),
            set_status=lambda message: self.status_var.set(message),
            session_ready=lambda link, ignored: self._session_ready(link, ignored),
            session_failed=lambda error: self._session_failed(error),
            session_closed=lambda: self._session_closed(),
        )

    def __init__(self, root, auto_connect=False):
        self.root = root
        self.auto_connect = auto_connect
        self.root.title(f"VRChat OSC Control {APP_VERSION}")
        self.root.geometry("960x950")
        self.root.minsize(960, 950)

        self.parameters = {}
        self.parameter_manager = ParameterManager()
        self.control_session = self._create_control_session()
        self.available_parameters = []
        self.editing_parameter_path: str | None = None
        categories = settings.get("parameter_categories", [])
        if not isinstance(categories, list):
            logger.warning("Ignoring invalid 'parameter_categories' setting; expected a list")
            categories = []
        self.parameter_categories = []
        for category in categories:
            if not isinstance(category, str):
                logger.warning("Ignoring non-string entry in 'parameter_categories' setting")
                continue
            category = category.strip()
            if category and category not in self.parameter_categories:
                self.parameter_categories.append(category)
        excluded_paths = settings.get("exclude", DEFAULT_EXCLUDED_PATHS)
        if not isinstance(excluded_paths, list):
            logger.warning("Ignoring invalid 'exclude' setting; expected a list of OSC paths")
            excluded_paths = []
        invalid_excluded_paths = [path for path in excluded_paths if not isinstance(path, str)]
        if invalid_excluded_paths:
            logger.warning("Ignoring non-string entries in the 'exclude' setting")
        self.excluded_parameter_paths = {
            path for path in excluded_paths if isinstance(path, str)
        }
        self.active_avatar = "Waiting for VRChat"
        self.oscquery_url = settings.get("oscquery_url")
        self.osc_send_host = settings.get("osc_send_host")
        self.osc_send_port = settings.get("osc_send_port")
        self.osc_sender = OscSender()
        self.discovery_stop = threading.Event()
        self.discovery_lock = threading.Lock()
        self.osc_listener = OscListener(
            settings.get("osc_receive_host", "127.0.0.1"),
            settings.get("osc_receive_port", 0),
            self._on_avatar_change, self._on_osc_parameter,
        )
        self.osc_advertisement = OscQueryAdvertisement(
            self.osc_listener, lambda message: self.root.after(0, lambda: self.status_var.set(message))
        )
        self.zeroconf = None
        self.service_browser = None

        self.avatar_var = StringVar(value=self.active_avatar)
        self.avatar_name_var = StringVar()
        self.status_var = StringVar(value="Starting VRChat OSC listener...")
        self.path_var = StringVar()
        self.custom_name_var = StringVar()
        self.category_var = StringVar()
        self.type_var = StringVar(value="float")
        self.minimum_var = StringVar()
        self.maximum_var = StringVar()
        self.slider_var = BooleanVar(value=False)
        self.share_link_var = StringVar()
        self.supporter_key_var = StringVar(value=settings.get("supporter_key"))
        self.supporter_password_var = StringVar()
        self.parameter_filter_var = StringVar()
        self.parameter_count_var = StringVar(value="0 parameters")

        self._build_ui()
        self._start_osc_listener()
        self._start_service_discovery()
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill=BOTH, expand=True)

        heading = ttk.Frame(outer)
        heading.pack(fill=X, pady=(0, 14))
        ttk.Label(heading, text="VRChat OSC Control", font=("Segoe UI", 18, "bold")).pack(anchor="w")
        ttk.Label(heading, text="Choose avatar parameters, name them, and publish a control session.").pack(anchor="w", pady=(3, 0))

        avatar_row = ttk.Frame(outer)
        avatar_row.pack(fill=X, pady=(0, 12))
        ttk.Label(avatar_row, text="Active avatar", width=15).pack(side=LEFT)
        ttk.Label(avatar_row, textvariable=self.avatar_var).pack(side=LEFT, fill=X, expand=True)
        ttk.Button(avatar_row, text="Refresh parameters", command=self.refresh_parameters).pack(side=RIGHT)

        avatar_name_row = ttk.Frame(outer)
        avatar_name_row.pack(fill=X, pady=(0, 12))
        ttk.Label(avatar_name_row, text="Avatar name", width=15).pack(side=LEFT)
        ttk.Entry(avatar_name_row, textvariable=self.avatar_name_var).pack(side=LEFT, fill=X, expand=True)
        ttk.Button(avatar_name_row, text="Save name", command=self.save_avatar_name).pack(side=RIGHT, padx=(8, 0))

        body = ttk.Panedwindow(outer, orient="vertical")
        body.pack(fill=BOTH, expand=True)

        browser = ttk.Labelframe(body, text="Avatar parameters", padding=10)
        body.add(browser, weight=1)
        filter_row = ttk.Frame(browser)
        filter_row.pack(fill=X, pady=(0, 8))
        ttk.Label(filter_row, text="Search").pack(side=LEFT)
        ttk.Entry(filter_row, textvariable=self.parameter_filter_var).pack(side=LEFT, fill=X, expand=True, padx=(8, 8))
        ttk.Button(filter_row, text="Clear", command=lambda: self.parameter_filter_var.set("")).pack(side=LEFT)
        ttk.Label(filter_row, textvariable=self.parameter_count_var, width=18, anchor="e").pack(side=RIGHT, padx=(8, 0))
        self.parameter_filter_var.trace_add("write", self._filter_available)

        list_frame = ttk.Frame(browser)
        list_frame.pack(fill=BOTH, expand=True)
        self.available_list = ttk.Treeview(list_frame, columns=("path", "type"), show="headings", height=7)
        self.available_list.heading("path", text="OSC parameter")
        self.available_list.heading("type", text="Type")
        self.available_list.column("path", width=500, minwidth=260)
        self.available_list.column("type", width=90, anchor="center")
        available_scroll = ttk.Scrollbar(list_frame, orient=VERTICAL, command=self.available_list.yview)
        self.available_list.configure(yscrollcommand=available_scroll.set)
        self.available_list.pack(side=LEFT, fill=BOTH, expand=True)
        available_scroll.pack(side=RIGHT, fill=Y)
        self.available_list.bind("<<TreeviewSelect>>", self._select_available)

        add_row = ttk.Frame(browser)
        add_row.pack(fill=X, pady=(10, 0))
        ttk.Label(add_row, text="Custom name").pack(side=LEFT)
        ttk.Entry(add_row, textvariable=self.custom_name_var, width=22).pack(side=LEFT, padx=(6, 12))
        ttk.Label(add_row, text="Category").pack(side=LEFT)
        self.category_combo = ttk.Combobox(
            add_row, textvariable=self.category_var, values=["", *self.parameter_categories], width=22
        )
        self.category_combo.pack(side=LEFT, fill=X, expand=True, padx=(6, 0))

        manual = ttk.Frame(browser)
        manual.pack(fill=X, pady=(8, 0))
        ttk.Label(manual, text="OSC path").pack(side=LEFT)
        ttk.Entry(manual, textvariable=self.path_var).pack(side=LEFT, fill=X, expand=True, padx=(6, 8))
        ttk.Combobox(manual, textvariable=self.type_var, values=SUPPORTED_TYPES, state="readonly", width=8).pack(side=LEFT, padx=(0, 8))
        self.add_parameter_button = ttk.Button(manual, text="Add", command=self.add_manual)
        self.add_parameter_button.pack(side=LEFT)

        options_row = ttk.Frame(browser)
        options_row.pack(fill=X, pady=(8, 0))
        self.minimum_label = ttk.Label(options_row, text="Min")
        self.minimum_entry = ttk.Entry(options_row, textvariable=self.minimum_var, width=10)
        self.maximum_label = ttk.Label(options_row, text="Max")
        self.maximum_entry = ttk.Entry(options_row, textvariable=self.maximum_var, width=10)
        self.slider_checkbutton = ttk.Checkbutton(options_row, text="Use slider", variable=self.slider_var)
        self.type_var.trace_add("write", self._update_parameter_options)
        self._update_parameter_options()

        registered = ttk.Labelframe(body, text="Shared parameters", padding=10)
        body.add(registered, weight=1)
        registered_content = ttk.Frame(registered)
        registered_content.pack(fill=BOTH, expand=True)
        self.registered_list = ttk.Treeview(
            registered_content,
            columns=("name", "path", "type", "category"),
            show="headings",
            height=6,
            selectmode="browse",
        )
        for column, label in (
            ("name", "Shared name"),
            ("path", "OSC path"),
            ("type", "Type"),
            ("category", "Category"),
        ):
            self.registered_list.heading(column, text=label)
        self.registered_list.column("name", width=150)
        self.registered_list.column("path", width=390, minwidth=200)
        self.registered_list.column("type", width=80, anchor="center")
        self.registered_list.column("category", width=120)
        self.registered_list.pack(side=LEFT, fill=BOTH, expand=True)
        reorder_buttons = ttk.Frame(registered_content)
        reorder_buttons.pack(side=RIGHT, fill=Y, padx=(8, 0))
        self.move_up_button = ttk.Button(reorder_buttons, text="Move up", command=lambda: self.move_selected(-1))
        self.move_up_button.pack(fill=X)
        self.move_down_button = ttk.Button(reorder_buttons, text="Move down", command=lambda: self.move_selected(1))
        self.move_down_button.pack(fill=X, pady=(6, 0))
        self.registered_list.bind("<<TreeviewSelect>>", self._select_shared_parameter)
        ttk.Button(registered, text="Remove selected", command=self.remove_selected).pack(anchor="e", pady=(8, 0))
        self._update_parameter_move_buttons()

        session = ttk.Labelframe(outer, text="Control session", padding=10)
        session.pack(fill=X, pady=(12, 0))
        supporter_key_row = ttk.Frame(session)
        supporter_key_row.pack(fill=X, pady=(0, 8))
        ttk.Label(supporter_key_row, text="Supporter key", width=15).pack(side=LEFT)
        ttk.Entry(supporter_key_row, textvariable=self.supporter_key_var, show="*", width=32).pack(side=LEFT, fill=X, expand=True)
        supporter_password_row = ttk.Frame(session)
        supporter_password_row.pack(fill=X, pady=(0, 8))
        ttk.Label(supporter_password_row, text="Password", width=15).pack(side=LEFT)
        ttk.Entry(supporter_password_row, textvariable=self.supporter_password_var, show="*", width=32).pack(side=LEFT, fill=X, expand=True)
        self.register_button = ttk.Button(session, text="Connect and create share link", command=self.register_session)
        self.register_button.pack(anchor="w")
        link_row = ttk.Frame(session)
        link_row.pack(fill=X, pady=(8, 0))
        ttk.Entry(link_row, textvariable=self.share_link_var, state="readonly").pack(side=LEFT, fill=X, expand=True)
        self.copy_button = ttk.Button(link_row, text="Copy", command=self.copy_link, state="disabled")
        self.copy_button.pack(side=LEFT, padx=(8, 0))
        self.open_button = ttk.Button(link_row, text="Open", command=self.open_link, state="disabled")
        self.open_button.pack(side=LEFT, padx=(6, 0))

        ttk.Label(outer, textvariable=self.status_var, anchor="w").pack(fill=X, pady=(9, 0))

    def copy_link(self):
        link = self.share_link_var.get()
        if link:
            self.root.clipboard_clear()
            self.root.clipboard_append(link)
            self.status_var.set("Share link copied to clipboard.")

    def open_link(self):
        link = self.share_link_var.get()
        if link:
            webbrowser.open(link)

    def close(self):
        logger.info("Shutting down desktop client")
        self.control_session.stop()
        with self.discovery_lock:
            self.discovery_stop.set()
            service_browser = self.service_browser
            zeroconf = self.zeroconf
            self.service_browser = None
            self.zeroconf = None
        if service_browser:
            service_browser.cancel()
        self.osc_advertisement.close()
        if zeroconf:
            zeroconf.close()
        self.osc_listener.close()
        self.osc_sender.close()
        self.root.destroy()
