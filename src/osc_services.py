# Copyright (c) 2026 Ximmer's Creations <ximmer@ximmer.dev>.
# Licensed under the source-available proprietary terms in LICENSE.
# Personal noncommercial use and private modifications only; see LICENSE.

import ipaddress
import json
import logging
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from pythonosc.dispatcher import Dispatcher
from pythonosc.osc_server import ThreadingOSCUDPServer
from pythonosc.udp_client import SimpleUDPClient

from osc_core import (
    build_oscquery_connection, build_oscquery_host_info, build_oscquery_tree,
    extract_oscquery_values, flatten_oscquery_parameters, query_oscquery_value,
)

if TYPE_CHECKING:
    from osc_control_app import OscControlApp

OSCQUERY_SERVICE_TYPE = "_oscjson._tcp.local."
OSC_SERVICE_TYPE = "_osc._udp.local."
OSC_SERVICE_NAME = "VRChat OSC Control"
logger = logging.getLogger("osccontrol")


class OscSender:
    def __init__(self):
        self._lock = threading.Lock()
        self._client = None
        self._destination = None
        self._closed = False

    def send(self, host, port, path, value):
        with self._lock:
            if self._closed:
                raise RuntimeError("OSC sender is closed")
            destination = (host, port)
            if self._client is None or destination != self._destination:
                client = SimpleUDPClient(host, port)
                if self._client is not None:
                    self._client.close()
                self._client = client
                self._destination = destination
            self._client.send_message(path, value)

    def close(self):
        with self._lock:
            self._closed = True
            if self._client is not None:
                self._client.close()
                self._client = None


class OscListener:
    def __init__(self, host, port, on_avatar_change, on_parameter):
        self.host = host
        self.port = port
        self.on_avatar_change = on_avatar_change
        self.on_parameter = on_parameter
        self.server: ThreadingOSCUDPServer | None = None
        self.advertised_host: str | None = None

    def start(self):
        if self.server is not None:
            raise RuntimeError("OSC listener is already running")
        logger.info("Starting VRChat OSC listener on %s:%s", self.host, self.port)
        dispatcher = Dispatcher()
        dispatcher.map("/avatar/change", self.on_avatar_change)
        dispatcher.set_default_handler(self.on_parameter)
        server = ThreadingOSCUDPServer((self.host, self.port), dispatcher)
        try:
            advertised_host = _get_osc_advertised_host(server.server_address[0])
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
        except Exception:
            server.server_close()
            raise
        self.server = server
        self.port = server.server_address[1]
        self.advertised_host = advertised_host
        logger.info("VRChat OSC listener started on %s:%s", self.advertised_host, self.port)

    def close(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


def _get_osc_advertised_host(bound_host):
    try:
        address = ipaddress.ip_address(bound_host)
    except ValueError:
        address = ipaddress.ip_address(socket.gethostbyname(bound_host))
    if not address.is_unspecified:
        return str(address)
    try:
        results = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        logger.warning("Could not resolve local network addresses for OSC advertisement")
        results = ()
    for result in results:
        candidate = ipaddress.ip_address(result[4][0])
        if not candidate.is_loopback and not candidate.is_unspecified:
            return str(candidate)
    return "127.0.0.1"


class OscQueryAdvertisement:
    def __init__(self, listener, on_status):
        self.listener = listener
        self.on_status = on_status
        self.endpoints_lock = threading.Lock()
        self.endpoints = (("/avatar/change", "string"),)
        self.http_server: ThreadingHTTPServer | None = None
        self.service_infos = []
        self.zeroconf = None
        self._lifecycle_lock = threading.Lock()
        self._closed = False

    def update_endpoints(self, parameters):
        endpoints = [("/avatar/change", "string")]
        endpoints.extend((parameter.path, parameter.type) for parameter in parameters)
        with self.endpoints_lock:
            self.endpoints = tuple(endpoints)

    def _start_http_server(self):
        advertisement = self

        class OSCQueryRequestHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                request = urlsplit(self.path)
                if "HOST_INFO" in request.query.split("&"):
                    response = build_oscquery_host_info(
                        OSC_SERVICE_NAME,
                        advertisement.listener.advertised_host,
                        advertisement.listener.port,
                    )
                else:
                    with advertisement.endpoints_lock:
                        endpoints = advertisement.endpoints
                    response = build_oscquery_tree(endpoints)
                    node = response
                    request_path = unquote(request.path)
                    if request_path != "/":
                        for part in request_path.strip("/").split("/"):
                            node = node.get("CONTENTS", {}).get(part)
                            if node is None:
                                self.send_error(404, "OSC path not found")
                                return
                        response = node
                body = json.dumps(response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format_string, *args):
                logger.debug("OSCQuery HTTP request: " + format_string, *args)

        server = ThreadingHTTPServer((self.listener.host, 0), OSCQueryRequestHandler)
        server.daemon_threads = True
        try:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        except Exception:
            server.server_close()
            raise
        self.http_server = server

    def register(self, zeroconf):
        from zeroconf import ServiceInfo

        errors = []
        with self._lifecycle_lock:
            if self._closed or self.listener.server is None:
                return
            if self.zeroconf is not None:
                raise RuntimeError("OSC services are already registered")
            self.zeroconf = zeroconf
            host = self.listener.advertised_host
            ip_address = ipaddress.ip_address(host).packed
            server_name = f"osc-control-{os.getpid()}.local."
            osc_service = ServiceInfo(
                OSC_SERVICE_TYPE,
                f"{OSC_SERVICE_NAME}.{OSC_SERVICE_TYPE}",
                addresses=[ip_address],
                port=self.listener.port,
                server=server_name,
            )
            try:
                zeroconf.register_service(osc_service, allow_name_change=True)
                self.service_infos.append(osc_service)
                logger.info("Advertised OSC receiver on %s:%s", host, self.listener.port)
            except Exception as error:
                logger.exception("Could not advertise the OSC UDP receiver")
                errors.append(f"OSC listener is active, but receiver advertising failed: {error}")

            try:
                self._start_http_server()
                oscquery_service = ServiceInfo(
                    OSCQUERY_SERVICE_TYPE,
                    f"{OSC_SERVICE_NAME}.{OSCQUERY_SERVICE_TYPE}",
                    addresses=[ip_address],
                    port=self.http_server.server_port,
                    server=server_name,
                )
                zeroconf.register_service(oscquery_service, allow_name_change=True)
                self.service_infos.append(oscquery_service)
                logger.info("Advertised OSCQuery service on %s:%s", host, self.http_server.server_port)
            except Exception as error:
                logger.exception("Could not advertise the OSCQuery HTTP service")
                errors.append(f"OSC listener is active, but OSCQuery advertising failed: {error}")
        for error in errors:
            self.on_status(error)

    def close(self):
        with self._lifecycle_lock:
            self._closed = True
            if self.zeroconf is not None:
                for service_info in self.service_infos:
                    try:
                        self.zeroconf.unregister_service(service_info)
                    except Exception:
                        logger.exception("Could not withdraw OSC service advertisement %s", service_info.name)
                self.service_infos.clear()
            if self.http_server is not None:
                self.http_server.shutdown()
                self.http_server.server_close()
                self.http_server = None
