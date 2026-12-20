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
from parameter_management import ParameterManager
import websockets.exceptions  # noqa: F401


class ReconnectPacketTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_packet_resumes_session_before_server_closes(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.osc_send_host = "127.0.0.1"
        app.osc_send_port = 9000
        app.control_session.stop_event = threading.Event()
        app.control_session.ready = threading.Event()
        app.control_session.updates = queue.Queue()

        app.root = Mock()
        app.status_var = Mock()
        app.control_session.token = None
        app._read_registration_state = Mock(return_value=("avatar-id", {}))
        app._read_parameter_values = Mock(return_value={})
        app._report_ignored_parameters = Mock()
        app._session_ready = Mock()
        app._session_closed = Mock()
        app._session_failed = Mock()

        acknowledgements = [
            json.dumps({
                "type": "registered",
                "token": "session-token",
                "resume_token": "resume-credential",
            }),
            json.dumps({
                "type": "registered",
                "token": "session-token",
                "resume_token": "new-resume-credential",
            }),
        ]
        first = AsyncMock()
        second = AsyncMock()
        first.__aenter__.return_value = first
        second.__aenter__.return_value = second
        first_messages = iter([
            acknowledgements[0],
            json.dumps({"type": "reconnect", "reason": "instance_draining"}),
        ])
        second_messages = iter([acknowledgements[1]])

        async def receive(messages):
            try:
                return next(messages)
            except StopIteration:
                app.control_session.stop_event.set()
                raise asyncio.TimeoutError

        async def receive_first():
            return await receive(first_messages)

        async def receive_second():
            return await receive(second_messages)

        first.recv.side_effect = receive_first
        second.recv.side_effect = receive_second

        with (
            patch.object(app.parameter_manager, "load_avatar_name", return_value="Avatar"),
            patch(
                "control_session.settings.get",
                side_effect=lambda key, default=None: (
                    0 if key == "connection_retry_delay" else default
                ),
            ),
            patch(
                "control_session._connect_control_websocket",
                new_callable=AsyncMock,
                side_effect=[first, second],
            ) as connect,
        ):
            await asyncio.wait_for(
                app.control_session._websocket_session([], "fallback-avatar"), timeout=3
            )

        self.assertEqual(connect.await_count, 2)
        initial = json.loads(first.send.await_args_list[0].args[0])
        resumed = json.loads(second.send.await_args_list[0].args[0])
        self.assertEqual(initial["avatar_name"], "Avatar")
        self.assertNotIn("token", initial)
        self.assertNotIn("resume_token", initial)
        self.assertEqual(resumed["token"], "session-token")
        self.assertEqual(resumed["resume_token"], "resume-credential")
        first.__aexit__.assert_awaited_once()
        app._session_failed.assert_not_called()

    async def test_registration_failure_is_dispatched_before_session_closes(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.osc_send_host = "127.0.0.1"
        app.osc_send_port = 9000
        app.root = Mock()
        error = ValueError("registration failed")
        app._read_registration_state = Mock(side_effect=error)
        app._session_failed = Mock()
        app._session_closed = Mock()
        app.control_session.ready.set()
        app.control_session.token = "old-token"

        await app.control_session._websocket_session([], "avatar")

        self.assertFalse(app.control_session.ready.is_set())
        self.assertIsNone(app.control_session.token)
        self.assertEqual(app.root.after.call_count, 2)
        app._session_failed.assert_not_called()
        app._session_closed.assert_not_called()
        for scheduled in app.root.after.call_args_list:
            self.assertEqual(scheduled.args[0], 0)
            scheduled.args[1]()
        app._session_failed.assert_called_once_with(error)
        app._session_closed.assert_called_once_with()

    async def test_draining_registration_error_retries_with_backoff(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        app.osc_send_host = "127.0.0.1"
        app.osc_send_port = 9000
        app.control_session.stop_event = threading.Event()
        app.control_session.ready = threading.Event()
        app.control_session.updates = queue.Queue()

        app.root = Mock()
        app.status_var = Mock()
        app.control_session.token = None
        app._read_registration_state = Mock(return_value=("avatar-id", {}))
        app._read_parameter_values = Mock(return_value={})
        app._report_ignored_parameters = Mock()
        app._session_ready = Mock()
        app._session_closed = Mock()
        app._session_failed = Mock()

        draining = json.dumps({
            "type": "error",
            "message": "This instance is draining; reconnect to another instance.",
        })
        ok = json.dumps({
            "type": "registered",
            "token": "session-token",
            "resume_token": "resume-credential",
        })
        connections = []
        for reply in (draining, draining, draining, ok):
            connection = AsyncMock()
            connection.__aenter__.return_value = connection
            connection.recv.side_effect = [reply]
            connections.append(connection)

        async def receive_ok():
            if connections[3].recv.await_count > 1:
                app.control_session.stop_event.set()
                raise asyncio.TimeoutError
            return ok

        connections[3].recv.side_effect = receive_ok
        delays = []
        real_to_thread = asyncio.to_thread

        async def to_thread(function, *args):
            if function == app.control_session.stop_event.wait:
                delays.append(args[0])
                return False
            return await real_to_thread(function, *args)

        with (
            patch.object(app.parameter_manager, "load_avatar_name", return_value="Avatar"),
            patch(
                "control_session.settings.get",
                side_effect=lambda key, default=None: (
                    1 if key == "connection_retry_delay" else default
                ),
            ),
            patch(
                "control_session._connect_control_websocket",
                new_callable=AsyncMock,
                side_effect=connections,
            ) as connect,
            patch("control_session.asyncio.to_thread", new=to_thread),
        ):
            await asyncio.wait_for(
                app.control_session._websocket_session([], "fallback-avatar"), timeout=3
            )

        self.assertEqual(connect.await_count, 4)
        self.assertEqual(delays, [1, 2, 4])
        app._session_failed.assert_not_called()

    def test_reconnect_does_not_depend_on_reason(self):
        app = OscControlApp.__new__(OscControlApp)
        app.parameter_manager = ParameterManager()
        app.control_session = app._create_control_session()
        for message in (
            {"type": "reconnect"},
            {"type": "reconnect", "reason": "another_reason"},
        ):
            with self.subTest(message=message):
                self.assertTrue(app.control_session._handle_websocket_command(json.dumps(message), {}))
        self.assertIsNone(
            app.control_session._handle_websocket_command(
                json.dumps({"type": "avatar_name_updated"}), {}
            )
        )


if __name__ == "__main__":
    unittest.main()
