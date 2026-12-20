import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parent / "src"))

import osc_control_app
import parameter_management
from parameter_management import ParameterManager
from osc_core import Parameter, load_shared_parameters, match_vrcfury_parameters, parse_parameter_changed


OLD = "/avatar/parameters/VF_109/Clothes/Jammies/Bottom"
NUMBERED = "/avatar/parameters/VF_205/Clothes/Jammies/Bottom"
HASHED = "/avatar/parameters/VF_f5vFx9ja_Clothes/Jammies/Bottom"
LEGACY = "/avatar/parameters/VF147_Clothes/Jammies/Bottom_Suited"
CURRENT = "/avatar/parameters/VF_f5vFx9ja_Clothes/Jammies/Bottom_Suited"


def document(path, value=True):
    return {
        "FULL_PATH": "/",
        "CONTENTS": {
            "change": {"FULL_PATH": "/avatar/change", "VALUE": ["avtr_current"]},
            "parameter": {"FULL_PATH": path, "TYPE": "T", "VALUE": [value]},
        },
    }


class VrcfuryMatchingTests(unittest.TestCase):
    def test_numeric_and_hash_paths_match_in_both_directions(self):
        for old, new in (
            (OLD, NUMBERED),
            (OLD, HASHED),
            (HASHED, OLD),
            (HASHED, HASHED.replace("f5vFx9ja", "a7B12cdE")),
            (LEGACY, CURRENT),
            (CURRENT, LEGACY),
            (LEGACY, LEGACY.replace("VF147_", "VF205_")),
        ):
            with self.subTest(old=old, new=new):
                parameter = Parameter(old, "Bottom", "bool")
                self.assertEqual(
                    match_vrcfury_parameters([parameter], [(new, "bool")]),
                    {old: Parameter(new, "Bottom", "bool")},
                )

    def test_ambiguous_mismatched_and_already_selected_paths_are_not_matched(self):
        old = Parameter(OLD, "Bottom", "bool")
        for parameters, available in (
            ([old], [(NUMBERED, "bool"), (HASHED, "bool")]),
            ([old], [(HASHED, "float")]),
            ([old], [(HASHED.replace("Bottom", "Top"), "bool")]),
            ([old, Parameter(HASHED, "Other", "bool")], [(HASHED, "bool")]),
            ([old, Parameter(NUMBERED, "Other", "bool")], [(HASHED, "bool")]),
            ([old], [(OLD, "bool"), (HASHED, "bool")]),
        ):
            with self.subTest(parameters=parameters, available=available):
                self.assertEqual(match_vrcfury_parameters(parameters, available), {})

    def test_numeric_options_are_preserved(self):
        parameter = Parameter(OLD, "Bottom", "int", min=1, max=3, slider=True)
        expected = Parameter(HASHED, "Bottom", "int", min=1, max=3, slider=True)
        self.assertEqual(match_vrcfury_parameters([parameter], [(HASHED, "int")]), {OLD: expected})

    def test_bool_button_option_is_preserved(self):
        parameter = Parameter(OLD, "Bottom", "bool", button=True)
        expected = Parameter(HASHED, "Bottom", "bool", button=True)
        self.assertEqual(match_vrcfury_parameters([parameter], [(HASHED, "bool")]), {OLD: expected})

    def test_registration_remaps_and_persists_actual_path(self):
        parameter = Parameter(LEGACY, "Bottom", "bool")
        app = osc_control_app.OscControlApp.__new__(osc_control_app.OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.editing_parameter_path = None
        app.oscquery_url = "http://localhost:9001/"
        app.osc_query = Mock()
        app.osc_query.read_document.return_value = document(CURRENT)
        app.osc_query.read_value.side_effect = OSError("not found")
        app.parameter_manager._active_avatar = "avtr_current"
        app.parameter_manager.replace_parameters([parameter])

        app.parameter_manager.set_value(LEGACY, False)
        app.root = Mock()
        app.root.after.side_effect = lambda _delay, callback: callback()
        app.status_var = Mock()
        app.registered_list = Mock()
        app.registered_list.get_children.return_value = [LEGACY]
        app._update_oscquery_endpoints = Mock()
        app._update_parameter_move_buttons = Mock()
        app.avatar_name_var = Mock()
        app.avatar_name_var.get.return_value = "Avatar"
        parameters = [parameter]
        with TemporaryDirectory() as temp_dir:
            saved_file = Path(temp_dir) / "shared.json"
            with (
                patch.object(app.parameter_manager, "_shared_parameters_file", saved_file),
            ):
                avatar, values = app._read_registration_state(parameters, "avtr_current")

            updated = Parameter(CURRENT, "Bottom", "bool")
            self.assertEqual(avatar, "avtr_current")
            self.assertEqual(parameters, [updated])
            self.assertTrue(values[CURRENT])
            self.assertNotIn(LEGACY, values)
            self.assertEqual(app.parameter_manager.parameters, {CURRENT: updated})
            self.assertEqual(load_shared_parameters(saved_file, avatar), [updated])
            app.osc_sender = Mock()
            app.osc_send_host = "127.0.0.1"
            app.osc_send_port = 9000
            app.control_session._handle_websocket_command(
                json.dumps({
                    "type": "parameter_changed",
                    "path": CURRENT,
                    "name": "Bottom",
                    "parameter_type": "bool",
                    "value": False,
                }),
                {CURRENT: updated},
            )
            app.osc_sender.send.assert_called_once_with("127.0.0.1", 9000, CURRENT, False)

    def test_active_session_parameter_read_remaps_before_registration(self):
        parameter = Parameter(LEGACY, "Bottom", "bool")
        app = osc_control_app.OscControlApp.__new__(osc_control_app.OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.oscquery_url = "http://localhost:9001/"
        app.osc_query = Mock()
        app.osc_query.read_document.return_value = document(CURRENT)
        app.osc_query.read_value.side_effect = OSError("not found")
        app.parameter_manager._active_avatar = "avtr_current"
        app.parameter_manager.replace_parameters([parameter])

        app.parameter_manager.set_value(LEGACY, False)
        app.root = Mock()
        parameters = [parameter]
        values = app._read_parameter_values(parameters, "avtr_current")
        self.assertEqual(parameters, [Parameter(CURRENT, "Bottom", "bool")])
        self.assertEqual(values, {CURRENT: True})

    def test_ignored_vrcfury_parameter_is_not_deleted(self):
        parameter = Parameter(LEGACY, "Bottom", "bool")
        app = osc_control_app.OscControlApp.__new__(osc_control_app.OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager._active_avatar = "avtr_current"
        app.parameter_manager.replace_parameters([parameter])
        app.root = Mock()
        app.root.after.side_effect = lambda _delay, callback: callback()
        app.registered_list = Mock()
        app.status_var = Mock()
        app._persist_current_shared_parameters = Mock()
        app._report_ignored_parameters([parameter], "avtr_current")
        self.assertEqual(app.parameter_manager.parameters, {LEGACY: parameter})
        app.registered_list.delete.assert_not_called()
        app._persist_current_shared_parameters.assert_not_called()

    def test_unavailable_non_vrcfury_parameter_is_not_deleted(self):
        parameter = Parameter("/avatar/parameters/Unavailable", "Unavailable", "bool")
        app = osc_control_app.OscControlApp.__new__(osc_control_app.OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager._active_avatar = "avtr_current"
        app.parameter_manager.replace_parameters([parameter])
        app.root = Mock()
        app.root.after.side_effect = lambda _delay, callback: callback()
        app.status_var = Mock()
        app.registered_list = Mock()
        app._persist_current_shared_parameters = Mock()
        app._report_ignored_parameters([parameter], "avtr_current")
        self.assertEqual(app.parameter_manager.parameters, {parameter.path: parameter})
        app.registered_list.delete.assert_not_called()
        app._persist_current_shared_parameters.assert_not_called()

    def test_websocket_path_validation_remains_exact(self):
        parameter = Parameter(HASHED, "Bottom", "bool")
        message = {
            "type": "parameter_changed",
            "path": OLD,
            "name": "Bottom",
            "parameter_type": "bool",
            "value": True,
        }
        with self.assertRaises(ValueError):
            parse_parameter_changed(message, {HASHED: parameter})


if __name__ == "__main__":
    unittest.main()
