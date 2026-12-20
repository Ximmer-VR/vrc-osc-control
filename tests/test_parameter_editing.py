import asyncio
import json
import queue
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from osc_control_app import OscControlApp
from osc_core import Parameter
from parameter_management import ParameterManager


class Variable:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class ParameterEditingTests(unittest.TestCase):
    def make_app(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.editing_parameter_path = None
        app.parameter_manager.replace_parameters([])

        app.parameter_categories = ["Outfits"]
        app.control_session.updates = queue.Queue()
        app.parameter_manager._active_avatar = "avatar"
        app.control_session.thread = None
        app.control_session.ready = threading.Event()
        app.registered_list = Mock()
        app.available_list = Mock()
        app.available_list.selection.return_value = ()
        app.add_parameter_button = Mock()
        app.cancel_edit_button = Mock()
        app.category_combo = Mock()
        app._update_parameter_move_buttons = Mock()
        app._update_oscquery_endpoints = Mock()
        app._persist_current_shared_parameters = Mock()
        for name in (
            "path_var", "custom_name_var", "type_var", "category_var",
            "minimum_var", "maximum_var", "slider_var", "button_var", "avatar_name_var",
        ):
            setattr(app, name, Variable())
        return app

    def select(self, app, parameter):
        app.registered_list.selection.return_value = (parameter.path,)
        app._select_shared_parameter()

    def test_select_populates_all_fields_and_cancel_restores_add(self):
        app = self.make_app()
        parameter = Parameter(
            "/avatar/parameters/A", "A", "int",
            min=0, max=10, slider=True, category="Outfits",
        )
        app.parameter_manager.replace_parameters([parameter])
        self.select(app, parameter)
        self.assertEqual(
            [app.path_var.get(), app.custom_name_var.get(), app.type_var.get(),
             app.category_var.get(), app.minimum_var.get(), app.maximum_var.get(),
             app.slider_var.get()],
            [parameter.path, "A", "int", "Outfits", "0", "10", True],
        )
        app.add_parameter_button.configure.assert_called_with(text="Update")
        app._cancel_parameter_edit()
        self.assertIsNone(app.editing_parameter_path)
        self.assertEqual(app.path_var.get(), "")
        self.assertEqual(app.category_var.get(), "")
        app.add_parameter_button.configure.assert_called_with(text="Add")

    def test_update_changes_path_and_metadata_preserving_order_and_syncs(self):
        app = self.make_app()
        first = Parameter("/avatar/parameters/A", "A", "float")
        second = Parameter("/avatar/parameters/B", "B", "bool")
        app.parameter_manager.replace_parameters([first, second])
        self.select(app, first)
        app.control_session.thread = Mock()
        app.control_session.thread.is_alive.return_value = True
        app.avatar_name_var.set("Avatar")
        app.registered_list.index.return_value = 0
        app.path_var.set("/avatar/parameters/C")
        app.custom_name_var.set("Renamed")
        app.type_var.set("int")
        app.category_var.set("Outfits")
        app.minimum_var.set("0")
        app.maximum_var.set("12")
        app.slider_var.set(True)
        app.add_manual()
        updated = Parameter(
            "/avatar/parameters/C", "Renamed", "int",
            min=0, max=12, slider=True, category="Outfits",
        )
        self.assertEqual(list(app.parameter_manager.parameters.values()), [updated, second])
        app._persist_current_shared_parameters.assert_called_once()
        self.assertEqual(
            app.control_session.updates.get_nowait(),
            ("replace_parameters", "avatar", [updated, second], "Avatar"),
        )
        self.assertIsNone(app.editing_parameter_path)

    def test_conflicts_do_not_modify_the_selected_parameter(self):
        app = self.make_app()
        first = Parameter("/avatar/parameters/A", "A", "bool")
        second = Parameter("/avatar/parameters/B", "B", "bool")
        app.parameter_manager.replace_parameters([first, second])
        self.select(app, first)
        with patch("osc_control_app.messagebox.showerror") as error:
            app._add_parameter(second.path, "A", "bool")
            app._add_parameter(first.path, "b", "bool")
        self.assertEqual(error.call_count, 2)
        self.assertEqual(list(app.parameter_manager.parameters.values()), [first, second])
        self.assertEqual(app.editing_parameter_path, first.path)
        app._persist_current_shared_parameters.assert_not_called()

    def test_changing_to_bool_ignores_old_numeric_options_and_cache(self):
        app = self.make_app()
        parameter = Parameter("/avatar/parameters/A", "A", "int", min=1, max=5, slider=True)
        app.parameter_manager.replace_parameters([parameter])
        app.parameter_manager.set_value(parameter.path, 3)
        self.select(app, parameter)
        app.type_var.set("bool")
        app.add_manual()
        self.assertEqual(app.parameter_manager.parameters[parameter.path], Parameter(parameter.path, "A", "bool"))
        self.assertNotIn(parameter.path, app.parameter_manager.values)

    def test_bool_button_can_be_added_edited_and_cleared_on_type_change(self):
        app = self.make_app()
        app.button_var.set(True)
        app._add_parameter("/avatar/parameters/A", "A", "bool")
        button = Parameter("/avatar/parameters/A", "A", "bool", button=True)
        self.assertEqual(app.parameter_manager.parameters[button.path], button)
        app.button_var.set(False)
        self.select(app, button)
        self.assertTrue(app.button_var.get())

        app.type_var.set("string")
        app.add_manual()
        self.assertEqual(
            app.parameter_manager.parameters[button.path],
            Parameter(button.path, "A", "string"),
        )
        self.assertFalse(app.button_var.get())

    def test_button_checkbox_is_visible_only_for_bool(self):
        app = self.make_app()
        app.minimum_label = Mock()
        app.minimum_entry = Mock()
        app.maximum_label = Mock()
        app.maximum_entry = Mock()
        app.slider_checkbutton = Mock()
        app.button_checkbutton = Mock()
        app.type_var.set("bool")
        app._update_parameter_options()
        app.button_checkbutton.pack.assert_called_once()
        app.type_var.set("int")
        app._update_parameter_options()
        self.assertEqual(app.button_checkbutton.pack.call_count, 1)
        app.slider_checkbutton.pack.assert_called_once()

    def test_selecting_available_parameter_exits_edit_mode(self):
        app = self.make_app()
        parameter = Parameter("/avatar/parameters/A", "A", "bool")
        app.parameter_manager.replace_parameters([parameter])
        self.select(app, parameter)
        app.available_list.selection.return_value = ("/avatar/parameters/B",)
        app.available_list.item.return_value = ("/avatar/parameters/B", "float")
        app._select_available()
        self.assertIsNone(app.editing_parameter_path)
        self.assertEqual(app.path_var.get(), "/avatar/parameters/B")
        self.assertEqual(app.custom_name_var.get(), "B")
        app.add_parameter_button.configure.assert_called_with(text="Add")

    def test_selecting_nested_available_parameter_includes_parent_folder(self):
        app = self.make_app()
        path = "/avatar/parameters/Drone/Boots"
        app.available_list.selection.return_value = (path,)
        app.available_list.item.return_value = (path, "bool")

        app._select_available()

        self.assertEqual(app.custom_name_var.get(), "Drone Boots")

    def test_selecting_vrcfury_parameter_ignores_vf_folder_in_custom_name(self):
        app = self.make_app()
        path = "/avatar/parameters/VF_92quKEFw_FaceTrackingEmulation/Latched"
        app.available_list.selection.return_value = (path,)
        app.available_list.item.return_value = (path, "bool")

        app._select_available()

        self.assertEqual(app.custom_name_var.get(), "Latched")

    def test_removing_selected_parameter_cancels_edit(self):
        app = self.make_app()
        parameter = Parameter("/avatar/parameters/A", "A", "bool")
        app.parameter_manager.replace_parameters([parameter])
        self.select(app, parameter)
        app.remove_selected()
        self.assertEqual(app.parameter_manager.parameters, {})
        self.assertIsNone(app.editing_parameter_path)
        app.add_parameter_button.configure.assert_called_with(text="Add")

    def test_replacing_shared_list_cancels_edit(self):
        app = self.make_app()
        parameter = Parameter("/avatar/parameters/A", "A", "bool")
        app.parameter_manager.replace_parameters([parameter])
        self.select(app, parameter)
        app.registered_list.get_children.return_value = (parameter.path,)
        app._replace_shared_parameters([])
        self.assertEqual(app.parameter_manager.parameters, {})
        self.assertIsNone(app.editing_parameter_path)
        app.add_parameter_button.configure.assert_called_with(text="Add")


class EditSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_edit_replacement_sends_updated_definitions(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.control_session.updates = queue.Queue()

        app.control_session.ready = threading.Event()
        app.control_session.stop_event = threading.Event()
        app.root = Mock()
        app._report_ignored_parameters = Mock()
        old = Parameter("/avatar/parameters/A", "Old", "bool")
        updated = Parameter(old.path, "New", "bool", category="Outfits", button=True)
        app._read_parameter_values = Mock(return_value={updated.path: True})
        app.control_session.updates.put(("replace_parameters", "avatar", [updated], "Avatar"))
        websocket = AsyncMock()
        websocket.__aenter__.return_value = websocket
        acknowledgement = json.dumps({
            "type": "registered", "token": "token", "resume_token": "resume",
        })

        async def receive():
            if websocket.recv.await_count == 1:
                return acknowledgement
            app.control_session.stop_event.set()
            raise asyncio.TimeoutError

        websocket.recv.side_effect = receive
        active = {old.path: old}
        values = {old.path: False}
        with (
            patch("control_session._connect_control_websocket", new=AsyncMock(return_value=websocket)),
            patch("osc_control_app.settings.get", side_effect=lambda key, default=None: default),
        ):
            await asyncio.wait_for(
                app.control_session._run_websocket_connection(
                    active, values, dict(values), ["Avatar"], [],
                    {"token": None, "resume_token": None},
                ),
                timeout=3,
            )
        messages = [json.loads(call.args[0]) for call in websocket.send.await_args_list]
        self.assertEqual([message["type"] for message in messages],
                         ["register", "clear_parameters", "set_avatar_name", "add_parameters"])
        self.assertEqual(messages[-1]["parameters"][0]["name"], "New")
        self.assertEqual(messages[-1]["parameters"][0]["category"], "Outfits")
        self.assertIs(messages[-1]["parameters"][0]["button"], True)
        self.assertEqual(active, {updated.path: updated})


if __name__ == "__main__":
    unittest.main()
