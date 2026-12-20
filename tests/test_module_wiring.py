import json
import queue
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.error import HTTPError
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from osc_control_app import OscControlApp
from control_session import ControlSession
from osc_core import Parameter
from osc_services import (
    OscListener, OscQueryAdvertisement, OscQueryClient, OscQueryDiscovery, OscSender,
)
from parameter_management import ParameterManager
from pythonosc.dispatcher import Dispatcher
from pythonosc.osc_message_builder import OscMessageBuilder
from pythonosc.udp_client import SimpleUDPClient


class ParameterManagerTests(unittest.TestCase):
    def test_avatar_switch_restores_saved_selections_and_clears_live_state(self):
        first = Parameter("/avatar/parameters/A", "A", "bool")
        second = Parameter("/avatar/parameters/B", "B", "float")
        with TemporaryDirectory() as directory:
            manager = ParameterManager(Path(directory) / "shared.json")
            self.assertTrue(manager.activate_avatar("avtr_first"))
            manager.replace_parameters([first, second])
            manager.save(" First ")
            manager.set_value(first.path, True)
            manager.update_from_oscquery([(first.path, "bool")], {first.path: False})

            self.assertTrue(manager.activate_avatar("avtr_second"))
            self.assertEqual(manager.parameters, {})
            self.assertEqual(manager.values, {})
            self.assertEqual(manager.available_parameters, [])
            self.assertEqual(manager.avatar_name, "")
            manager.replace_parameters([second])
            manager.save("Second")

            self.assertTrue(manager.activate_avatar("avtr_first"))
            self.assertEqual(list(manager.parameters.values()), [first, second])
            self.assertEqual(manager.avatar_name, "First")
            self.assertFalse(manager.activate_avatar("avtr_first"))

    def test_parameter_snapshots_cannot_modify_manager_state(self):
        parameter = Parameter("/avatar/parameters/A", "A", "bool")
        manager = ParameterManager()
        manager.replace_parameters([parameter])
        manager.set_value(parameter.path, True)
        manager.update_from_oscquery([(parameter.path, "bool")], {})
        manager.parameters.clear()
        manager.values.clear()
        manager.available_parameters.clear()
        self.assertEqual(manager.parameters, {parameter.path: parameter})
        self.assertEqual(manager.values, {parameter.path: True})
        self.assertEqual(manager.available_parameters, [(parameter.path, "bool")])

    def test_remap_does_not_overwrite_new_avatar_or_edited_parameter(self):
        original = Parameter("/avatar/parameters/VF1_A", "A", "bool")
        edited = Parameter(original.path, "Edited", "bool")
        replacement = Parameter("/avatar/parameters/VF2_A", "A", "bool")
        with TemporaryDirectory() as directory:
            manager = ParameterManager(Path(directory) / "shared.json")
            manager.activate_avatar("avtr_first")
            manager.replace_parameters([original])
            replacements = {original.path: replacement}
            originals = {original.path: original}
            generation = manager._avatar_generation
            self.assertFalse(manager.apply_remap("avtr_other", generation, replacements, originals))
            manager.update_parameter(edited, original.path)
            self.assertFalse(manager.apply_remap("avtr_first", generation, replacements, originals))
            self.assertEqual(manager.parameters, {edited.path: edited})
            manager.activate_avatar("avtr_other")
            manager.activate_avatar("avtr_first")
            manager.replace_parameters([original])
            self.assertFalse(manager.apply_remap("avtr_first", generation, replacements, originals))
            self.assertEqual(manager.parameters, {original.path: original})

    def test_failed_save_does_not_replace_saved_avatar_name(self):
        with TemporaryDirectory() as directory:
            manager = ParameterManager(Path(directory) / "shared.json")
            manager.activate_avatar("avtr_first")
            manager.save("Original")
            with patch("parameter_management.save_shared_parameters", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    manager.save("New")
            self.assertEqual(manager.avatar_name, "Original")


class ModuleWiringTests(unittest.TestCase):
    def test_entry_point_constructs_application_and_runs_mainloop(self):
        root = Mock()
        with (
            patch("main.settings.load") as load_settings,
            patch("main.settings.get", return_value="theme"),
            patch("main.configure_logging"),
            patch("main.set_windows_app_user_model_id"),
            patch("main.set_application_icon") as set_icon,
            patch("main.ttk.App", return_value=root),
            patch("main.OscControlApp") as app,
        ):
            from main import main
            main([])

        load_settings.assert_called_once()
        set_icon.assert_called_once_with(root)
        app.assert_called_once_with(root, auto_connect=False)
        root.mainloop.assert_called_once_with()

    def test_entry_point_passes_auto_connect_option(self):
        root = Mock()
        with (
            patch("main.settings.load"),
            patch("main.settings.get", return_value="theme"),
            patch("main.configure_logging"),
            patch("main.set_windows_app_user_model_id"),
            patch("main.set_application_icon"),
            patch("main.ttk.App", return_value=root),
            patch("main.OscControlApp") as app,
        ):
            from main import main
            main(["--auto-connect"])

        app.assert_called_once_with(root, auto_connect=True)

    def test_auto_connect_waits_for_avatar_and_shared_parameters_and_runs_once(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.auto_connect = True
        app.parameter_manager._active_avatar = "Waiting for VRChat"
        app.parameter_manager.replace_parameters([])
        app.control_session = Mock()
        app.control_session.thread = None

        app._filter_available = Mock()
        app._set_active_avatar = Mock()
        app.status_var = Mock()
        app.register_session = Mock()
        parameter = Parameter("/avatar/parameters/Wave", "Wave", "bool")

        app._show_available([], {}, None)
        app.parameter_manager.replace_parameters([parameter])
        app._show_available([], {}, None)
        app.parameter_manager.replace_parameters([])
        app.parameter_manager._active_avatar = "avtr_test"
        app._show_available([], {}, None)
        app.register_session.assert_not_called()

        app.parameter_manager.replace_parameters([parameter])
        app._show_available([(parameter.path, parameter.type)], {}, None)
        app._show_available([(parameter.path, parameter.type)], {}, None)
        app.register_session.assert_called_once_with()
        self.assertFalse(app.auto_connect)

    def test_auto_connect_respects_disabled_flag_and_running_session(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.auto_connect = False
        app.parameter_manager._active_avatar = "avtr_test"
        parameter = Parameter("/avatar/parameters/Wave", "Wave", "bool")
        app.parameter_manager.replace_parameters([parameter])
        app.control_session = Mock()
        app.control_session.thread.is_alive.return_value = True

        app._filter_available = Mock()
        app.status_var = Mock()
        app.register_session = Mock()

        app._show_available([], {}, None)
        app.auto_connect = True
        app._show_available([], {}, None)
        app.register_session.assert_not_called()

    def test_auto_connect_loads_saved_avatar_before_registration(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.auto_connect = True
        app.parameter_manager._active_avatar = "Waiting for VRChat"
        app.parameter_manager.replace_parameters([])
        app.avatar_var = Mock()
        app.osc_query = Mock()
        app.avatar_name_var = Mock()

        app.control_session = Mock()
        app.control_session.thread = None
        app.root = Mock()
        app.status_var = Mock()
        app._filter_available = Mock()
        app._replace_shared_parameters = Mock()
        app.register_session = Mock()
        app.refresh_parameters = Mock()
        parameter = Parameter("/avatar/parameters/Wave", "Wave", "bool")

        with (
            patch("parameter_management.load_shared_parameters", return_value=[parameter]),
            patch("parameter_management.load_avatar_name", return_value="Avatar"),
            patch("osc_control_app.settings.get", side_effect=lambda _key, default=None: default),
        ):
            app._show_available([(parameter.path, parameter.type)], {parameter.path: True}, "avtr_test")

        self.assertEqual(app.parameter_manager._active_avatar, "avtr_test")
        self.assertEqual(app.parameter_manager.parameters, {parameter.path: parameter})
        self.assertIs(app.parameter_manager.values[parameter.path], True)
        app.register_session.assert_called_once_with()

    def test_control_session_runner_forwards_arguments_to_worker(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        session = app._create_control_session()
        session._websocket_session = AsyncMock()
        parameters = [Parameter("/avatar/parameters/Wave", "Wave", "bool")]

        session._run_session(parameters, "avatar", "password")

        session._websocket_session.assert_awaited_once_with(parameters, "avatar", "password")

    def test_control_session_dispatches_valid_remote_changes_without_app(self):
        applied = Mock()
        status = Mock()
        dispatch = Mock(side_effect=lambda callback: callback())
        session = ControlSession(
            read_registration_state=Mock(),
            read_parameter_values=Mock(),
            report_ignored_parameters=Mock(),
            get_parameter_values=Mock(return_value={}),
            read_avatar_name=Mock(),
            apply_remote_parameter=applied,
            dispatch=dispatch,
            set_status=status,
            session_ready=Mock(),
            session_failed=Mock(),
            session_closed=Mock(),
        )
        parameter = Parameter("/avatar/parameters/Wave", "Wave", "bool")
        message = {
            "type": "parameter_changed", "path": parameter.path,
            "name": parameter.name, "parameter_type": parameter.type, "value": False,
        }

        self.assertEqual(
            session._handle_websocket_command(json.dumps(message), {parameter.path: parameter}),
            (parameter.path, False),
        )
        applied.assert_called_once_with(parameter, False)
        with self.assertLogs("osccontrol", level="WARNING"):
            self.assertIsNone(session._handle_websocket_command(
                json.dumps({**message, "path": "/avatar/parameters/Unknown"}),
                {parameter.path: parameter},
            ))
        applied.assert_called_once()
        status.assert_called_once()

        applied.side_effect = OSError("send failed")
        with self.assertLogs("osccontrol", level="ERROR"):
            self.assertIsNone(session._handle_websocket_command(
                json.dumps(message), {parameter.path: parameter}
            ))
        self.assertEqual(status.call_count, 2)
        self.assertIn("Failed to send OSC update", status.call_args.args[0])

    def test_osc_sender_reuses_clients_and_switches_destination(self):
        sender = OscSender()
        first = Mock()
        second = Mock()
        with patch("osc_services.SimpleUDPClient", side_effect=[first, second]) as create:
            sender.send("127.0.0.1", 9000, "/avatar/parameters/A", True)
            sender.send("127.0.0.1", 9000, "/avatar/parameters/B", False)
            sender.send("127.0.0.1", 9001, "/avatar/parameters/A", True)
            self.assertEqual(create.call_count, 2)
            first.close.assert_called_once_with()
            self.assertEqual(first.send_message.call_count, 2)
            second.send_message.assert_called_once_with("/avatar/parameters/A", True)
            sender.close()
            sender.close()
            second.close.assert_called_once_with()
            with self.assertRaises(RuntimeError):
                sender.send("127.0.0.1", 9001, "/avatar/parameters/A", True)

    def test_remote_parameter_is_sent_to_osc_and_updates_value_cache(self):
        received = []
        delivered = threading.Event()

        def on_parameter(address, value):
            received.append((address, value))
            delivered.set()

        listener = OscListener("127.0.0.1", 0, Mock(), on_parameter)
        sender = OscSender()
        listener.start()
        try:
            app = OscControlApp.__new__(OscControlApp)
            app.parameter_manager = ParameterManager()
            app.osc_sender = sender
            app.osc_send_host = "127.0.0.1"
            app.osc_send_port = listener.port

            app.control_session = app._create_control_session()
            parameter = Parameter("/avatar/parameters/Wave", "Wave", "bool")
            message = json.dumps({
                "type": "parameter_changed", "path": parameter.path,
                "name": parameter.name, "parameter_type": parameter.type, "value": False,
            })

            app.control_session._handle_websocket_command(message, {parameter.path: parameter})

            self.assertTrue(delivered.wait(2))
            self.assertEqual(received, [(parameter.path, False)])
            self.assertIs(app.parameter_manager.values[parameter.path], False)
        finally:
            sender.close()
            listener.close()

    def test_control_session_starts_with_clean_state_and_stops(self):
        started = threading.Event()
        received = []

        def run(parameters, avatar_id, password):
            received.append((parameters, avatar_id, password))
            started.set()
            session.stop_event.wait(5)

        app = OscControlApp.__new__(OscControlApp)

        app.parameter_manager = ParameterManager()
        session = app._create_control_session()
        session._run_session = run
        session.updates.put(("stale",))
        session.ready.set()
        session.stop_event.set()
        session.token = "old-token"
        parameters = [Parameter("/avatar/parameters/Wave", "Wave", "bool")]
        session.start(parameters, "avatar", "password")
        try:
            self.assertTrue(started.wait(2))
            self.assertEqual(received, [(parameters, "avatar", "password")])
            self.assertTrue(session.updates.empty())
            self.assertFalse(session.ready.is_set())
            self.assertFalse(session.stop_event.is_set())
            self.assertIsNone(session.token)
            with self.assertRaises(RuntimeError):
                session.start(parameters, "avatar")
            session.ready.set()
            session.stop()
            self.assertTrue(session.stop_event.is_set())
            self.assertFalse(session.ready.is_set())
        finally:
            session.stop()
            session.thread.join(5)
        self.assertFalse(session.thread.is_alive())

    def test_register_session_starts_control_session(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.auto_connect = True
        app.control_session = Mock()
        app.control_session.thread = None
        parameter = Parameter("/avatar/parameters/Wave", "Wave", "bool")
        app.parameter_manager.replace_parameters([parameter])
        app.parameter_manager._active_avatar = "avatar"
        app.avatar_name_var = Mock()
        app.avatar_name_var.get.return_value = "Avatar"
        app.supporter_key_var = Mock()
        app.supporter_key_var.get.return_value = "key"
        app.supporter_password_var = Mock()
        app.supporter_password_var.get.return_value = "password"
        app.register_button = Mock()
        app.share_link_var = Mock()
        app.copy_button = Mock()
        app.open_button = Mock()
        app.status_var = Mock()
        with (
            patch("osc_control_app.settings.set"),
            patch("osc_control_app.settings.save", return_value=True),
            patch("parameter_management.save_shared_parameters"),
        ):
            app.register_session()
        app.control_session.start.assert_called_once_with([parameter], "avatar", "password")
        self.assertFalse(app.auto_connect)

    def test_ui_construction_binds_app_callbacks(self):
        root = Mock()
        with (
            patch("osc_control_app.StringVar", return_value=MagicMock()),
            patch("osc_control_app.BooleanVar", return_value=MagicMock()),
            patch("osc_control_app.settings.get", side_effect=lambda key, default=None: default),
            patch("osc_control_app.APP_VERSION", "1.2.3"),
            patch("osc_control_app.ttk") as widgets,
            patch.object(OscControlApp, "_start_osc_listener") as listener,
            patch.object(OscQueryDiscovery, "start") as discovery,
        ):
            app = OscControlApp(root)

        buttons = {
            call.kwargs.get("text"): call.kwargs.get("command")
            for call in widgets.Button.call_args_list
        }
        self.assertEqual(buttons["Refresh parameters"], app.refresh_parameters)
        self.assertEqual(buttons["Connect and create share link"], app.register_session)
        root.title.assert_called_once_with("VRChat OSC Control 1.2.3")
        root.protocol.assert_called_once_with("WM_DELETE_WINDOW", app.close)
        listener.assert_called_once_with()
        discovery.assert_called_once_with()

    def test_osc_packet_reaches_shared_update_queue(self):
        parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager.replace_parameters([parameter])

        app.control_session.ready = threading.Event()
        app.control_session.ready.set()
        app.control_session.updates = queue.Queue()
        dispatcher = Dispatcher()
        dispatcher.set_default_handler(app._on_osc_parameter)
        message = OscMessageBuilder(address=parameter.path)
        message.add_arg(0.75)
        dispatcher.call_handlers_for_packet(message.build().dgram, ("127.0.0.1", 9001))
        self.assertEqual(app.parameter_manager.values[parameter.path], 0.75)
        self.assertEqual(
            app.control_session.updates.get_nowait(),
            ("update_parameter", parameter.path, 0.75),
        )

    def test_false_osc_value_is_queued_and_invalid_values_are_ignored(self):
        parameter = Parameter("/avatar/parameters/Wave", "Wave", "bool")
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.parameter_manager.replace_parameters([parameter])

        app.control_session.ready = threading.Event()
        app.control_session.ready.set()
        app.control_session.updates = queue.Queue()

        app._on_osc_parameter(parameter.path, False)
        self.assertEqual(app.control_session.updates.get_nowait(), ("update_parameter", parameter.path, False))
        with self.assertLogs("osccontrol", level="WARNING"):
            app._on_osc_parameter(parameter.path, "invalid")
        app._on_osc_parameter("/avatar/parameters/Unknown", True)
        self.assertIs(app.parameter_manager.values[parameter.path], False)
        self.assertTrue(app.control_session.updates.empty())

    def test_oscquery_updates_only_discovered_valid_values(self):
        manager = ParameterManager()
        manager.set_value("/avatar/parameters/Wave", True)
        manager.update_from_oscquery(
            [("/avatar/parameters/Wave", "bool"), ("/avatar/parameters/Speed", "float")],
            {
                "/avatar/parameters/Wave": "invalid",
                "/avatar/parameters/Speed": 1,
                "/avatar/parameters/Unknown": 2,
            },
        )
        self.assertEqual(
            manager.values,
            {"/avatar/parameters/Wave": True, "/avatar/parameters/Speed": 1.0},
        )

    def test_oscquery_advertisement_serves_bound_port(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.osc_listener = OscListener("127.0.0.1", 0, Mock(), Mock())
        zeroconf = Mock()
        app.osc_advertisement = OscQueryAdvertisement(app.osc_listener, Mock())
        app.status_var = Mock()
        app._start_osc_listener()
        try:
            app.osc_advertisement.register(zeroconf)
            self.assertEqual(zeroconf.register_service.call_count, 2)
            service = zeroconf.register_service.call_args_list[1].args[0]
            with urlopen(f"http://127.0.0.1:{service.port}/?HOST_INFO", timeout=2) as response:
                host_info = json.load(response)
            self.assertGreater(app.osc_listener.port, 0)
            self.assertEqual(host_info["OSC_PORT"], app.osc_listener.port)
            self.assertEqual(host_info["OSC_IP"], "127.0.0.1")

            parameter = Parameter("/avatar/parameters/Speed", "Speed", "float")
            app.parameter_manager.replace_parameters([parameter])
            app._update_oscquery_endpoints()
            with urlopen(f"http://127.0.0.1:{service.port}{parameter.path}", timeout=2) as response:
                self.assertEqual(json.load(response)["TYPE"], "f")
            app.parameter_manager.replace_parameters([])
            app._update_oscquery_endpoints()
            with self.assertRaises(HTTPError) as error:
                urlopen(f"http://127.0.0.1:{service.port}{parameter.path}", timeout=2)
            self.assertEqual(error.exception.code, 404)
        finally:
            app.osc_advertisement.close()
            app.osc_listener.close()
        self.assertEqual(zeroconf.unregister_service.call_count, 2)
        app.osc_advertisement.close()
        app.osc_advertisement.register(zeroconf)
        self.assertEqual(zeroconf.register_service.call_count, 2)

    def test_advertisement_reports_registration_failure_and_cleans_up(self):
        listener = OscListener("127.0.0.1", 0, Mock(), Mock())
        listener.start()
        status = Mock()
        advertisement = OscQueryAdvertisement(listener, status)
        zeroconf = Mock()
        zeroconf.register_service.side_effect = [OSError("registration failed"), None]
        try:
            with self.assertLogs("osccontrol", level="ERROR"):
                advertisement.register(zeroconf)
            status.assert_called_once_with(
                "OSC listener is active, but receiver advertising failed: registration failed"
            )
            self.assertEqual(zeroconf.register_service.call_count, 2)
        finally:
            advertisement.close()
            listener.close()
        zeroconf.unregister_service.assert_called_once()

    def test_query_refresh_reads_avatar_fallback_and_dispatches_results(self):
        callbacks = queue.Queue()
        on_parameters = Mock()
        on_error = Mock()
        client = OscQueryClient(callbacks.put, on_parameters, on_error)
        document = {
            "CONTENTS": {
                "Wave": {"FULL_PATH": "/avatar/parameters/Wave", "TYPE": "T", "VALUE": [False]},
            }
        }
        root_response = MagicMock()
        root_response.__enter__.return_value.read.return_value = json.dumps(document).encode()
        avatar_response = MagicMock()
        avatar_response.__enter__.return_value.read.return_value = b'{"VALUE":["avtr_current"]}'
        with patch("osc_services.urllib.request.urlopen", side_effect=[root_response, avatar_response]) as urlopen_mock:
            client.refresh("http://127.0.0.1:9001/")
            callbacks.get(timeout=2)()

        on_parameters.assert_called_once_with(
            [("/avatar/parameters/Wave", "bool")],
            {"/avatar/parameters/Wave": False},
            "avtr_current",
        )
        self.assertEqual(urlopen_mock.call_args_list[1].args[0].full_url,
                         "http://127.0.0.1:9001/avatar/change?VALUE")
        on_error.assert_not_called()
        client.close()

    def test_query_discards_queued_results_after_new_refresh_avatar_change_or_close(self):
        callbacks = queue.Queue()
        on_parameters = Mock()
        client = OscQueryClient(callbacks.put, on_parameters, Mock())
        client.read_document = Mock(side_effect=lambda url: {
            "FULL_PATH": "/avatar/change", "VALUE": [url]
        })

        client.refresh("old")
        old_callback = callbacks.get(timeout=2)
        client.refresh("new")
        new_callback = callbacks.get(timeout=2)
        old_callback()
        new_callback()
        on_parameters.assert_called_once_with([], {"/avatar/change": "new"}, "new")

        client.refresh("avatar-before-change")
        stale_callback = callbacks.get(timeout=2)
        client.invalidate()
        stale_callback()
        client.refresh("before-close")
        close_callback = callbacks.get(timeout=2)
        client.close()
        close_callback()
        self.assertEqual(on_parameters.call_count, 1)
        with self.assertRaises(RuntimeError):
            client.refresh("closed")

    def test_query_discards_response_finishing_after_newer_refresh(self):
        callbacks = queue.Queue()
        on_parameters = Mock()
        client = OscQueryClient(callbacks.put, on_parameters, Mock())
        old_started = threading.Event()
        release_old = threading.Event()
        workers = []
        real_thread = threading.Thread

        def thread_factory(*args, **kwargs):
            thread = real_thread(*args, **kwargs)
            workers.append(thread)
            return thread

        def read_document(url):
            if url == "old":
                old_started.set()
                if not release_old.wait(2):
                    raise TimeoutError("old query was not released")
            return {"FULL_PATH": "/avatar/change", "VALUE": [url]}

        client.read_document = read_document
        try:
            with patch("osc_services.threading.Thread", side_effect=thread_factory):
                client.refresh("old")
                self.assertTrue(old_started.wait(2))
                client.refresh("new")
                callbacks.get(timeout=2)()
                release_old.set()
                for worker in workers:
                    worker.join(2)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertTrue(callbacks.empty())
            on_parameters.assert_called_once_with([], {"/avatar/change": "new"}, "new")
        finally:
            release_old.set()
            client.close()

    def test_avatar_event_invalidates_query_before_ui_callback_runs(self):
        callbacks = queue.Queue()
        on_parameters = Mock()
        client = OscQueryClient(callbacks.put, on_parameters, Mock())
        client.read_document = Mock(return_value={
            "FULL_PATH": "/avatar/change", "VALUE": ["avtr_old"]
        })
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.parameter_manager._active_avatar = "avtr_old"
        app.osc_query = client
        app.root = Mock()
        try:
            client.refresh("http://localhost/")
            old_callback = callbacks.get(timeout=2)
            app._on_avatar_change("/avatar/change", "avtr_new")
            old_callback()
            on_parameters.assert_not_called()
            app.root.after.assert_called_once()
        finally:
            client.close()

    def test_query_dispatches_read_errors(self):
        callbacks = queue.Queue()
        on_parameters = Mock()
        on_error = Mock()
        client = OscQueryClient(callbacks.put, on_parameters, on_error)
        error = OSError("connection refused")
        client.read_document = Mock(side_effect=error)
        with self.assertLogs("osccontrol", level="ERROR"):
            client.refresh("http://localhost/")
            callbacks.get(timeout=2)()
        on_error.assert_called_once_with(error)
        on_parameters.assert_not_called()
        client.close()

    def test_discovery_dispatches_vrchat_connections_and_cleans_up(self):
        advertisement = Mock()
        dispatch = Mock()
        on_connection = Mock()
        on_status = Mock()
        discovery = OscQueryDiscovery(advertisement, dispatch, on_connection, on_status)
        zeroconf = Mock()
        info = Mock(server="vrchat.local.", port=9001, properties={})
        info.parsed_addresses.return_value = ["127.0.0.1"]
        zeroconf.get_service_info.return_value = info
        browser = Mock()
        with (
            patch("zeroconf.Zeroconf", return_value=zeroconf),
            patch("zeroconf.ServiceBrowser", return_value=browser) as create_browser,
        ):
            discovery._run()
        listener = create_browser.call_args.args[2]
        listener.add_service(zeroconf, "_oscjson._tcp.local.", "VRChat-Client-123._oscjson._tcp.local.")
        dispatch.call_args.args[0]()
        self.assertEqual(on_connection.call_args.args[0].url, "http://127.0.0.1:9001/")
        listener.update_service(zeroconf, "_oscjson._tcp.local.", "other._oscjson._tcp.local.")
        self.assertEqual(dispatch.call_count, 1)
        listener.update_service(zeroconf, "_oscjson._tcp.local.", "VRChat-Client-123._oscjson._tcp.local.")
        queued_callback = dispatch.call_args.args[0]
        discovery.close()
        queued_callback()
        on_connection.assert_called_once()
        on_status.assert_not_called()
        browser.cancel.assert_called_once_with()
        advertisement.close.assert_called_once_with()
        zeroconf.close.assert_called_once_with()

    def test_closing_during_discovery_cleans_up_unpublished_zeroconf(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.control_session.stop_event = threading.Event()
        app.osc_advertisement = Mock()
        app.osc_listener = Mock()
        app.osc_sender = Mock()
        app.osc_query = Mock()
        app.root = Mock()
        app.osc_discovery = OscQueryDiscovery(app.osc_advertisement, Mock(), Mock(), Mock())
        started = threading.Event()
        release = threading.Event()
        zeroconf = Mock()

        def create_zeroconf():
            started.set()
            if not release.wait(5):
                raise TimeoutError("test did not release Zeroconf creation")
            return zeroconf

        with (
            patch("zeroconf.Zeroconf", side_effect=create_zeroconf),
            patch("zeroconf.ServiceBrowser") as browser,
        ):
            worker = threading.Thread(target=app.osc_discovery._run)
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                app.close()
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        zeroconf.close.assert_called_once_with()
        browser.assert_not_called()
        app.osc_listener.close.assert_called_once_with()
        app.root.destroy.assert_called_once_with()

    def test_discovery_failure_cleans_up_unpublished_resources(self):
        advertisement = Mock()
        dispatch = Mock()
        discovery = OscQueryDiscovery(advertisement, dispatch, Mock(), Mock())
        zeroconf = Mock()
        with (
            patch("zeroconf.Zeroconf", return_value=zeroconf),
            patch("zeroconf.ServiceBrowser", side_effect=OSError("browser failed")),
            self.assertLogs("osccontrol", level="ERROR"),
        ):
            discovery._run()
        advertisement.register.assert_called_once_with(zeroconf)
        advertisement.close.assert_called_once_with()
        zeroconf.close.assert_called_once_with()
        dispatch.assert_called_once()

    def test_listener_routes_packets_and_closes(self):
        received = []
        avatar_received = threading.Event()
        parameter_received = threading.Event()

        def on_avatar(address, value):
            received.append((address, value))
            avatar_received.set()

        def on_parameter(address, value):
            received.append((address, value))
            parameter_received.set()

        listener = OscListener("127.0.0.1", 0, on_avatar, on_parameter)
        listener.start()
        try:
            self.assertGreater(listener.port, 0)
            self.assertEqual(listener.advertised_host, "127.0.0.1")
            with SimpleUDPClient("127.0.0.1", listener.port) as client:
                client.send_message("/avatar/change", "avtr_test")
                client.send_message("/avatar/parameters/Speed", 0.75)
            self.assertTrue(avatar_received.wait(2))
            self.assertTrue(parameter_received.wait(2))
            self.assertCountEqual(
                received,
                [("/avatar/change", "avtr_test"), ("/avatar/parameters/Speed", 0.75)],
            )
            with self.assertRaises(RuntimeError):
                listener.start()
        finally:
            listener.close()
        self.assertIsNone(listener.server)
        listener.close()

    def test_listener_start_failure_is_reported_by_app(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.status_var = Mock()
        app.osc_listener = OscListener("127.0.0.1", 0, Mock(), Mock())
        with patch("osc_services.ThreadingOSCUDPServer", side_effect=OSError("port unavailable")):
            app._start_osc_listener()
        self.assertIsNone(app.osc_listener.server)
        app.status_var.set.assert_called_once_with(
            "Could not listen for VRChat avatar changes: port unavailable"
        )


if __name__ == "__main__":
    unittest.main()
