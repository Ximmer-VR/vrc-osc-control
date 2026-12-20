# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import json
import queue
import threading
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch
from urllib.request import urlopen

from settings import Settings, settings as app_settings
from app_config import DEFAULT_AVATAR_CHANGE_REFRESH_DELAY_MS, SHARED_PARAMETERS_FILE
from control_session import _connect_control_websocket
from osc_services import OscListener, OscQueryAdvertisement
from parameter_management import ParameterManager
from osc_control_app import OscControlApp
from osc_core import (
    Parameter,
    build_add_parameters,
    build_clear_parameters,
    build_parameter_update,
    build_registration_payload,
    build_set_avatar_name,
    build_oscquery_host_info,
    build_oscquery_tree,
    build_oscquery_connection,
    build_remove_parameters,
    coerce_control_value,
    extract_oscquery_values,
    filter_oscquery_parameters,
    flatten_oscquery_parameters,
    parse_parameter_changed,
    registration_resume_token_from_acknowledgement,
    registration_token_from_acknowledgement,
    registration_url_from_acknowledgement,
    UnsupportedProtocolVersion,
    load_shared_parameters,
    load_avatar_name,
    save_shared_parameters,
)


class WebsocketConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        settings_get = patch(
            "control_session.settings.get", side_effect=lambda _key, default=None: default
        )
        settings_get.start()
        self.addCleanup(settings_get.stop)

    @staticmethod
    def instance_draining_error():
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        return ConnectionClosedError(
            Close(1013, "instance draining"),
            Close(1013, "instance draining"),
            True,
        )

    async def test_retries_service_unavailable_handshake_and_connects(self):
        from websockets.exceptions import InvalidStatus

        connection = object()
        unavailable = InvalidStatus(Mock(status_code=503))
        with (
            patch(
                "websockets.connect",
                new_callable=AsyncMock,
                side_effect=[unavailable, unavailable, connection],
            ) as connect,
            patch("control_session.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            result = await _connect_control_websocket("wss://example.test/ws")

        self.assertIs(result, connection)
        self.assertEqual(connect.await_count, 3)
        self.assertEqual(sleep.await_args_list, [call(1), call(1)])

    async def test_retries_instance_draining_close_and_connects(self):
        connection = object()
        with (
            patch(
                "websockets.connect",
                new_callable=AsyncMock,
                side_effect=[self.instance_draining_error(), connection],
            ) as connect,
            patch("control_session.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            result = await _connect_control_websocket("wss://example.test/ws")

        self.assertIs(result, connection)
        self.assertEqual(connect.await_count, 2)
        sleep.assert_awaited_once_with(1)

    async def test_does_not_retry_other_connection_closed_error(self):
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        closed = ConnectionClosedError(Close(1013, "other reason"), None)
        with (
            patch("websockets.connect", new_callable=AsyncMock, side_effect=closed) as connect,
            patch("control_session.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            with self.assertRaises(ConnectionClosedError):
                await _connect_control_websocket("wss://example.test/ws")

        self.assertEqual(connect.await_count, 1)
        sleep.assert_not_awaited()

    async def test_does_not_retry_non_503_handshake(self):
        from websockets.exceptions import InvalidStatus

        unavailable = InvalidStatus(Mock(status_code=502))
        with (
            patch("websockets.connect", new_callable=AsyncMock, side_effect=unavailable) as connect,
            patch("control_session.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            with self.assertRaises(InvalidStatus):
                await _connect_control_websocket("wss://example.test/ws")

        self.assertEqual(connect.await_count, 1)
        sleep.assert_not_awaited()

    async def test_stops_after_three_service_unavailable_retries(self):
        from websockets.exceptions import InvalidStatus

        unavailable = InvalidStatus(Mock(status_code=503))
        with (
            patch("websockets.connect", new_callable=AsyncMock, side_effect=unavailable) as connect,
            patch("control_session.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            with self.assertRaises(InvalidStatus):
                await _connect_control_websocket("wss://example.test/ws")

        self.assertEqual(connect.await_count, 4)
        self.assertEqual(sleep.await_args_list, [call(1), call(1), call(1)])

    async def test_stops_after_three_instance_draining_retries(self):
        from websockets.exceptions import ConnectionClosedError

        with (
            patch(
                "websockets.connect",
                new_callable=AsyncMock,
                side_effect=self.instance_draining_error(),
            ) as connect,
            patch("control_session.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            with self.assertRaises(ConnectionClosedError):
                await _connect_control_websocket("wss://example.test/ws")

        self.assertEqual(connect.await_count, 4)
        self.assertEqual(sleep.await_args_list, [call(1), call(1), call(1)])

    async def test_reconnects_after_unexpected_close_with_exponential_backoff(self):
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        app = OscControlApp.__new__(OscControlApp)

        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.osc_send_host = "127.0.0.1"
        app.osc_send_port = 9000
        app.control_session.stop_event = threading.Event()
        app.control_session.ready = threading.Event()
        app.control_session.updates = MagicMock()
        app.root = Mock()
        app.status_var = Mock()
        app.control_session.token = None
        app._read_registration_state = Mock(return_value=("avatar-id", {}))
        app._report_ignored_parameters = Mock()
        app._session_closed = Mock()

        closed = ConnectionClosedError(
            Close(1011, "server error"),
            Close(1011, "server error"),
            True,
        )
        attempts = 0

        async def run_websocket_connection(*_args):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                app.control_session.token = "session-token"
                _args[5]["token"] = "session-token"
                _args[5]["resume_token"] = "resume-credential"
            else:
                self.assertEqual(_args[5]["token"], "session-token")
                self.assertEqual(_args[5]["resume_token"], "resume-credential")
            if attempts < 4:
                raise closed

        app.control_session._run_websocket_connection = AsyncMock(
            side_effect=run_websocket_connection
        )
        to_thread = AsyncMock(
            side_effect=[
                ("avatar-id", {}),
                None,
                {},
                None,
                {},
                None,
                {},
            ]
        )

        with (
            patch.object(app.parameter_manager, "load_avatar_name", return_value="Avatar"),
            patch("control_session.settings.get", return_value=1),
            patch("control_session.asyncio.to_thread", new=to_thread),
        ):
            await app.control_session._websocket_session([], "fallback-avatar")

        self.assertEqual(app.control_session._run_websocket_connection.await_count, 4)
        self.assertEqual(
            [
                to_thread.await_args_list[index].args[1]
                for index in (1, 3, 5)
            ],
            [1, 2, 4],
        )
        self.assertEqual(app.root.after.call_count, 4)
        callback = app.root.after.call_args_list[-1].args[1]
        callback()
        app._session_closed.assert_called_once_with()


class OscQueryTests(unittest.TestCase):
    def test_load_settings_and_persist_lazy_defaults(self):
        with TemporaryDirectory() as directory:
            settings_file = Path(directory) / "settings.json"
            config = Settings()
            config.load(settings_file)
            self.assertEqual(config.get("api_websocket_url", "wss://osccontrol.app/ws"), "wss://osccontrol.app/ws")
            self.assertIsNone(config.get("oscquery_url"))
            self.assertEqual(config.get("supporter_key", ""), "")

            self.assertTrue(settings_file.is_file())
            self.assertEqual(json.loads(settings_file.read_text(encoding="utf-8")), config.values)

            settings_file.write_text(
                '{"api_websocket_url":"wss://example.test/socket",'
                '"osc_send_port":9100,"supporter_key":"supporter-token"}',
                encoding="utf-8",
            )
            customized = config.load(settings_file)
            self.assertEqual(customized["api_websocket_url"], "wss://example.test/socket")
            self.assertEqual(customized["osc_send_port"], 9100)
            self.assertEqual(customized["supporter_key"], "supporter-token")
            self.assertEqual(config.get("osc_receive_port", 0), 0)

    def test_loading_another_file_does_not_reuse_previous_settings(self):
        with TemporaryDirectory() as directory:
            first = Path(directory) / "first.json"
            second = Path(directory) / "second.json"
            first.write_text('{"supporter_key":"first"}', encoding="utf-8")
            config = Settings()
            config.load(first)
            config.load(second)

            self.assertEqual(config.get("supporter_key", ""), "")
            self.assertEqual(json.loads(second.read_text(encoding="utf-8")), {"supporter_key": ""})
            self.assertEqual(json.loads(first.read_text(encoding="utf-8")), {"supporter_key": "first"})

    def test_invalid_settings_are_reported_without_overwriting_file_or_state(self):
        with TemporaryDirectory() as directory:
            valid = Path(directory) / "valid.json"
            invalid = Path(directory) / "invalid.json"
            valid.write_text('{"supporter_key":"saved"}', encoding="utf-8")
            config = Settings()
            config.load(valid)
            for content in ("{", "[]"):
                with self.subTest(content=content):
                    invalid.write_text(content, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        config.load(invalid)
                    self.assertEqual(invalid.read_text(encoding="utf-8"), content)
                    self.assertEqual(config.values, {"supporter_key": "saved"})
                    self.assertEqual(config.filename, valid)

    def test_save_settings_persists_supporter_key(self):
        with TemporaryDirectory() as directory:
            settings_file = Path(directory) / "settings.json"
            with (
                patch.object(app_settings, "values", {}),
                patch.object(app_settings, "filename", settings_file),
            ):
                app_settings.set("supporter_key", "supporter-token")
                app_settings.save()
                self.assertEqual(app_settings.load(settings_file)["supporter_key"], "supporter-token")

    def test_register_session_saves_trimmed_supporter_key_before_registration(self):
        with TemporaryDirectory() as directory:
            settings_file = Path(directory) / "settings.json"
            app = OscControlApp.__new__(OscControlApp)
            app.parameter_manager = ParameterManager()
            app.control_session = app._create_control_session()
            app.parameter_manager.replace_parameters([])
            app.supporter_key_var = Mock()
            app.supporter_key_var.get.return_value = " supporter-token "

            with (
                patch.object(app_settings, "values", {}),
                patch.object(app_settings, "filename", settings_file),
                patch("osc_control_app.messagebox.showinfo"),
            ):
                app.register_session()
                self.assertEqual(app_settings.load(settings_file)["supporter_key"], "supporter-token")

    def test_register_session_reports_settings_save_failure(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.supporter_key_var = Mock()
        app.supporter_key_var.get.return_value = "key"
        with (
            patch.object(app_settings, "set"),
            patch.object(app_settings, "save", return_value=False),
            patch("osc_control_app.messagebox.showerror") as showerror,
            patch("osc_control_app.messagebox.showinfo") as showinfo,
        ):
            app.register_session()
        showerror.assert_called_once()
        showinfo.assert_not_called()

    def test_osc_receive_port_defaults_to_os_assigned(self):
        with (
            patch("osc_control_app.settings.get", side_effect=lambda _key, default=None: default),
            patch("osc_control_app.StringVar", return_value=MagicMock()),
            patch("osc_control_app.BooleanVar", return_value=MagicMock()),
            patch.object(OscControlApp, "_build_ui"),
            patch.object(OscControlApp, "_start_osc_listener"),
            patch("osc_control_app.OscQueryDiscovery.start"),
        ):
            app = OscControlApp(Mock())
        self.assertEqual(app.osc_listener.port, 0)

    def test_osc_receive_port_uses_configured_value(self):
        def get_setting(key, default=None):
            return 9100 if key == "osc_receive_port" else default

        with (
            patch("osc_control_app.settings.get", side_effect=get_setting),
            patch("osc_control_app.StringVar", return_value=MagicMock()),
            patch("osc_control_app.BooleanVar", return_value=MagicMock()),
            patch.object(OscControlApp, "_build_ui"),
            patch.object(OscControlApp, "_start_osc_listener"),
            patch("osc_control_app.OscQueryDiscovery.start"),
        ):
            app = OscControlApp(Mock())
        self.assertEqual(app.osc_listener.port, 9100)

    def test_oscquery_host_info_advertises_actual_udp_port(self):
        self.assertEqual(
            build_oscquery_host_info("OSC Control", "127.0.0.1", 54321),
            {
                "NAME": "OSC Control",
                "EXTENSIONS": {
                    "ACCESS": True,
                    "CLIPMODE": False,
                    "RANGE": True,
                    "TYPE": True,
                    "VALUE": True,
                },
                "OSC_IP": "127.0.0.1",
                "OSC_PORT": 54321,
                "OSC_TRANSPORT": "UDP",
            },
        )

    def test_oscquery_tree_contains_writable_parameter_endpoints(self):
        tree = build_oscquery_tree(
            [
                ("/avatar/change", "string"),
                ("/avatar/parameters/Wave", "bool"),
                ("/avatar/parameters/Speed", "float"),
            ]
        )

        self.assertEqual(tree["FULL_PATH"], "/")
        self.assertEqual(
            tree["CONTENTS"]["avatar"]["CONTENTS"]["change"],
            {
                "FULL_PATH": "/avatar/change",
                "TYPE": "s",
                "ACCESS": 2,
            },
        )
        parameters = tree["CONTENTS"]["avatar"]["CONTENTS"]["parameters"]["CONTENTS"]
        self.assertEqual(parameters["Wave"]["TYPE"], "T")
        self.assertEqual(parameters["Speed"]["TYPE"], "f")
        self.assertEqual(parameters["Speed"]["ACCESS"], 2)

    def test_osc_listener_uses_the_os_assigned_udp_port(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.osc_listener = OscListener(
            "127.0.0.1", 0, app._on_avatar_change, app._on_osc_parameter
        )
        app.status_var = Mock()

        app._start_osc_listener()
        try:
            self.assertGreater(app.osc_listener.port, 0)
            self.assertEqual(app.osc_listener.server.server_address[1], app.osc_listener.port)
        finally:
            app.osc_listener.close()

    def test_osc_parameter_packets_are_queued_for_the_active_session(self):
        from pythonosc.dispatcher import Dispatcher
        from pythonosc.osc_message_builder import OscMessageBuilder

        parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager.replace_parameters([parameter])

        app.control_session.ready = threading.Event()
        app.control_session.ready.set()
        app.control_session.updates = queue.Queue()

        dispatcher = Dispatcher()
        dispatcher.map("/avatar/change", app._on_avatar_change)
        dispatcher.set_default_handler(app._on_osc_parameter)
        message = OscMessageBuilder(address=parameter.path)
        message.add_arg(0.75)
        dispatcher.call_handlers_for_packet(
            message.build().dgram, ("127.0.0.1", 9001)
        )

        self.assertEqual(app.parameter_manager.values, {parameter.path: 0.75})
        self.assertEqual(
            app.control_session.updates.get_nowait(),
            ("update_parameter", parameter.path, 0.75),
        )

    def test_advertises_bound_udp_port_in_oscquery_host_info(self):
        listener = OscListener("127.0.0.1", 0, Mock(), Mock())
        listener.start()
        advertisement = OscQueryAdvertisement(listener, Mock())
        zeroconf = Mock()
        try:
            advertisement.register(zeroconf)
            self.assertEqual(zeroconf.register_service.call_count, 2)
            osc_service = zeroconf.register_service.call_args_list[0].args[0]
            oscquery_service = zeroconf.register_service.call_args_list[1].args[0]
            self.assertEqual(osc_service.type, "_osc._udp.local.")
            self.assertEqual(osc_service.port, listener.port)
            self.assertEqual(oscquery_service.type, "_oscjson._tcp.local.")

            host_info_url = f"http://127.0.0.1:{oscquery_service.port}/?HOST_INFO"
            with urlopen(host_info_url, timeout=2) as response:
                host_info = json.loads(response.read().decode("utf-8"))
            self.assertEqual(host_info["OSC_IP"], "127.0.0.1")
            self.assertEqual(host_info["OSC_PORT"], listener.port)
            self.assertEqual(host_info["OSC_TRANSPORT"], "UDP")
        finally:
            advertisement.close()
            listener.close()

    def test_shared_parameters_are_saved_and_loaded_per_avatar(self):
        with TemporaryDirectory() as directory:
            file_path = Path(directory) / "shared.json"
            avatar_a = [Parameter("/avatar/parameters/Wave", "Wave", "bool")]
            avatar_b = [Parameter("/avatar/parameters/Speed", "Pace", "float")]

            save_shared_parameters(file_path, "avtr_a", avatar_a, "Avatar Alpha")
            save_shared_parameters(file_path, "avtr_a", avatar_a)
            save_shared_parameters(file_path, "avtr_b", avatar_b)

            self.assertEqual(load_shared_parameters(file_path, "avtr_a"), avatar_a)
            self.assertEqual(load_shared_parameters(file_path, "avtr_b"), avatar_b)
            self.assertEqual(load_shared_parameters(file_path, "avtr_missing"), [])
            self.assertEqual(load_avatar_name(file_path, "avtr_a"), "Avatar Alpha")
            self.assertEqual(load_avatar_name(file_path, "avtr_b"), "")

    def test_numeric_parameter_options_round_trip(self):
        with TemporaryDirectory() as directory:
            file_path = Path(directory) / "shared.json"
            parameters = [
                Parameter(
                    "/avatar/parameters/Speed",
                    "Speed",
                    "float",
                    min=-1.5,
                    max=2.5,
                ),
                Parameter(
                    "/avatar/parameters/Level",
                    "Level",
                    "int",
                    min=1,
                    max=10,
                    slider=True,
                ),
            ]

            save_shared_parameters(file_path, "avtr_options", parameters)

            self.assertEqual(load_shared_parameters(file_path, "avtr_options"), parameters)

    def test_bool_button_round_trips_and_is_sent_only_when_enabled(self):
        button = Parameter("/avatar/parameters/Button", "Button", "bool", button=True)
        toggle = Parameter("/avatar/parameters/Toggle", "Toggle", "bool")
        values = {button.path: False, toggle.path: True}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "shared.json"
            save_shared_parameters(path, "avatar", [button, toggle])
            saved = json.loads(path.read_text(encoding="utf-8"))["avatar"]["parameters"]
            self.assertIs(saved[0]["button"], True)
            self.assertNotIn("button", saved[1])
            self.assertEqual(load_shared_parameters(path, "avatar"), [button, toggle])

        for payload in (
            build_registration_payload("", [button, toggle], values),
            build_add_parameters("token", [button, toggle], values),
        ):
            self.assertIs(payload["parameters"][0]["button"], True)
            self.assertNotIn("button", payload["parameters"][1])

    def test_saved_button_must_be_boolean_and_apply_only_to_bool_parameters(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "shared.json"
            entries = [
                {"path": "/avatar/parameters/Valid", "name": "Valid", "type": "bool", "button": False},
                {"path": "/avatar/parameters/Bad", "name": "Bad", "type": "bool", "button": "true"},
                {"path": "/avatar/parameters/Int", "name": "Int", "type": "int", "button": True},
            ]
            path.write_text(json.dumps({"avatar": {"parameters": entries}}), encoding="utf-8")
            self.assertEqual(
                load_shared_parameters(path, "avatar"),
                [Parameter("/avatar/parameters/Valid", "Valid", "bool")],
            )

    def test_legacy_parameter_definitions_use_api_default_ranges(self):
        with TemporaryDirectory() as directory:
            file_path = Path(directory) / "shared.json"
            file_path.write_text(
                '{"avtr_legacy":{"parameters":['
                '{"path":"/avatar/parameters/Speed","name":"Speed","type":"float"},'
                '{"path":"/avatar/parameters/Level","name":"Level","type":"int"}'
                ']}}',
                encoding="utf-8",
            )

            parameters = load_shared_parameters(file_path, "avtr_legacy")

        self.assertEqual(parameters[0].min, None)
        self.assertEqual(parameters[0].max, None)
        self.assertEqual(parameters[1].min, None)
        self.assertEqual(parameters[1].max, None)
        self.assertFalse(parameters[1].slider)

    def test_loads_legacy_avatar_parameter_lists(self):
        with TemporaryDirectory() as directory:
            file_path = Path(directory) / "shared.json"
            parameter = Parameter("/avatar/parameters/Wave", "Wave", "bool")
            file_path.write_text(
                '{"avtr_legacy":[{"path":"/avatar/parameters/Wave",'
                '"name":"Wave","type":"bool"}]}',
                encoding="utf-8",
            )

            self.assertEqual(load_shared_parameters(file_path, "avtr_legacy"), [parameter])
            self.assertEqual(load_avatar_name(file_path, "avtr_legacy"), "")

    def test_set_avatar_name_command(self):
        self.assertEqual(
            build_set_avatar_name("Avatar Alpha"),
            {"type": "set_avatar_name", "name": "Avatar Alpha"},
        )

    def test_saving_avatar_name_persists_and_queues_live_update(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager._active_avatar = "avtr_alpha"
        app.avatar_name_var = Mock()
        app.avatar_name_var.get.return_value = "  Avatar Alpha  "
        app.parameter_manager.replace_parameters([])
        app.control_session.ready = Mock()
        app.control_session.ready.is_set.return_value = True
        app.control_session.updates = Mock()
        app.status_var = Mock()

        with patch("parameter_management.save_shared_parameters") as save_parameters:
            app.save_avatar_name()

        save_parameters.assert_called_once_with(
            SHARED_PARAMETERS_FILE, "avtr_alpha", [], "Avatar Alpha"
        )
        app.control_session.updates.put.assert_called_once_with(
            ("set_avatar_name", "Avatar Alpha")
        )

    def test_avatar_change_schedules_parameter_refresh(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager._active_avatar = "avtr_old"
        app.avatar_var = Mock()
        app.avatar_name_var = Mock()

        app.root = Mock()
        app.status_var = Mock()
        app.registered_list = Mock()
        app.registered_list.selection.return_value = ()
        app.registered_list.get_children.return_value = ()
        app.move_up_button = Mock()
        app.move_down_button = Mock()
        app.osc_advertisement = Mock()
        app.editing_parameter_path = None
        app.registered_list.get_children.return_value = ()
        app.control_session.thread = None
        app.refresh_parameters = Mock()
        app.osc_query = Mock()
        app._filter_available = Mock()

        with (
            patch("parameter_management.load_shared_parameters", return_value=[]),
            patch("parameter_management.load_avatar_name", return_value=""),
            patch("osc_control_app.settings.get", side_effect=lambda _key, default=None: default),
        ):
            app._set_active_avatar("avtr_new")

        app.root.after.assert_called_once_with(
            DEFAULT_AVATAR_CHANGE_REFRESH_DELAY_MS, app.refresh_parameters
        )

    def test_registration_includes_initial_parameter_values(self):
        parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
        payload = build_registration_payload("", [parameter], {parameter.path: 0.75})

        self.assertEqual(payload["type"], "register")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["parameters"][0]["value"], 0.75)
        self.assertNotIn("min", payload["parameters"][0])
        self.assertNotIn("max", payload["parameters"][0])
        self.assertNotIn("token", payload)
        self.assertNotIn("resume_token", payload)
        with self.assertRaises(ValueError):
            build_registration_payload("", [parameter], {})

    def test_registration_includes_resume_credentials_only_when_both_are_set(self):
        parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
        values = {parameter.path: 0.75}

        payload = build_registration_payload(
            "",
            [parameter],
            values,
            token="session-token",
            resume_token="resume-credential",
        )

        self.assertEqual(payload["token"], "session-token")
        self.assertEqual(payload["resume_token"], "resume-credential")
        with self.assertRaises(ValueError):
            build_registration_payload(
                "", [parameter], values, token="session-token"
            )
        with self.assertRaises(ValueError):
            build_registration_payload(
                "", [parameter], values, token="", resume_token="resume-credential"
            )

    def test_registration_includes_optional_numeric_parameter_options(self):
        float_parameter = Parameter(
            "/avatar/parameters/Speed", "Speed", "float", min=-1.0, max=1.0
        )
        int_parameter = Parameter(
            "/avatar/parameters/Level", "Level", "int", min=2, max=20, slider=True
        )
        payload = build_registration_payload(
            "",
            [float_parameter, int_parameter],
            {float_parameter.path: 0.5, int_parameter.path: 10},
        )

        self.assertEqual(payload["parameters"][0]["min"], -1.0)
        self.assertEqual(payload["parameters"][0]["max"], 1.0)
        self.assertEqual(payload["parameters"][1]["min"], 2)
        self.assertEqual(payload["parameters"][1]["max"], 20)
        self.assertTrue(payload["parameters"][1]["slider"])
        self.assertNotIn("slider", payload["parameters"][0])

    def test_registration_includes_optional_supporter_key_only_when_set(self):
        parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
        values = {parameter.path: 0.75}

        payload = build_registration_payload(
            "",
            [parameter],
            values,
            supporter_key="supporter-token",
            password="secret",
        )
        self.assertEqual(payload["supporter_key"], "supporter-token")
        self.assertEqual(payload["password"], "secret")
        self.assertNotIn("supporter_key", build_registration_payload("", [parameter], values))
        self.assertNotIn(
            "password",
            build_registration_payload(
                "", [parameter], values, supporter_key="supporter-token", password=""
            ),
        )
        self.assertNotIn(
            "password",
            build_registration_payload("", [parameter], values, password="secret"),
        )
        self.assertNotIn(
            "supporter_key",
            build_registration_payload("", [parameter], values, supporter_key=""),
        )
        resumed_payload = build_registration_payload(
            "",
            [parameter],
            values,
            supporter_key="supporter-token",
            token="session-token",
            resume_token="resume-credential",
        )
        self.assertNotIn("supporter_key", resumed_payload)
        self.assertNotIn("password", resumed_payload)
        self.assertEqual(resumed_payload["token"], "session-token")
        self.assertEqual(resumed_payload["resume_token"], "resume-credential")

    def test_registration_state_skips_parameters_missing_from_current_avatar(self):
        available = Parameter("/avatar/parameters/Speed", "Speed", "float")
        missing = Parameter("/avatar/parameters/OldSpeed", "Old speed", "float")
        state = {
            "FULL_PATH": "/",
            "CONTENTS": {
                "avatar": {
                    "CONTENTS": {
                        "change": {"FULL_PATH": "/avatar/change", "VALUE": ["avtr_current"]},
                        "parameters": {
                            "CONTENTS": {
                                "Speed": {
                                    "FULL_PATH": available.path,
                                    "VALUE": [0.75],
                                }
                            }
                        },
                    }
                }
            },
        }
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.oscquery_url = "http://localhost:9001/"

        app.osc_query = Mock()
        app.osc_query.read_document.return_value = state
        app.osc_query.read_value.side_effect = RuntimeError("not found")

        avatar_id, values = app._read_registration_state(
            [available, missing], "avtr_fallback"
        )

        self.assertEqual(avatar_id, "avtr_current")
        self.assertEqual(values[available.path], 0.75)
        self.assertNotIn(missing.path, values)

    def test_parameter_value_read_skips_missing_parameters(self):
        available = Parameter("/avatar/parameters/Speed", "Speed", "float")
        missing = Parameter("/avatar/parameters/OldSpeed", "Old speed", "float")
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.oscquery_url = "http://localhost:9001/"

        app.osc_query = Mock()
        app.osc_query.read_value.side_effect = [0.75, None]

        values = app._read_parameter_values([available, missing])

        self.assertEqual(values, {available.path: 0.75})

    def test_ignored_parameters_are_reported_and_kept_in_saved_set(self):
        available = Parameter("/avatar/parameters/Speed", "Speed", "float")
        missing = Parameter("/avatar/parameters/OldSpeed", "Old speed", "float")
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager._active_avatar = "avtr_current"
        app.parameter_manager.replace_parameters([available, missing])
        app.registered_list = Mock()
        app.root = Mock()
        app.status_var = Mock()
        app._persist_current_shared_parameters = Mock()
        app.osc_advertisement = Mock()

        app._report_ignored_parameters([missing], "avtr_current")
        app.root.after.call_args.args[1]()

        self.assertEqual(app.parameter_manager.parameters, {available.path: available, missing.path: missing})
        app.registered_list.delete.assert_not_called()
        app._persist_current_shared_parameters.assert_not_called()
        app.status_var.set.assert_called_once_with(
            f"Ignored unavailable avatar parameters (kept in saved list): {missing.name} ({missing.path})"
        )

    def test_moving_shared_parameter_updates_order_persistence_and_active_session(self):
        first = Parameter("/avatar/parameters/First", "First", "bool")
        second = Parameter("/avatar/parameters/Second", "Second", "bool")
        third = Parameter("/avatar/parameters/Third", "Third", "bool")
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager.replace_parameters([first, second, third])
        app.registered_list = Mock()
        app.registered_list.selection.return_value = (second.path,)
        app.registered_list.get_children.side_effect = [
            (first.path, second.path, third.path),
            (second.path, first.path, third.path),
        ]
        app.move_up_button = Mock()
        app.move_down_button = Mock()
        app.parameter_manager._active_avatar = "avtr_current"
        app.avatar_name_var = Mock()
        app.avatar_name_var.get.return_value = "Avatar"
        app.control_session.thread = Mock()
        app.control_session.thread.is_alive.return_value = True
        app.control_session.updates = Mock()
        app._persist_current_shared_parameters = Mock()

        app.move_selected(-1)

        self.assertEqual(
            list(app.parameter_manager.parameters.values()), [second, first, third]
        )
        app.registered_list.move.assert_called_once_with(second.path, "", 0)
        app.registered_list.selection_set.assert_called_once_with(second.path)
        app._persist_current_shared_parameters.assert_called_once_with()
        app.control_session.updates.put.assert_called_once_with(
            (
                "replace_parameters",
                "avtr_current",
                [second, first, third],
                "Avatar",
            )
        )
        app.move_up_button.configure.assert_called_once_with(state="disabled")
        app.move_down_button.configure.assert_called_once_with(state="normal")

    def test_moving_shared_parameter_past_list_boundary_is_ignored(self):
        parameter = Parameter("/avatar/parameters/First", "First", "bool")
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager.replace_parameters([parameter])
        app.registered_list = Mock()
        app.registered_list.selection.return_value = (parameter.path,)
        app.registered_list.get_children.return_value = (parameter.path,)
        app._persist_current_shared_parameters = Mock()

        app.move_selected(-1)

        app.registered_list.move.assert_not_called()
        app._persist_current_shared_parameters.assert_not_called()

    def test_parameter_update_command_contains_token_path_and_value(self):
        self.assertEqual(
            build_parameter_update("server-token", "/avatar/parameters/Speed", 0.75),
            {
                "type": "update_parameter",
                "token": "server-token",
                "path": "/avatar/parameters/Speed",
                "value": 0.75,
            },
        )

    def test_parameter_management_commands(self):
        parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
        values = {parameter.path: 0.75}

        self.assertEqual(
            build_add_parameters("session-token", [parameter], values),
            {
                "type": "add_parameters",
                "token": "session-token",
                "parameters": [
                    {
                        "path": parameter.path,
                        "name": parameter.name,
                        "type": parameter.type,
                        "value": 0.75,
                    }
                ],
            },
        )
        self.assertEqual(
            build_remove_parameters("session-token", [parameter.path]),
            {
                "type": "remove_parameters",
                "token": "session-token",
                "paths": [parameter.path],
            },
        )
        self.assertEqual(
            build_clear_parameters("session-token"),
            {"type": "clear_parameters", "token": "session-token"},
        )

    def test_parses_parameter_changed_message(self):
        parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
        changed, value = parse_parameter_changed(
            {
                "type": "parameter_changed",
                "path": parameter.path,
                "name": parameter.name,
                "parameter_type": parameter.type,
                "value": 0.75,
            },
            {parameter.path: parameter},
        )

        self.assertEqual(changed, parameter)
        self.assertEqual(value, 0.75)

    def test_rejects_unregistered_or_mismatched_parameter_changed_message(self):
        parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
        registered = {parameter.path: parameter}
        message = {
            "type": "parameter_changed",
            "path": parameter.path,
            "name": parameter.name,
            "parameter_type": parameter.type,
            "value": 0.75,
        }

        with self.assertRaises(ValueError):
            parse_parameter_changed({**message, "path": "/avatar/parameters/Unknown"}, registered)
        with self.assertRaises(ValueError):
            parse_parameter_changed({**message, "parameter_type": "bool"}, registered)

    def test_ignores_avatar_name_updated_websocket_event(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.root = Mock()
        app.status_var = Mock()

        app._apply_remote_parameter = Mock()

        app.control_session._handle_websocket_command(
            '{"type":"avatar_name_updated","name":"Eclipse"}', {}
        )

        app._apply_remote_parameter.assert_not_called()
        app.status_var.set.assert_not_called()
        self.assertEqual(app.parameter_manager.values, {})

    def test_end_session_stops_active_session_and_disables_button_until_closed(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.control_session.stop_event = threading.Event()
        app.control_session.stop_event.clear()
        app.control_session.ready = threading.Event()
        app.control_session.ready.set()
        app.register_button = Mock()
        app.copy_button = Mock()
        app.open_button = Mock()
        app.status_var = Mock()

        app.end_session()

        self.assertTrue(app.control_session.stop_event.is_set())
        self.assertFalse(app.control_session.ready.is_set())
        app.register_button.configure.assert_called_once_with(
            state="disabled", text="Ending session..."
        )
        app.copy_button.configure.assert_called_once_with(state="disabled")
        app.open_button.configure.assert_called_once_with(state="disabled")
        app.status_var.set.assert_called_once_with("Ending control session...")

    def test_session_ready_switches_button_to_end_session(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.share_link_var = Mock()
        app.copy_button = Mock()
        app.open_button = Mock()
        app.register_button = Mock()
        app.status_var = Mock()
        app.end_session = Mock()

        app._session_ready("https://osccontrol.app/t/token")

        app.register_button.configure.assert_called_once_with(
            state="normal",
            text="End Session",
            command=app.end_session,
        )

    def test_session_closed_restores_registration_button_after_user_ends_session(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.control_session.stop_event = threading.Event()
        app.control_session.stop_event.set()
        app.register_button = Mock()
        app.share_link_var = Mock()
        app.copy_button = Mock()
        app.open_button = Mock()
        app.status_var = Mock()
        app.register_session = Mock()

        app._session_closed()

        self.assertFalse(app.control_session.stop_event.is_set())
        app.register_button.configure.assert_called_once_with(
            state="normal",
            text="Connect and create share link",
            command=app.register_session,
        )
        app.share_link_var.set.assert_called_once_with("")
        app.copy_button.configure.assert_called_once_with(state="disabled")
        app.open_button.configure.assert_called_once_with(state="disabled")
        app.status_var.set.assert_called_once_with("Control session ended.")

    def test_extracts_current_values_from_oscquery_tree(self):
        values = extract_oscquery_values(
            {
                "FULL_PATH": "/",
                "CONTENTS": {
                    "avatar": {
                        "CONTENTS": {
                            "parameters": {
                                "CONTENTS": {
                                    "Speed": {"FULL_PATH": "/avatar/parameters/Speed", "VALUE": [0.75]}
                                }
                            }
                        }
                    }
                },
            }
        )

        self.assertEqual(values["/avatar/parameters/Speed"], 0.75)

    def test_uses_token_returned_by_service(self):
        token = registration_token_from_acknowledgement(
            {
                "type": "registered",
                "version": 1,
                "token": "service-created-token",
                "resume_token": "service-issued-resume-credential",
                "url": "http://osccontrol.app/t/service-created-token",
                "count": 16,
            }
        )

        self.assertEqual(token, "service-created-token")
        self.assertEqual(
            registration_resume_token_from_acknowledgement(
                {
                    "type": "registered",
                    "token": "service-created-token",
                    "resume_token": "service-issued-resume-credential",
                }
            ),
            "service-issued-resume-credential",
        )
        with self.assertRaises(RuntimeError):
            registration_resume_token_from_acknowledgement(
                {"type": "registered", "token": "service-created-token"}
            )
        self.assertEqual(
            registration_url_from_acknowledgement(
                {
                    "type": "registered",
                    "version": 1,
                    "token": "service-created-token",
                    "url": "http://osccontrol.app/t/service-created-token",
                    "count": 16,
                }
            ),
            "http://osccontrol.app/t/service-created-token",
        )
        self.assertIsNone(
            registration_url_from_acknowledgement(
                {"type": "registered", "token": "service-created-token"}
            )
        )
        with self.assertRaises(RuntimeError):
            registration_url_from_acknowledgement(
                {"type": "registered", "url": " "}
            )
        with self.assertRaises(RuntimeError):
            registration_token_from_acknowledgement({"type": "registered"})

    def test_unsupported_api_version_requests_client_update(self):
        with self.assertRaises(UnsupportedProtocolVersion) as raised:
            registration_token_from_acknowledgement(
                {
                    "type": "error",
                    "code": "unsupported_version",
                    "message": "Unsupported protocol version; expected 2",
                }
            )

        self.assertIn("client likely needs an update", str(raised.exception))
        self.assertIn("expected 2", str(raised.exception))

    def test_filters_parameter_paths_case_insensitively(self):
        parameters = [
            ("/avatar/parameters/LeftHand", "bool"),
            ("/avatar/parameters/WalkSpeed", "float"),
        ]

        self.assertEqual(
            filter_oscquery_parameters(parameters, "lefthand"),
            [("/avatar/parameters/LeftHand", "bool")],
        )
        self.assertEqual(filter_oscquery_parameters(parameters, " "), parameters)
        self.assertEqual(
            filter_oscquery_parameters(parameters, "", {"/avatar/parameters/LeftHand"}),
            [("/avatar/parameters/WalkSpeed", "float")],
        )
        ft_parameters = [
            ("/avatar/parameters/FT/Expression", "float"),
            ("/avatar/parameters/FT/Eyes/Left", "float"),
            ("/avatar/parameters/Other", "bool"),
        ]
        self.assertEqual(
            filter_oscquery_parameters(
                ft_parameters, "", {"/avatar/parameters/FT/*"}
            ),
            [("/avatar/parameters/Other", "bool")],
        )
        self.assertEqual(len(parameters), 2)

    def test_builds_connection_from_service_advertisement(self):
        connection = build_oscquery_connection(
            "vrchat.local.",
            9001,
            {b"OSC_IP": b"127.0.0.1", b"OSC_PORT": b"9000"},
            ["192.168.1.40"],
        )

        self.assertEqual(connection.url, "http://192.168.1.40:9001/")
        self.assertEqual(connection.osc_host, "127.0.0.1")
        self.assertEqual(connection.osc_port, 9000)

    def test_finds_supported_avatar_parameter_types(self):
        document = {
            "FULL_PATH": "/",
            "CONTENTS": {
                "avatar": {
                    "CONTENTS": {
                        "parameters": {
                            "CONTENTS": {
                                "Wave": {"TYPE": "F"},
                                "Speed": {"TYPE": "f"},
                                "Label": {"TYPE": "s"},
                                "Unsupported": {"TYPE": "b"},
                            }
                        }
                    }
                },
                "other": {"FULL_PATH": "/other", "TYPE": "f"},
            },
        }

        self.assertEqual(
            flatten_oscquery_parameters(document),
            [
                ("/avatar/parameters/Label", "string"),
                ("/avatar/parameters/Speed", "float"),
                ("/avatar/parameters/Wave", "bool"),
            ],
        )

    def test_coerces_and_validates_values(self):
        self.assertIs(coerce_control_value(1, "bool"), True)
        self.assertEqual(coerce_control_value(4, "int"), 4)
        self.assertEqual(coerce_control_value(2, "float"), 2.0)
        self.assertEqual(coerce_control_value("hello", "string"), "hello")
        with self.assertRaises(ValueError):
            coerce_control_value("yes", "bool")

    def test_parameter_options_accept_blank_bounds_and_validate_ranges(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.minimum_var = Mock()
        app.maximum_var = Mock()
        app.minimum_var.get.return_value = ""
        app.maximum_var.get.return_value = ""
        app.slider_var = Mock()
        app.slider_var.get.return_value = True

        self.assertEqual(
            app._read_parameter_options("float"),
            {"min": None, "max": None, "slider": False},
        )
        self.assertEqual(
            app._read_parameter_options("int"),
            {"min": None, "max": None, "slider": True},
        )
        app.minimum_var.get.return_value = "10"
        app.maximum_var.get.return_value = "2"
        with self.assertRaises(ValueError):
            app._read_parameter_options("int")
        app.minimum_var.get.return_value = "not a number"
        with self.assertRaises(ValueError):
            app._read_parameter_options("float")


if __name__ == "__main__":
    unittest.main()