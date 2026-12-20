# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import asyncio
import json
import logging
import queue
import threading
from collections.abc import Callable
from settings import settings
from app_config import SHARED_PARAMETERS_FILE
from osc_core import (
    InstanceDraining, Parameter, build_add_parameters,
    build_clear_parameters, build_parameter_update, build_registration_payload,
    build_remove_parameters, build_set_avatar_name, load_avatar_name,
    parse_parameter_changed, registration_resume_token_from_acknowledgement,
    registration_token_from_acknowledgement, registration_url_from_acknowledgement,
)

DEFAULT_API_WS_URL = "wss://osccontrol.app/ws"
DEFAULT_API_WS_RETRIES = 3
DEFAULT_API_WS_RETRY_DELAY_SECONDS = 1
DEFAULT_API_WS_MAX_RETRY_DELAY_SECONDS = 30
PARAMETER_UPDATE_INTERVAL_SECONDS = 0.1
logger = logging.getLogger("osccontrol")


class ControlSession:
    def __init__(
        self, *,
        read_registration_state: Callable[[list[Parameter], str], tuple[str, dict[str, object]]],
        read_parameter_values: Callable[[list[Parameter], str | None, bool], dict[str, object]],
        report_ignored_parameters, get_parameter_values, apply_remote_parameter,
        dispatch, set_status, session_ready, session_failed, session_closed,
    ):
        self._read_registration_state = read_registration_state
        self._read_parameter_values = read_parameter_values
        self._report_ignored_parameters = report_ignored_parameters
        self._get_parameter_values = get_parameter_values
        self._apply_remote_parameter = apply_remote_parameter
        self._dispatch = dispatch
        self._set_status = set_status
        self._session_ready = session_ready
        self._session_failed = session_failed
        self._session_closed = session_closed
        self.updates = queue.Queue()
        self.ready = threading.Event()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.token: str | None = None

    def start(self, parameters, avatar_id, supporter_password=None):
        if self.thread and self.thread.is_alive():
            raise RuntimeError("A control session is already running")
        self.ready.clear()
        while True:
            try:
                self.updates.get_nowait()
            except queue.Empty:
                break
        self.stop_event.clear()
        self.token = None
        self.thread = threading.Thread(
            target=self._run_session,
            args=(parameters, avatar_id, supporter_password),
            daemon=True,
        )
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.ready.clear()

    def queue_current_parameter_updates(self, parameters, initial_values, parameter_values):
        for parameter in parameters:
            current_value = parameter_values.get(parameter.path)
            if current_value is not None and current_value != initial_values[parameter.path]:
                self.updates.put(("update_parameter", parameter.path, current_value))

    def _run_session(self, parameters, avatar_id, supporter_password=None):
        asyncio.run(self._websocket_session(parameters, avatar_id, supporter_password))

    async def _websocket_session(self, parameters, fallback_avatar_id, supporter_password=None):
        try:
            import websockets

            avatar_id, values = await asyncio.to_thread(self._read_registration_state, parameters, fallback_avatar_id)
            ignored_parameters = [parameter for parameter in parameters if parameter.path not in values]
            self._report_ignored_parameters(ignored_parameters, avatar_id)
            parameters = [parameter for parameter in parameters if parameter.path in values]
            avatar_name = load_avatar_name(SHARED_PARAMETERS_FILE, avatar_id)
            logger.info("Registering %s parameters for avatar %s", len(parameters), avatar_id)
            active_parameters = {
                parameter.path: parameter for parameter in parameters
            }
            active_values = dict(values)
            active_avatar_name = [avatar_name]
            resume_credentials: dict[str, str | None] = {"token": None, "resume_token": None}
            last_update_times = {}
            reconnecting = False
            session_established = False
            retry_delay = settings.get(
                "connection_retry_delay", DEFAULT_API_WS_RETRY_DELAY_SECONDS
            )
            retry_number = 0
            while not self.stop_event.is_set():
                try:
                    connection_values = dict(active_values)
                    if reconnecting:
                        connection_values.update(
                            await asyncio.to_thread(
                                self._read_parameter_values,
                                list(active_parameters.values()),
                                None,
                                False,
                            )
                        )
                    reconnect_requested = await self._run_websocket_connection(
                        active_parameters,
                        active_values,
                        connection_values,
                        active_avatar_name,
                        ignored_parameters,
                        resume_credentials,
                        supporter_password,
                        last_update_times,
                    )
                    if not reconnect_requested:
                        break
                    retry_cause = "server requested reconnect"
                except websockets.exceptions.InvalidStatus as error:
                    if error.response.status_code != 503 or (
                        not session_established and self.token is None
                    ):
                        raise
                    retry_cause = "HTTP 503"
                except (
                    websockets.exceptions.ConnectionClosed,
                    OSError,
                ) as error:
                    if not session_established and self.token is None:
                        raise
                    retry_cause = str(error) or type(error).__name__
                except InstanceDraining as error:
                    retry_cause = str(error)

                if self.stop_event.is_set():
                    break
                if self.token is not None:
                    session_established = True
                    resume_credentials["token"] = self.token
                    retry_number = 0
                self.token = None
                reconnecting = True
                retry_number += 1
                delay = min(
                    retry_delay * (2 ** min(retry_number - 1, 10)),
                    DEFAULT_API_WS_MAX_RETRY_DELAY_SECONDS,
                )
                logger.warning("Control websocket closed (%s); reconnecting in %s seconds (attempt %s)", retry_cause, delay, retry_number)
                self._dispatch(
                    lambda delay=delay: self._set_status(
                        f"Control websocket disconnected. Reconnecting in {delay:g} seconds..."
                    )
                )
                await asyncio.to_thread(self.stop_event.wait, delay)
        except Exception as error:
            logger.exception("Websocket session failed")
            if not self.stop_event.is_set():
                self._dispatch(lambda error=error: self._session_failed(error))
        finally:
            self.ready.clear()
            self.token = None
            logger.info("Websocket session closed")
            self._dispatch(self._session_closed)

    async def _run_websocket_connection(
        self,
        active_parameters,
        active_values,
        values,
        active_avatar_name,
        ignored_parameters,
        resume_credentials,
        supporter_password=None,
        last_update_times=None,
    ):
        if last_update_times is None:
            last_update_times = {}
        logger.info("Connecting to control websocket")
        websocket_connection = await _connect_control_websocket(settings.get("api_websocket_url", DEFAULT_API_WS_URL))
        async with websocket_connection as websocket:
            payload = build_registration_payload(
                active_avatar_name[0],
                list(active_parameters.values()),
                values,
                supporter_key=settings.get("supporter_key"),
                password=supporter_password,
                token=resume_credentials["token"],
                resume_token=resume_credentials["resume_token"],
            )
            logger.debug("Sending registration message for %s parameters", len(payload["parameters"]))
            await websocket.send(json.dumps(payload))
            raw_ack = await asyncio.wait_for(websocket.recv(), timeout=10)
            acknowledgement = json.loads(raw_ack)
            token = registration_token_from_acknowledgement(acknowledgement)
            resume_token = registration_resume_token_from_acknowledgement(acknowledgement)
            link = registration_url_from_acknowledgement(acknowledgement)
            logger.debug(
                "Received acknowledgement: %s",
                {
                    key: value
                    for key, value in acknowledgement.items()
                    if key != "resume_token"
                },
            )
            resume_credentials["token"] = token
            resume_credentials["resume_token"] = resume_token
            self.token = token
            logger.info("Control session registered successfully")
            active_values.clear()
            active_values.update(values)
            self.ready.set()
            self.queue_current_parameter_updates(
                list(active_parameters.values()), values, self._get_parameter_values()
            )
            self._dispatch(lambda: self._session_ready(link, ignored_parameters))

            loop = asyncio.get_running_loop()
            pending_updates = {}
            queued_events = 0
            async def send_due_updates():
                for path, value in list(pending_updates.items()):
                    next_update = (last_update_times.get(path, float("-inf")) + PARAMETER_UPDATE_INTERVAL_SECONDS)
                    if loop.time() < next_update:
                        continue
                    logger.debug("Sending update_parameter for path=%r", path)
                    await websocket.send(json.dumps(build_parameter_update(token, path, value)))
                    last_update_times[path] = loop.time()
                    active_values[path] = value
                    del pending_updates[path]

            while not self.stop_event.is_set():
                try:
                    event = self.updates.get_nowait()
                except queue.Empty:
                    queued_events = 0
                    await send_due_updates()
                    timeout = PARAMETER_UPDATE_INTERVAL_SECONDS
                    if pending_updates:
                        next_update = min(
                            last_update_times[path] + PARAMETER_UPDATE_INTERVAL_SECONDS
                            for path in pending_updates
                        )
                        timeout = max(0, min(timeout, next_update - loop.time()))
                    try:
                        message = await asyncio.wait_for(websocket.recv(), timeout=timeout)
                    except asyncio.TimeoutError:
                        continue
                    command = self._handle_websocket_command(message, active_parameters)
                    if command is True:
                        return True
                    if isinstance(command, tuple):
                        path, value = command
                        active_values[path] = value
                        pending_updates.pop(path, None)
                else:
                    queued_events += 1
                    event_type = event[0]

                    match event_type:
                        case "update_parameter":
                            _, path, value = event
                            if path in active_parameters:
                                if value == active_values.get(path):
                                    pending_updates.pop(path, None)
                                else:
                                    pending_updates[path] = value

                        case "add_parameters":
                            add_parameters = event[1]
                            avatar_id = event[2]
                            try:
                                add_values = await asyncio.to_thread(self._read_parameter_values, add_parameters, avatar_id)
                                ignored_parameters = [
                                    parameter
                                    for parameter in add_parameters
                                    if parameter.path not in add_values
                                ]
                                self._report_ignored_parameters(ignored_parameters, avatar_id)
                                add_parameters = [
                                    parameter
                                    for parameter in add_parameters
                                    if parameter.path in add_values
                                ]
                                if not add_parameters:
                                    continue
                                await websocket.send(json.dumps(build_add_parameters(token, add_parameters, add_values)))
                            except (OSError, RuntimeError, ValueError, TypeError) as error:
                                logger.exception("Could not add parameters to active API session")
                                self._dispatch(
                                    lambda error=error: self._set_status(
                                        f"Could not add parameter to active session: {error}"
                                    ),
                                )
                                continue
                            active_parameters.update(
                                {parameter.path: parameter for parameter in add_parameters}
                            )
                            active_values.update(add_values)
                            self.queue_current_parameter_updates(
                                add_parameters, add_values, self._get_parameter_values()
                            )
                            logger.info(
                                "Added %s parameters to active API session", len(add_parameters)
                            )

                        case "remove_parameters":
                            paths = event[1]
                            await websocket.send(json.dumps(build_remove_parameters(token, paths)))
                            for path in paths:
                                active_parameters.pop(path, None)
                                active_values.pop(path, None)
                                pending_updates.pop(path, None)
                            logger.info("Removed %s parameters from active API session", len(paths))

                        case "set_avatar_name":
                            active_avatar_name[0] = event[1]
                            await websocket.send(json.dumps(build_set_avatar_name(event[1])))
                            logger.info("Updated active avatar name")

                        case "replace_parameters":
                            _, avatar_id, replacement_parameters, avatar_name = event
                            active_avatar_name[0] = avatar_name
                            await websocket.send(json.dumps(build_clear_parameters(token)))
                            await websocket.send(json.dumps(build_set_avatar_name(avatar_name)))
                            active_parameters.clear()
                            active_values.clear()
                            pending_updates.clear()
                            if replacement_parameters:
                                try:
                                    replacement_values = await asyncio.to_thread(
                                        self._read_parameter_values, replacement_parameters, avatar_id
                                    )
                                    ignored_parameters = [
                                        parameter
                                        for parameter in replacement_parameters
                                        if parameter.path not in replacement_values
                                    ]
                                    self._report_ignored_parameters(
                                        ignored_parameters, avatar_id
                                    )
                                    replacement_parameters = [
                                        parameter
                                        for parameter in replacement_parameters
                                        if parameter.path in replacement_values
                                    ]
                                    if replacement_parameters:
                                        await websocket.send(json.dumps(build_add_parameters(token, replacement_parameters, replacement_values)))
                                except (OSError, RuntimeError, ValueError, TypeError) as error:
                                    logger.exception("Could not load saved parameters into the active API session")
                                    self._dispatch(
                                        lambda error=error: self._set_status(
                                            f"Could not sync avatar parameters: {error}"
                                        ),
                                    )
                                    continue
                                active_parameters.update(
                                    {
                                        parameter.path: parameter
                                        for parameter in replacement_parameters
                                    }
                                )
                                active_values.update(replacement_values)
                                self.queue_current_parameter_updates(
                                    replacement_parameters, replacement_values, self._get_parameter_values()
                                )
                            logger.info("Replaced API parameter set for avatar %s with %s parameters", avatar_id, len(replacement_parameters))

                    if queued_events >= 256 or self.updates.empty():
                        await send_due_updates()
                        queued_events = 0


    def _handle_websocket_command(self, raw_message, registered_parameters):
        try:
            message = json.loads(raw_message)

            if not isinstance(message, dict):
                logger.debug("Received non-dict message from API")
                return

            command_type = message.get("type")

            match command_type:
                case "reconnect":
                    logger.info("Server requested reconnect: reason=%r", message.get("reason"))
                    return True

                case "avatar_name_updated":
                    logger.debug("Received avatar name update from API. name=%r" % message.get("name"))
                    return

                case "parameters_cleared":
                    logger.debug("Received parameters cleared update from API. count:%d" % message.get("count"))
                    return

                case "parameters_added":
                    logger.debug("Received parameters added update from API. count:%d" % message.get("count"))
                    return

                case "parameters_removed":
                    logger.debug("Received parameters removed update from API. count:%d" % message.get("count"))
                    return

                case "parameter_changed":
                    parameter, value = parse_parameter_changed(message, registered_parameters)
                    try:
                        self._apply_remote_parameter(parameter, value)
                    except Exception:
                        logger.exception("Failed to send OSC control for parameter %r", parameter.name)
                        self._dispatch(lambda name=parameter.name: self._set_status(f"Failed to send OSC update for {name}. See the log for details."))
                        return
                    logger.debug("Applied remote parameter change name=%r path=%r type=%s", parameter.name, parameter.path, parameter.type)
                    return parameter.path, value

                case _:
                    logger.debug("Received unknown command type from API: %r message: %r", command_type, raw_message)
                    return

        except (json.JSONDecodeError, ValueError, TypeError) as error:
            logger.warning("Ignored invalid parameter_changed message: %s [raw_message=%s]", error, raw_message)
            self._dispatch(lambda error=error: self._set_status(f"Ignored invalid parameter update: {error}"))


async def _connect_control_websocket(url):
    import websockets

    retries = settings.get("connection_retries", DEFAULT_API_WS_RETRIES)
    retry_delay = settings.get("connection_retry_delay", DEFAULT_API_WS_RETRY_DELAY_SECONDS)

    retries_remaining = retries
    while True:
        try:
            return await websockets.connect(url, open_timeout=10)
        except (
            websockets.exceptions.InvalidStatus,
            websockets.exceptions.ConnectionClosedError,
        ) as error:
            if isinstance(error, websockets.exceptions.InvalidStatus):
                retry_reason = error.response.status_code == 503
                retry_cause = "HTTP 503"
            else:
                close = error.rcvd
                retry_reason = (
                    close is not None
                    and close.code == 1013
                    and close.reason == "instance draining"
                )
                retry_cause = "1013 instance draining"
            if not retry_reason or retries_remaining == 0:
                raise
            retries_remaining -= 1
            retry_number = retries - retries_remaining
            logger.warning(
                "Control websocket connection received %s; retrying (%s/%s)",
                retry_cause,
                retry_number,
                retries,
            )
            await asyncio.sleep(retry_delay)
