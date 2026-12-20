import json
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from settings import settings
from osc_control_app import OscControlApp
from parameter_management import ParameterManager
from osc_core import (
    Parameter,
    build_add_parameters,
    build_registration_payload,
    load_shared_parameters,
    match_vrcfury_parameters,
    save_shared_parameters,
)


class ParameterCategoryTests(unittest.TestCase):
    def test_registration_and_live_add_include_only_nonblank_categories(self):
        parameters = [
            Parameter("/avatar/parameters/A", "A", "bool", category="  Clothing  "),
            Parameter("/avatar/parameters/B", "B", "bool", category="   "),
            Parameter("/avatar/parameters/C", "C", "bool"),
        ]
        values = {parameter.path: True for parameter in parameters}
        registered = build_registration_payload("Avatar", parameters, values)["parameters"]
        added = build_add_parameters("token", parameters, values)["parameters"]
        self.assertEqual(registered, added)
        self.assertEqual(registered[0]["category"], "Clothing")
        self.assertNotIn("category", registered[1])
        self.assertNotIn("category", registered[2])

    def test_saved_categories_round_trip_and_legacy_data_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shared.json"
            parameters = [
                Parameter("/avatar/parameters/A", "A", "bool", category="Clothing"),
                Parameter("/avatar/parameters/B", "B", "float"),
            ]
            save_shared_parameters(path, "avatar", parameters)
            saved = json.loads(path.read_text(encoding="utf-8"))["avatar"]["parameters"]
            self.assertEqual(saved[0]["category"], "Clothing")
            self.assertNotIn("category", saved[1])
            self.assertEqual(load_shared_parameters(path, "avatar"), parameters)
            saved[0]["category"] = 123
            path.write_text(json.dumps({"avatar": {"parameters": saved}}), encoding="utf-8")
            with self.assertLogs("osc_core", level="WARNING"):
                loaded = load_shared_parameters(path, "avatar")
            self.assertEqual(
                loaded, [Parameter("/avatar/parameters/A", "A", "bool"), parameters[1]]
            )

    def test_vrcfury_remap_preserves_category(self):
        original = Parameter(
            "/avatar/parameters/VF1_Clothes", "Clothes", "bool", category="Outfits"
        )
        matches = match_vrcfury_parameters(
            [original], [("/avatar/parameters/VF2_Clothes", "bool")]
        )
        self.assertEqual(matches[original.path].category, "Outfits")

    def make_app(self, category):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.editing_parameter_path = None
        app.category_var = Mock()
        app.category_var.get.return_value = category
        app.category_combo = Mock()
        app.parameter_categories = []
        app.parameter_manager.replace_parameters([])
        app.registered_list = Mock()
        app._update_oscquery_endpoints = Mock()
        app._persist_current_shared_parameters = Mock()
        app._read_parameter_options = Mock(return_value={})
        app.control_session.ready = Mock()
        app.control_session.ready.is_set.return_value = True
        app.control_session.updates = queue.Queue()
        app.parameter_manager._active_avatar = "avatar"
        app.path_var = Mock()
        app.custom_name_var = Mock()
        return app

    def test_adding_category_updates_dropdown_settings_and_live_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            app = self.make_app("  Clothing  ")
            with (
                patch.object(settings, "values", {}),
                patch.object(settings, "filename", path),
            ):
                app._add_parameter("/avatar/parameters/A", "A", "bool")
                app._add_parameter("/avatar/parameters/B", "B", "bool")
                self.assertEqual(
                    json.loads(path.read_text(encoding="utf-8"))["parameter_categories"],
                    ["Clothing"],
                )
            self.assertEqual(app.parameter_categories, ["Clothing"])
            app.category_combo.configure.assert_called_once_with(values=["", "Clothing"])
            self.assertEqual(app.control_session.updates.get_nowait()[1][0].category, "Clothing")

    def test_blank_category_not_added_and_save_failure_warns(self):
        app = self.make_app("  ")
        with patch.object(settings, "save") as save:
            app._add_parameter("/avatar/parameters/A", "A", "bool")
        save.assert_not_called()
        self.assertIsNone(app.parameter_manager.parameters["/avatar/parameters/A"].category)
        app.category_var.get.return_value = "Clothing"
        with (
            patch.object(settings, "set"),
            patch.object(settings, "save", return_value=False),
            patch("osc_control_app.messagebox.showwarning") as warning,
        ):
            app._add_parameter("/avatar/parameters/B", "B", "bool")
        warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
