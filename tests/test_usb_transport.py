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
        main._normalize_path("/qfit.js")
    assert main._normalize_path("/reconstruction.json") == "/reconstruction.json"
    assert main._normalize_path("/reconstruction.js") == "/reconstruction.js"
    assert main._normalize_path("/fit.js") == "/fit.js"


def test_probe_ota_multipart_and_status_passthrough(monkeypatch):
    seen = {}

    class FakeResp:
        def __init__(self, status, body):
            self.status = status
            self._body = body

        def read(self, n=-1):
            return self._body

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

    monkeypatch.setattr(main, "_urlopen", fake_urlopen)
    fw = b"\xe9\x00\x01\x02FIRMWARE"
    t = Task(host="192.168.1.76", filename="firmware.bin", firmware_b64=base64.b64encode(fw).decode("ascii"))
    main.probe_ota(t)
    assert seen["url"] == "http://192.168.1.76/api/ota"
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

    monkeypatch.setattr(main, "_urlopen", lambda req, timeout=0: (_ for _ in ()).throw(FakeErr(req.full_url, 403, "Forbidden", {}, None)))
    t2 = Task(host="http://192.168.1.76", filename="firmware.bin", firmware_b64=base64.b64encode(fw).decode("ascii"))
    main.probe_ota(t2)
    assert t2.outputs["response"] == {"status": 403, "body": {"ok": False, "error": "maker-not-armed"}}


def test_probe_address_must_be_local():
    for ok in ("192.168.1.76", "http://10.0.0.5:8080", "172.16.3.4", "127.0.0.1", "169.254.1.2", "[fe80::1]"):
        assert main._normalize_base_url(ok).startswith("http")
    for bad in ("8.8.8.8", "http://1.1.1.1/", "https://93.184.216.34", "http://user:pw@192.168.1.2",
                "http://192.168.1.2/api", "ftp://192.168.1.2"):
        with pytest.raises(main.TaskFailure):
            main._normalize_base_url(bad)


def test_probe_path_rejects_traversal():
    for bad in ("/api/../index.html", "/api/x#y", "//evil/api/", "/api/\\x", "/api/a@b", "/api/\x01"):
        with pytest.raises(main.TaskFailure):
            main._normalize_path(bad)


def test_ota_rejects_non_firmware_and_oversize(monkeypatch):
    monkeypatch.setattr(main, "_urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not upload")))
    for fw in (b"PK\x03\x04notfirmware", b"\xe9" + b"\0" * main.MAX_FIRMWARE_BYTES):
        t = Task(host="192.168.1.76", filename="x.bin", firmware_b64=base64.b64encode(fw).decode("ascii"))
        with pytest.raises(main.TaskFailure):
            main.probe_ota(t)


def test_redirects_are_not_followed():
    import io
    handler = main._NoRedirect()
    req = urllib.request.Request("http://192.168.1.76/api/status")
    assert handler.redirect_request(req, io.BytesIO(), 302, "Found", {}, "http://8.8.8.8/") is None


def test_response_size_is_capped():
    import io
    big = io.BytesIO(b"x" * (main.MAX_RESPONSE_BYTES + 10))
    with pytest.raises(main.TaskFailure):
        main._read_capped(big)
