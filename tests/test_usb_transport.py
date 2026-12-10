"""USB transport of the module backend against a fake probe that speaks the firmware's bridge framing."""
import base64, json, sys, urllib.error, zlib
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import main  # noqa: E402


class FakeProbe:
    """Answers `api <id> <METHOD> <path> <len>` + body with a frame, log lines around it; corrupt=N damages N frames."""

    def __init__(self, status=200, body=b'{"ok":true}', corrupt=0, silent=0):
        self.out = bytearray(); self.inbuf = bytearray(); self.status = status; self.body = body
        self.corrupt = corrupt; self.silent = silent; self.requests = []; self.is_open = True

    def write(self, data):
        self.inbuf.extend(data)
        while b"\n" in self.inbuf:
            line, _, rest = bytes(self.inbuf).partition(b"\n")
            _, rid, method, path, n = line.decode().split(" ")
            body, rest = rest[: int(n)], rest[int(n):]
            self.inbuf = bytearray(rest)
            self.requests.append((method, path, body))
            if self.silent:
                self.silent -= 1; continue
            payload = self.body
            crc = zlib.crc32(payload)
            if self.corrupt:
                self.corrupt -= 1; payload = payload[:-1] + b"X"
            self.out += b'{"type":"log","msg":"noise"}\n'
            self.out += json.dumps({"type": "api", "id": int(rid) + 1000, "status": 500, "len": 0, "crc32": 0}, separators=(",", ":")).encode() + b"\n\n"
            self.out += json.dumps({"type": "api", "id": int(rid), "status": self.status, "len": len(payload), "crc32": crc}, separators=(",", ":")).encode() + b"\n" + payload + b"\n"

    def flush(self): pass

    def readline(self):
        i = self.out.find(b"\n")
        if i < 0:
            data = bytes(self.out); self.out.clear(); return data
        data = bytes(self.out[: i + 1]); del self.out[: i + 1]; return data

    def read(self, n):
        data = bytes(self.out[:n]); del self.out[:n]; return data

    def close(self): self.is_open = False


class Task:
    def __init__(self, **params): self.params = params; self.outputs = {}
    def progress(self, *a): pass
    def write_output(self, name, fname, mime, payload): self.outputs[name] = json.loads(payload)


@pytest.fixture
def probe(monkeypatch):
    holder = {}
    def fake_open(name):
        return holder["p"]
    class FakePortInfo:
        device = "COM5"
    import serial.tools.list_ports as lp
    monkeypatch.setattr(lp, "comports", lambda: [FakePortInfo()])
    monkeypatch.setattr(main, "_usb_open", fake_open)
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    return holder


def test_round_trip_skips_logs_and_other_ids(probe):
    probe["p"] = FakeProbe(body=b'{"fw":"0.8.0"}')
    t = Task(port="COM5", method="POST", path="/api/wifi/connect", body='{"ssid":"a b","password":"x"}')
    main.probe_usb(t)
    assert t.outputs["response"] == {"status": 200, "body": {"fw": "0.8.0"}}
    assert probe["p"].requests == [("POST", "/api/wifi/connect", b'{"ssid":"a b","password":"x"}')]


def test_get_retried_once_on_crc_error(probe):
    probe["p"] = FakeProbe(corrupt=1)
    t = Task(port="COM5", method="GET", path="/api/status")
    main.probe_usb(t)
    assert t.outputs["response"]["status"] == 200 and len(probe["p"].requests) == 2


def test_post_not_retried_on_crc_error(probe):
    probe["p"] = FakeProbe(corrupt=1)
    with pytest.raises(main.TaskFailure):
        main.probe_usb(Task(port="COM5", method="POST", path="/api/cal", body="{}"))
    assert len(probe["p"].requests) == 1


def test_error_status_passes_through(probe):
    probe["p"] = FakeProbe(status=403, body=b'{"error":"maker-not-armed"}')
    t = Task(port="COM5", method="POST", path="/api/maker/reconstruction", body="{}")
    main.probe_usb(t)
    assert t.outputs["response"]["status"] == 403


def test_paths_are_restricted():
    with pytest.raises(main.TaskFailure):
        main._normalize_path("/api/a b")
    with pytest.raises(main.TaskFailure):
        main._normalize_path("/index.html")
    with pytest.raises(main.TaskFailure):
        main._normalize_path("/fit.js")
    with pytest.raises(main.TaskFailure):
        main._normalize_path("/reconstruction.js")
    with pytest.raises(main.TaskFailure):
        main._normalize_path("/api/../etc/passwd")
    assert main._normalize_path("/reconstruction.json") == "/reconstruction.json"


def test_host_validation_rejects_loopback_link_local_and_public(monkeypatch):
    for bad in ("127.0.0.1", "http://127.0.0.1:8080", "http://[::1]", "localhost", "foo.localhost", "169.254.1.1", "http://[fe80::1]", "8.8.8.8", "example.com"):
        with pytest.raises(main.TaskFailure):
            main._normalize_target(bad)
    for ok in ("192.168.31.70", "http://10.0.0.5:80", "172.16.0.5"):
        conn, hdr, disp = main._normalize_target(ok)
        assert conn.startswith("http://") and hdr
    # .local hostname resolving to private LAN IP is allowed and pinned to resolved IP
    monkeypatch.setattr(main.socket, "getaddrinfo", lambda h, p: [(2, 1, 6, "", ("192.168.31.70", 0))])
    conn, hdr, disp = main._normalize_target("http://kolvum-cdec.local")
    assert conn == "http://192.168.31.70" and hdr == "kolvum-cdec.local" and disp == "http://kolvum-cdec.local"
    # .local resolving to loopback or public IP is rejected
    monkeypatch.setattr(main.socket, "getaddrinfo", lambda h, p: [(2, 1, 6, "", ("127.0.0.1", 0))])
    with pytest.raises(main.TaskFailure):
        main._normalize_target("http://kolvum-cdec.local")


def test_usb_port_must_be_enumerated(monkeypatch):
    class FakePortInfo:
        device = "COM5"
    import serial.tools.list_ports as lp
    monkeypatch.setattr(lp, "comports", lambda: [FakePortInfo()])
    with pytest.raises(main.TaskFailure) as exc:
        main.probe_usb(Task(port="COM99", method="GET", path="/api/status"))
    assert exc.value.code == "invalid-port"


def test_probe_ota_multipart_and_status_passthrough(monkeypatch):
    seen = {}

    class FakeResp:
        def __init__(self, status, body):
            self.status = status
            self._body = body

        def read(self, n=-1):
            return self._body if n < 0 else self._body[:n]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=0):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["ct"] = req.get_header("Content-type")
        seen["data"] = req.data
        seen["timeout"] = timeout
        return FakeResp(200, b'{"ok":true,"rebooting":true}')

    monkeypatch.setattr(main._OPENER, "open", fake_urlopen)
    fw = b"\xe9\x00\x01\x02FIRMWARE"
    t = Task(host="192.168.31.76", filename="firmware.bin", firmware_b64=base64.b64encode(fw).decode("ascii"))
    main.probe_ota(t)
    assert seen["url"] == "http://192.168.31.76/api/ota"
    assert seen["method"] == "POST"
    assert seen["ct"].startswith("multipart/form-data; boundary=----KolvumOta")
    assert b'name="firmware"; filename="firmware.bin"' in seen["data"]
    assert fw in seen["data"]
    assert t.outputs["response"] == {"status": 200, "body": {"ok": True, "rebooting": True}}

    def fake_urlopen_403(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    class FakeErr(urllib.error.HTTPError):
        def read(self, n=-1):
            return b'{"ok":false,"error":"maker-not-armed"}'

    monkeypatch.setattr(main._OPENER, "open", lambda req, timeout=0: (_ for _ in ()).throw(FakeErr(req.full_url, 403, "Forbidden", {}, None)))
    t2 = Task(host="http://192.168.31.76", filename="firmware.bin", firmware_b64=base64.b64encode(fw).decode("ascii"))
    main.probe_ota(t2)
    assert t2.outputs["response"] == {"status": 403, "body": {"ok": False, "error": "maker-not-armed"}}
