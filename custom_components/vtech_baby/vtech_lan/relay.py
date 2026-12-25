"""Reach a camera on another, routed network by its IPv4 address.

`_vtech_link` sends only to directly attached subnets, and loopback is one. A `Relay` is a loopback UDP port
that forwards one session's datagrams to the camera's address and brings the replies back, so the module
stays unchanged and its own LAN-only rule stays in force.

The relay keeps that rule's purpose: it takes only a private IPv4 address, never a name, sends only to that
address, and accepts replies only from it.

The camera is searched on port 32762 but answers from another port, random per camera boot. So the router
between the networks has to allow UDP from Home Assistant to any port of the camera, and from any port of the
camera to Home Assistant: a firewall that lets in only replies from the port contacted drops the answer.

The module takes the address a reply came from as the camera's, port included. The camera may answer from
another port than the one searched, so each camera port gets a loopback port of its own.
"""
from __future__ import annotations

import ipaddress
import logging
import selectors
import socket
import threading

_LOG = logging.getLogger(__name__)

LOOPBACK = "127.0.0.1"
CAMERA_PORT = 32762           # where the camera answers the search
BUFFER = 1_024_000            # a 1080p keyframe arrives as a burst of ~200 datagrams
MAX_PORTS = 8                 # camera ports followed at once; one or two are expected
MAX_DATAGRAM = 65535
DRAIN_S = 0.05                # after close(): forward what is still queued (the session's goodbye), then stop


def camera_address(text: str) -> str:
    """`text` as a private IPv4 address. Raises ValueError for anything else."""
    addr = ipaddress.IPv4Address(text.strip())
    if not addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_reserved:
        raise ValueError(f"not a private network address: {addr}")
    return str(addr)


def _udp(bind: tuple[str, int]) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            try:
                s.setsockopt(socket.SOL_SOCKET, option, BUFFER)
            except OSError:
                pass                                    # best effort
        s.bind(bind)
        s.setblocking(False)
    except OSError:
        s.close()
        raise
    return s


class Relay:
    """Forwards between `127.0.0.1:port` and the camera at `host` until `close()`, on its own thread."""

    def __init__(self, host: str, camera_port: int = CAMERA_PORT, port: int = 0):
        self.host = camera_address(host)
        self._client: tuple[str, int] | None = None                  # the module's socket
        self._stop = threading.Event()
        self._selector = selectors.DefaultSelector()
        self._fronts: dict[int, socket.socket] = {}                  # camera port -> loopback socket
        self._camera = _udp(("0.0.0.0", 0))
        try:
            self.port: int = self._front(camera_port, port).getsockname()[1]
        except OSError:
            self._close_sockets()
            raise
        self._selector.register(self._camera, selectors.EVENT_READ, None)
        self._thread = threading.Thread(target=self._run, name=f"vtech-relay-{self.port}", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop, after forwarding what is already queued. Idempotent."""
        self._stop.set()
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)

    def _front(self, camera_port: int, port: int = 0) -> socket.socket:
        s = self._fronts[camera_port] = _udp((LOOPBACK, port))
        self._selector.register(s, selectors.EVENT_READ, camera_port)
        return s

    def _run(self) -> None:
        try:
            while True:
                stopping = self._stop.is_set()
                ready = self._selector.select(DRAIN_S if stopping else 0.2)
                if stopping and not ready:
                    return
                for key, _ in ready:
                    self._forward(key.fileobj, key.data)             # type: ignore[arg-type]
        except Exception:
            _LOG.exception("the relay to the camera failed")         # the session then times out
        finally:
            self._close_sockets()

    def _forward(self, sock: socket.socket, camera_port: int | None) -> None:
        try:
            data, source = sock.recvfrom(MAX_DATAGRAM)
        except OSError:
            return                                      # nothing there, or an ICMP error from an earlier send
        try:
            if camera_port is not None:                 # from the module
                if source[0] == LOOPBACK:
                    self._client = source
                    self._camera.sendto(data, (self.host, camera_port))
            elif source[0] == self.host and self._client is not None:
                front = self._fronts.get(source[1])
                if front is None:
                    if len(self._fronts) >= MAX_PORTS:
                        return
                    front = self._front(source[1])
                front.sendto(data, self._client)
        except OSError as err:
            _LOG.debug("relay to %s: %s", self.host, err)            # lost, as a datagram may be

    def _close_sockets(self) -> None:
        self._selector.close()
        for s in (self._camera, *self._fronts.values()):
            s.close()
