"""The relay to a camera on a routed network, and LinkSession going through it."""
import socket
import threading
import time

from vtech_lan import relay as relay_mod
from vtech_lan.errors import Unreachable
from vtech_lan.relay import Relay, camera_address
from vtech_lan.session import LinkSession

from fake_link import FakeLinkModule, LinkError


def _sock():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4_000_000)
    s.bind(("127.0.0.1", 0))
    s.settimeout(2)
    return s


def _loopback_relay(camera_port):
    """A relay to a stand-in camera on loopback, which `camera_address` refuses outside tests."""
    real, relay_mod.camera_address = relay_mod.camera_address, lambda text: text
    try:
        return Relay("127.0.0.1", camera_port)
    finally:
        relay_mod.camera_address = real


def test_only_private_ipv4_addresses():
    assert camera_address(" 192.168.1.50 ") == "192.168.1.50"
    assert camera_address("10.1.2.3") == "10.1.2.3"
    for bad in ("8.8.8.8", "127.0.0.1", "0.0.0.0", "169.254.1.1", "255.255.255.255", "224.0.0.1", "camera.local",
                "fe80::1", "192.168.0", "192.168.1.50:32762", ""):
        try:
            camera_address(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_forwards_both_ways_and_keeps_camera_ports_apart():
    search, session, module = _sock(), _sock(), _sock()
    r = _loopback_relay(search.getsockname()[1])
    try:
        module.sendto(b"probe", ("127.0.0.1", r.port))
        data, upstream = search.recvfrom(100)
        assert data == b"probe"
        search.sendto(b"found", upstream)
        assert module.recvfrom(100) == (b"found", ("127.0.0.1", r.port))
        # The camera answers from another port: the module sees another peer, and can answer it.
        session.sendto(b"hello", upstream)
        data, peer = module.recvfrom(100)
        assert data == b"hello" and peer[1] != r.port
        module.sendto(b"ack", peer)
        assert session.recvfrom(100) == (b"ack", upstream)
    finally:
        r.close()
        for s in (search, session, module):
            s.close()


def test_close_forwards_what_is_queued_and_frees_the_thread():
    camera, module = _sock(), _sock()
    r = _loopback_relay(camera.getsockname()[1])
    for i in range(3):
        module.sendto(b"bye%d" % i, ("127.0.0.1", r.port))
    r.close()
    r.close()
    assert [camera.recvfrom(100)[0] for _ in range(3)] == [b"bye0", b"bye1", b"bye2"]
    assert not r._thread.is_alive()
    camera.close(), module.close()


def test_carries_video_rate_bursts():
    """200-datagram keyframes, 15 a second: many times the camera's real rate."""
    camera, module = _sock(), _sock()
    r = _loopback_relay(camera.getsockname()[1])
    module.sendto(b"x", ("127.0.0.1", r.port))
    _, upstream = camera.recvfrom(10)
    got = []

    def receive():
        while len(got) < 6000:
            try:
                got.append(int.from_bytes(module.recvfrom(2000)[0][:4], "big"))
            except TimeoutError:
                return
    t = threading.Thread(target=receive)
    t.start()
    for frame in range(30):
        for i in range(200):
            camera.sendto((frame * 200 + i).to_bytes(4, "big") + bytes(1380), upstream)
        time.sleep(1 / 15)
    t.join()
    r.close()
    camera.close(), module.close()
    assert got == list(range(6000)), f"{len(got)} of 6000 arrived"


class _Module(FakeLinkModule):
    def connect(self, *args, search_port=32762, **kw):
        self.ports = [*getattr(self, "ports", []), search_port]
        return super().connect(*args, search_port=search_port, **kw)


def _relays():
    return [t for t in threading.enumerate() if t.name.startswith("vtech-relay-")]


def _session(mod, **kw):
    return LinkSession(mod, "UID", "k3yAuth8", "pw", recv_timeout_ms=20, request_timeout_s=1, keepalive_s=0, **kw)


def test_a_session_with_an_address_goes_through_a_relay():
    mod = _Module()
    s = _session(mod, host="192.168.1.50")
    s.connect()
    assert mod.connects[-1]["peer_hint"] == "127.0.0.1" and mod.ports[-1] != 32762
    assert len(_relays()) == 1
    s.close()
    assert not _relays()


def test_a_session_without_an_address_searches_as_before():
    mod = _Module()
    s = _session(mod)
    s.connect()
    assert mod.connects[-1]["peer_hint"] is None and mod.ports == [32762] and not _relays()
    s.close()


def test_no_relay_is_left_behind_by_a_failed_or_repeated_connect():
    mod = _Module()
    mod.connect_error = LinkError("unreachable", "", -13)
    try:
        _session(mod, host="192.168.1.50").connect()
    except Unreachable:
        pass
    else:
        raise AssertionError("connected")
    assert not _relays()
    mod = _Module()
    mod.plain_camera = True                     # refuses the key, then takes a plain connect
    s = _session(mod, host="192.168.1.50")
    s.connect()
    assert s.plain and len(mod.ports) == 2 and len(_relays()) == 1
    s.close()
    assert not _relays()
    try:
        _session(_Module(), host="8.8.8.8").connect()
    except Unreachable:
        return
    raise AssertionError("took a public address")
