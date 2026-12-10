from __future__ import annotations

import base64
import ipaddress
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any
import zlib

from lumina_workshop_backend import Backend, TaskContext, TaskFailure

backend = Backend()


MAX_RESPONSE_BYTES = 2 * 1024 * 1024   # largest probe answer is a few hundred kB
MAX_FIRMWARE_BYTES = 4 * 1024 * 1024   # the probe's app partition is 3 MB
ESP_IMAGE_MAGIC = 0xE9


def _is_lan_ip(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return False
    return ip.is_private


def _resolve_lan_ip(host: str) -> str:
    """Allow only private LAN IPs or .local mDNS hostnames that resolve strictly to private LAN IPs.
    Returns the validated IP address string so callers can connect without DNS-rebinding TOCTOU."""
    lower = host.rstrip(".").lower()
    if lower == "localhost" or lower.endswith(".localhost"):
        raise TaskFailure("invalid-host", "Loopback and localhost addresses are not allowed.")
    try:
        if _is_lan_ip(host):
            return str(ipaddress.ip_address(host.split("%", 1)[0]))
        raise TaskFailure("invalid-host", "The probe address must be a private LAN IP or .local host.")
    except ValueError:
        pass
    if not lower.endswith(".local"):
        raise TaskFailure("invalid-host", "Only private LAN IPs or .local probe hostnames are allowed.")
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise TaskFailure("probe-unreachable", f"Cannot resolve {host}.") from exc
    addrs = [info[4][0] for info in infos]
    if not addrs or not all(_is_lan_ip(a) for a in addrs):
        raise TaskFailure("invalid-host", "The probe address must resolve to a private LAN IP.")
    return addrs[0].split("%", 1)[0]


def _normalize_target(raw: object) -> tuple[str, str, str]:
    """Return (connect_base_url, host_header, display_base_url) for a validated LAN probe."""
    text = str(raw or "").strip().rstrip("/")
    if not text:
        raise TaskFailure("invalid-host", "Probe address is required.")
    if "://" not in text:
        text = "http://" + text
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise TaskFailure("invalid-host", "Probe address must be a valid HTTP host or IP.")
    if parsed.path or parsed.query or parsed.fragment:
        raise TaskFailure("invalid-host", "Enter only the probe's address, without a path.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise TaskFailure("invalid-host", "Invalid port in the probe address.") from exc
    resolved_ip = _resolve_lan_ip(parsed.hostname)
    orig_host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    host_header = f"{orig_host}:{port}" if port else orig_host
    display_base = f"{parsed.scheme}://{host_header}"
    if parsed.scheme == "http":
        conn_host = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
        connect_base = f"http://{conn_host}" + (f":{port}" if port else "")
    else:
        connect_base = display_base
    return connect_base, host_header, display_base


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # never follow a redirect off the probe
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _urlopen(req: urllib.request.Request, timeout: float) -> Any:
    return _OPENER.open(req, timeout=timeout)


def _read_capped(resp: Any) -> bytes:
    data = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise TaskFailure("response-too-large", "The probe's answer is larger than expected.")
    return data


def _timeout(raw: object, default: float, lo: float, hi: float) -> float:
    try:
        value = float(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


_ALLOWED_CORE_PATHS = frozenset({"/reconstruction.json"})


def _normalize_path(raw: object) -> str:
    path = str(raw or "/api/status").strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in path):
        raise TaskFailure("invalid-path", "Probe paths must be URL-encoded.")
    if ".." in path or "\\" in path or "#" in path or "@" in path or path.startswith("//"):
        raise TaskFailure("invalid-path", "Invalid probe path.")
    if not (path.startswith("/api/") or path in _ALLOWED_CORE_PATHS):
        raise TaskFailure("invalid-path", "Only /api/* and probe measurement core paths are allowed.")
    return path


def _respond(task: TaskContext, status_code: int, raw_resp: bytes) -> None:
    text = raw_resp.decode("utf-8", errors="replace")
    parsed_body: Any
    try:
        parsed_body = json.loads(text)
    except json.JSONDecodeError:
        parsed_body = text
    payload = json.dumps({"status": status_code, "body": parsed_body}, ensure_ascii=False).encode("utf-8")
    task.write_output("response", "response.json", "application/json", payload)


# ---------- USB (serial) transport: the probe's USB bridge (docs/protocol.md) ----------
ESPRESSIF_VID = 0x303A
_usb_lock = threading.Lock()
_usb_port: Any = None
_usb_name = ""
_usb_seq = 0


def _usb_close() -> None:
    global _usb_port, _usb_name
    try:
        if _usb_port is not None:
            _usb_port.close()
    except Exception:
        pass
    _usb_port, _usb_name = None, ""


def _usb_open(name: str) -> Any:
    global _usb_port, _usb_name
    if _usb_port is not None and _usb_name == name and _usb_port.is_open:
        return _usb_port
    _usb_close()
    try:
        import serial  # pyserial, locked in pylock.toml
    except ImportError as exc:
        raise TaskFailure("usb-unsupported", "pyserial is not installed in the module environment.") from exc
    port = serial.Serial()
    port.port = name
    port.baudrate = 115200
    port.timeout = 0.2
    port.write_timeout = 5
    # DTR / RTS low before opening: on the ESP32-S3 USB port a DTR/RTS change can reset the chip.
    port.dtr = False
    port.rts = False
    try:
        port.open()
    except Exception as exc:
        raise TaskFailure(
            "usb-busy",
            f"Cannot open {name}: {exc}. Close other programs using the port (serial monitor, flasher) and retry.",
        ) from exc
    port.reset_input_buffer()
    _usb_port, _usb_name = port, name
    return port


def _usb_exchange(port: Any, req_id: int, method: str, path: str, data: bytes, timeout: float) -> tuple[int, bytes]:
    port.write(f"api {req_id} {method} {path} {len(data)}\n".encode("ascii") + data)
    port.flush()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = port.readline()
        if not line.startswith(b'{"type":"api"'):
            continue
        try:
            head = json.loads(line)
        except json.JSONDecodeError:
            continue
        if head.get("id") != req_id:
            continue
        want = int(head.get("len", 0))
        body = bytearray()
        while len(body) < want and time.monotonic() < deadline:
            chunk = port.read(want - len(body))
            if chunk:
                body.extend(chunk)
        if len(body) < want:
            raise TimeoutError
        port.read(1)  # trailing newline
        if (zlib.crc32(bytes(body)) & 0xFFFFFFFF) != int(head.get("crc32", 0)):
            raise ValueError("crc")
        return int(head.get("status", 0)), bytes(body)
    raise TimeoutError


@backend.operation("probe.ports")
def probe_ports(task: TaskContext) -> None:
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise TaskFailure("usb-unsupported", "pyserial is not installed in the module environment.") from exc
    ports = []
    for p in list_ports.comports():
        ports.append({"device": p.device, "description": p.description or "", "espressif": p.vid == ESPRESSIF_VID})
    ports.sort(key=lambda x: (not x["espressif"], x["device"]))
    _respond(task, 200, json.dumps({"ports": ports}).encode("utf-8"))


def _check_serial_port(name: str) -> None:
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise TaskFailure("usb-unsupported", "pyserial is not installed in the module environment.") from exc
    if name not in {p.device for p in list_ports.comports()}:
        raise TaskFailure("invalid-port", f"Serial port {name} is not currently connected.")


@backend.operation("probe.usb")
def probe_usb(task: TaskContext) -> None:
    global _usb_seq
    name = str(task.params.get("port") or "").strip()
    if not name:
        raise TaskFailure("invalid-port", "Choose the probe's USB port.")
    _check_serial_port(name)
    method = str(task.params.get("method") or "GET").upper()
    if method not in ("GET", "POST", "DELETE"):
        raise TaskFailure("invalid-method", "HTTP method must be GET, POST, or DELETE.")
    path = _normalize_path(task.params.get("path"))
    body = task.params.get("body")
    data = b"" if body is None else (body.encode("utf-8") if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode("utf-8"))
    timeout = _timeout(task.params.get("timeout"), 60.0, 2.0, 120.0)
    task.progress(0, 1, f"USB {method} {path}")
    with _usb_lock:
        # One retry: the first request after opening can meet a probe that is still booting, and a log line from
        # the Wi-Fi task can corrupt a frame (CRC). A POST is retried only when the probe never answered.
        for attempt in range(2):
            port = _usb_open(name)
            _usb_seq += 1
            try:
                status, raw = _usb_exchange(port, _usb_seq, method, path, data, timeout if attempt == 0 else 10.0)
                break
            except ValueError as exc:
                if method != "GET" or attempt:
                    raise TaskFailure("usb-corrupt", "The probe's USB answer was damaged; retry.") from exc
            except TimeoutError as exc:
                if attempt:
                    raise TaskFailure("probe-timeout", f"No answer from the probe on {name} ({path}).") from exc
                time.sleep(1.5)
            except Exception as exc:  # serial errors: unplugged, port taken
                _usb_close()
                if attempt:
                    raise TaskFailure("usb-error", f"USB error on {name}: {exc}") from exc
                time.sleep(1.0)
    _respond(task, status, raw)
    task.progress(1, 1, "done")


@backend.operation("probe.http")
def probe_http(task: TaskContext) -> None:
    connect_base, host_header, base_url = _normalize_target(task.params.get("host"))
    method = str(task.params.get("method") or "GET").upper()
    if method not in ("GET", "POST", "DELETE"):
        raise TaskFailure("invalid-method", "HTTP method must be GET, POST, or DELETE.")
    path = _normalize_path(task.params.get("path"))
    url = connect_base + path
    body = task.params.get("body")
    timeout = _timeout(task.params.get("timeout"), 30.0, 2.0, 60.0)

    data: bytes | None = None
    headers = {"Accept": "application/json", "Host": host_header}
    if body is not None:
        if isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    task.progress(0, 1, f"{method} {path}")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    status_code = 200
    raw_resp = b""
    try:
        with _urlopen(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            raw_resp = _read_capped(resp)
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        raw_resp = _read_capped(exc)
    except urllib.error.URLError as exc:
        raise TaskFailure("probe-unreachable", f"Cannot reach probe at {base_url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise TaskFailure("probe-timeout", f"Probe request timed out ({path}).") from exc

    _respond(task, status_code, raw_resp)
    task.progress(1, 1, "done")


@backend.operation("probe.ota")
def probe_ota(task: TaskContext) -> None:
    connect_base, host_header, base_url = _normalize_target(task.params.get("host"))
    raw_b64 = str(task.params.get("firmware_b64") or "").strip()
    if not raw_b64:
        raise TaskFailure("invalid-firmware", "Firmware binary is empty.")
    try:
        fw_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception as exc:
        raise TaskFailure("invalid-firmware", f"Invalid firmware encoding: {exc}") from exc
    if not fw_bytes:
        raise TaskFailure("invalid-firmware", "Firmware binary is empty.")
    if len(fw_bytes) > MAX_FIRMWARE_BYTES:
        raise TaskFailure("invalid-firmware", "Firmware file is too large for the probe.")
    if fw_bytes[0] != ESP_IMAGE_MAGIC:
        raise TaskFailure("invalid-firmware", "This is not a probe firmware image (.bin).")

    filename = "".join(ch for ch in str(task.params.get("filename") or "firmware.bin") if ch.isprintable() and ch not in '"\\/')[:64]
    if not filename:
        filename = "firmware.bin"
    boundary = "----KolvumOta" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="firmware"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + fw_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    task.progress(0, 1, f"OTA {filename} ({len(fw_bytes)} B)")
    req = urllib.request.Request(
        connect_base + "/api/ota",
        data=body,
        headers={
            "Host": host_header,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    status_code = 200
    raw_resp = b""
    try:
        with _urlopen(req, timeout=60.0) as resp:
            status_code = getattr(resp, "status", 200)
            raw_resp = _read_capped(resp)
    except urllib.error.HTTPError as exc:
        status_code = exc.code
        raw_resp = _read_capped(exc)
    except urllib.error.URLError as exc:
        raise TaskFailure("probe-unreachable", f"Cannot reach probe at {base_url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise TaskFailure("probe-timeout", "OTA upload timed out.") from exc

    _respond(task, status_code, raw_resp)
    task.progress(1, 1, "done")


if __name__ == "__main__":
    backend.serve()
