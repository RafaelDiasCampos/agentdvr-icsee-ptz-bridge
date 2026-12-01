"""Route Dahua/Amcrest PTZ requests to DVRIP cameras by HTTP Basic username."""

import argparse
import base64
import ipaddress
import logging
import signal
import threading
import tomllib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from dvrip import DVRIP, DVRIPError


LOG = logging.getLogger("ptz-bridge")
PTZ_ENDPOINT = "/cgi-bin/ptz.cgi"
AUTH_CHALLENGE = 'Basic realm="iCSee PTZ bridge", charset="UTF-8"'
MOTION = {
    "Left": "DirectionLeft",
    "Right": "DirectionRight",
    "Up": "DirectionUp",
    "Down": "DirectionDown",
    "LeftUp": "DirectionLeftUp",
    "LeftDown": "DirectionLeftDown",
    "RightUp": "DirectionRightUp",
    "RightDown": "DirectionRightDown",
    "ZoomTele": "ZoomTile",
    "ZoomWide": "ZoomWide",
}
PRESETS = {"GotoPreset", "SetPreset", "ClearPreset"}


def get_command(query):
    params = dict(parse_qsl(query, max_num_fields=32))
    action, code = params.get("action"), params.get("code")
    if action == "stop":
        # The stock profile sends code=ZoomWide even to stop pan or tilt.
        return "Stop", None
    if action == "start" and code in MOTION:
        return MOTION[code], None
    if action == "start" and code in PRESETS:
        preset = int(params.get("arg2", ""))
        if 0 <= preset <= 100:
            return code, preset
    raise ValueError("Unsupported PTZ command or preset")


class Camera:
    def __init__(self, name, client, move_timeout):
        self.name = name
        self.client = client
        self.move_timeout = move_timeout
        self.lock = threading.Lock()
        self.stop_timer = None
        self.closed = False

    def _cancel_timer(self):
        if self.stop_timer is not None:
            self.stop_timer.cancel()
            self.stop_timer = None

    def _stop(self):
        self.client.stop()
        self._cancel_timer()

    def _start_timer(self):
        self._cancel_timer()

        def stop_on_timeout():
            with self.lock:
                if self.stop_timer is timer:
                    self.stop_timer = None
                    try:
                        self.client.stop()
                    except (DVRIPError, OSError, ValueError) as error:
                        LOG.warning("%s: automatic stop failed: %s", self.name, error)

        timer = threading.Timer(self.move_timeout, stop_on_timeout)
        timer.daemon = True
        self.stop_timer = timer
        timer.start()

    def execute(self, command, preset):
        with self.lock:
            if self.closed:
                raise DVRIPError("Bridge is shutting down")
            if command == "Stop":
                self._stop()
                return
            if preset is not None:
                if self.stop_timer is not None:
                    self._stop()
                self.client.connect()
                self.client.ptz(command, preset)
                return
            self.client.connect()
            # Arm before sending. The camera might move even if its reply is lost.
            self._start_timer()
            self.client.ptz(command)

    def close(self):
        with self.lock:
            self.closed = True
            try:
                if self.stop_timer is not None:
                    self._stop()
            except (DVRIPError, OSError, ValueError) as error:
                LOG.warning("%s: shutdown stop failed: %s", self.name, error)
            finally:
                self._cancel_timer()
                self.client.close()


class BridgeServer(ThreadingHTTPServer):
    def __init__(self, address, cameras, allowed_networks):
        self.cameras = cameras
        self.allowed_networks = allowed_networks
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, fmt, *args):
        # Some Agent DVR profiles can append credentials to the request URL.
        pass

    def reply(self, status, message):
        body = (message + "\r\n").encode("utf-8")
        self.send_response(status)
        if status == HTTPStatus.UNAUTHORIZED:
            self.send_header("WWW-Authenticate", AUTH_CHALLENGE)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def camera_for_request(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1:
            return None
        scheme, _, token = headers[0].partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            decoded = base64.b64decode(token.strip(), validate=True)
            username, separator, _ = decoded.partition(b":")
            if separator:
                return self.server.cameras.get(username.decode("ascii"))
        except ValueError:
            pass
        return None

    def do_GET(self):
        networks = self.server.allowed_networks
        client_ip = ipaddress.ip_address(self.client_address[0])
        if networks and not any(client_ip in net for net in networks):
            self.reply(HTTPStatus.FORBIDDEN, "Forbidden")
            return
        try:
            url = urlsplit(self.path)
            if url.path != PTZ_ENDPOINT:
                self.reply(HTTPStatus.NOT_FOUND, "Unknown endpoint")
                return
            camera = self.camera_for_request()
            if camera is None:
                self.reply(HTTPStatus.UNAUTHORIZED, "Send a configured PTZ username via HTTP Basic")
                return
            command, preset = get_command(url.query)
        except ValueError:
            self.reply(HTTPStatus.BAD_REQUEST, "Invalid PTZ request")
            return
        try:
            camera.execute(command, preset)
        except (DVRIPError, OSError, ValueError) as error:
            LOG.warning("%s: %s failed: %s", camera.name, command, error)
            self.reply(HTTPStatus.BAD_GATEWAY, "Camera command failed")
            return
        LOG.debug("%s: %s%s", camera.name, command, f" {preset}" if preset is not None else "")
        self.reply(HTTPStatus.OK, "OK")


def load_config(path):
    with open(path, "rb") as file:
        config = tomllib.load(file)
    settings = config.get("server", {})
    timeout = float(settings.get("move_timeout", 3))
    if not 0.1 <= timeout <= 60:
        raise ValueError("move_timeout must be between 0.1 and 60 seconds")
    allowed_networks = tuple(ipaddress.ip_network(net) for net in settings.get("allow_from", []))
    cameras = {}
    for name, entry in config.get("cameras", {}).items():
        bridge_username = entry.get("bridge_username", name)
        if (
            not isinstance(bridge_username, str) or not bridge_username.isascii()
            or not bridge_username.isprintable() or not bridge_username.strip()
            or ":" in bridge_username
        ):
            raise ValueError(
                f"{name}: bridge_username must be printable ASCII without a colon"
            )
        if bridge_username in cameras:
            raise ValueError(f"{name}: duplicate bridge_username {bridge_username!r}")
        host = entry["host"]
        if not isinstance(host, str):
            raise ValueError(f"{name}: host must be a quoted IP address")
        try:
            address = str(ipaddress.ip_address(host))
        except ValueError as error:
            raise ValueError(f"{name}: host must be the camera's IP address") from error
        port = entry.get("port", 34567)
        channel = entry.get("channel", 0)
        step = entry.get("step", 2)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"{name}: port must be an integer from 1 to 65535")
        if type(channel) is not int or not 0 <= channel <= 64:
            raise ValueError(f"{name}: channel must be an integer from 0 to 64")
        if type(step) is not int or not 1 <= step <= 10:
            raise ValueError(f"{name}: step must be an integer from 1 to 10")
        client = DVRIP(address, port, entry.get("username", "admin"), entry["password"], channel, step)
        cameras[bridge_username] = Camera(name, client, timeout)
    if not cameras:
        raise ValueError("Configure at least one entry under [cameras]")
    return settings, cameras, allowed_networks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", help="Path to the TOML configuration")
    parser.add_argument("--bind", help="Override the configured bind address")
    parser.add_argument("--port", type=int, help="Override the configured HTTP port")
    parser.add_argument("--verbose", action="store_true", help="Log each accepted PTZ command")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    try:
        settings, cameras, allowed_networks = load_config(args.config)
        bind = args.bind or settings.get("bind", "127.0.0.1")
        port = settings.get("port", 8080) if args.port is None else args.port
        server = BridgeServer((bind, port), cameras, allowed_networks)
    except (OSError, KeyError, AttributeError, TypeError, ValueError) as error:
        parser.error(str(error))

    def stop_server(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_server)
    with server:
        LOG.info("Listening on %s:%s for %s", bind, server.server_port, ", ".join(camera.name for camera in cameras.values()))
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            for camera in cameras.values():
                camera.close()


if __name__ == "__main__":
    main()
