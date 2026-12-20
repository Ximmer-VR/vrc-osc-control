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


class ParameterRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = OscControlApp.__new__(OscControlApp)
        self.app.parameter_manager = ParameterManager()
        self.app.control_session = self.app._create_control_session()
        self.app.control_session.stop_event = threading.Event()
        self.app.control_session.ready = threading.Event()
        self.app.control_session.updates = queue.Queue()

        self.app.root = Mock()
        self.app._session_ready = Mock()
        self.app._apply_remote_parameter = Mock()
        self.path = "/avatar/parameters/Speed"
        self.other = "/avatar/parameters/Other"
        self.parameters = {
            path: Parameter(path, path.rsplit("/", 1)[-1], "float")
            for path in (self.path, self.other)
        }
        self.sent = []
        self.first_sent = asyncio.Event()
        self.incoming = asyncio.Queue()
        self.last_update_times = {}
        self.websocket = AsyncMock()
        self.websocket.__aenter__.return_value = self.websocket

        async def send(raw):
            message = json.loads(raw)
            if message["type"] != "register":
                self.sent.append((asyncio.get_running_loop().time(), message))
                if message["type"] == "update_parameter":
                    self.first_sent.set()

        async def recv():
            if self.websocket.recv.await_count == 1:
                return json.dumps({
                    "type": "registered",
                    "token": "token",
                    "resume_token": "resume",
                })
            return await self.incoming.get()

        self.websocket.send.side_effect = send
        self.websocket.recv.side_effect = recv
        self.connect = patch("control_session._connect_control_websocket", new_callable=AsyncMock)
        self.connect.start().return_value = self.websocket
        self.addCleanup(self.connect.stop)
        settings = patch("control_session.settings.get", side_effect=lambda key, default=None: default)
        settings.start()
        self.addCleanup(settings.stop)
        self.task = asyncio.create_task(self.app.control_session._run_websocket_connection(
            self.parameters.copy(),
            {self.path: 9.0, self.other: 9.0},
            {self.path: 0.0, self.other: 0.0},
            ["Avatar"],
            [],
            {"token": None, "resume_token": None},
            last_update_times=self.last_update_times,
        ))

    async def asyncTearDown(self):
        self.app.control_session.stop_event.set()
        await asyncio.wait_for(self.task, 1)

    def update(self, path, value):
        self.app.control_session.updates.put(("update_parameter", path, value))

    async def test_coalesces_updates_at_fixed_boundaries_per_parameter(self):
        self.update(self.path, 1.0)
        self.update(self.other, 5.0)
        await asyncio.wait_for(self.first_sent.wait(), 1)
        for value in range(2, 14):
            await asyncio.sleep(0.02)
            self.update(self.path, float(value))
        await asyncio.sleep(0.25)

        updates = [(when, msg) for when, msg in self.sent if msg["type"] == "update_parameter"]
        speed = [(when, msg["value"]) for when, msg in updates if msg["path"] == self.path]
        other = [(when, msg["value"]) for when, msg in updates if msg["path"] == self.other]
        self.assertEqual(other[0][1], 5.0)
        self.assertLess(other[0][0] - speed[0][0], 0.08)
        self.assertEqual(speed[0][1], 1.0)
        self.assertEqual(speed[-1][1], 13.0)
        self.assertGreaterEqual(len(speed), 3)
        for first, second in zip(speed, speed[1:]):
            self.assertGreaterEqual(second[0] - first[0], 0.1)
        self.assertLess(speed[1][0] - speed[0][0], 0.18)
        self.assertLess(len(speed), 13)

    async def test_removal_discards_pending_update(self):
        self.update(self.path, 1.0)
        await asyncio.wait_for(self.first_sent.wait(), 1)
        self.update(self.path, 2.0)
        self.app.control_session.updates.put(("remove_parameters", [self.path]))
        await asyncio.sleep(0.3)
        updates = [msg["value"] for _, msg in self.sent if msg["type"] == "update_parameter"]
        self.assertEqual(updates, [1.0])

    async def test_replacement_discards_pending_update_for_same_path(self):
        self.app._read_parameter_values = Mock(return_value={self.path: 3.0})
        self.app._report_ignored_parameters = Mock()
        self.update(self.path, 1.0)
        await asyncio.wait_for(self.first_sent.wait(), 1)
        self.update(self.path, 2.0)
        self.app.control_session.updates.put((
            "replace_parameters", "new-avatar", [self.parameters[self.path]], "New"
        ))
        await asyncio.sleep(0.3)
        updates = [msg["value"] for _, msg in self.sent if msg["type"] == "update_parameter"]
        self.assertEqual(updates, [1.0])

    async def test_unchanged_and_reverted_values_are_not_sent(self):
        self.update(self.path, 0.0)
        await asyncio.sleep(0.15)
        self.assertEqual(self.sent, [])
        self.update(self.path, 1.0)
        await asyncio.wait_for(self.first_sent.wait(), 1)
        self.update(self.path, 2.0)
        self.update(self.path, 1.0)
        await asyncio.sleep(0.3)
        updates = [msg["value"] for _, msg in self.sent if msg["type"] == "update_parameter"]
        self.assertEqual(updates, [1.0])

    async def test_remote_change_updates_the_known_server_value(self):
        self.update(self.path, 1.0)
        await asyncio.wait_for(self.first_sent.wait(), 1)
        await self.incoming.put(json.dumps({
            "type": "parameter_changed",
            "path": self.path,
            "name": "Speed",
            "parameter_type": "float",
            "value": 2.0,
        }))
        await asyncio.sleep(0.05)
        self.update(self.path, 2.0)
        await asyncio.sleep(0.15)
        self.update(self.path, 1.0)
        await asyncio.sleep(0.2)
        updates = [msg["value"] for _, msg in self.sent if msg["type"] == "update_parameter"]
        self.assertEqual(updates, [1.0, 1.0])

    async def test_previous_connection_send_time_is_respected(self):
        previous_send = asyncio.get_running_loop().time()
        self.last_update_times[self.path] = previous_send
        self.update(self.path, 1.0)
        await asyncio.wait_for(self.first_sent.wait(), 1)
        self.assertGreaterEqual(self.sent[0][0] - previous_send, 0.1)


if __name__ == "__main__":
    unittest.main()
