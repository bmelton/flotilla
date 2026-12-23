# /// script
# requires-python = ">=3.10"
# dependencies = []
# [tool.orcaslicer.plugin]
# name = "Flotilla"
# description = "Watchtower-style camera grid for every printer OrcaSlicer knows about."
# author = "Barry Melton"
# version = "0.5.2"
# license = "MIT"
# ///
"""Flotilla tab: one tile per printer host, each an <img> on the printer's MJPEG stream.

Hosts come from the printer presets' print_host. Camera URLs are guessed from host_type and
can be overridden per printer in the plugin's config page.
"""
from __future__ import annotations

import base64
import html
import json
import os
import platform
import re
import socket
import ssl
import sys
import struct
import threading
import time
import urllib.parse
import urllib.request
import webbrowser

try:
    import orca  # type: ignore
except ImportError:  # running outside OrcaSlicer (self-check)
    orca = None

# ponytail: Bambu printers have no HTTP stream (proprietary TLS tunnel); they get a placeholder.
# Point a go2rtc/mediamtx relay at them and paste its MJPEG URL in config if you want tiles.
_STREAM_PATH = {
    "elegoolink": [":3031/video"],  # Elegoo Centauri Carbon
    "prusalink": ["/webcam/snapshot"],
}
# ponytail: ordered guesses, tried client-side on <img> error. First is the placeholder default.
# stream.mjpg = Snapmaker U1 Moonraker mod (#5); :8080 = bare crowsnest/ustreamer with no nginx proxy.
# Upgrade path: ask moonraker /server/webcams/list for the real stream_url.
_DEFAULT_PATH = ["/webcam/?action=stream", "/webcam/stream.mjpg", ":8080/?action=stream"]


def base_url(print_host: str) -> str:
    h = print_host.strip().rstrip("/")
    return h if "://" in h else f"http://{h}"


def candidate_urls(print_host: str, host_type: str) -> list[str]:
    if not print_host:
        return []
    if "?" in print_host:  # already a full stream URL, e.g. a go2rtc relay (#17)
        return [base_url(print_host)]
    return [base_url(print_host) + path for path in _STREAM_PATH.get((host_type or "").lower(), _DEFAULT_PATH)]


def default_url(print_host: str, host_type: str) -> str:
    return (candidate_urls(print_host, host_type) or [""])[0]


def dedupe(presets: list[dict]) -> list[dict]:
    """One entry per host; keep the shortest preset name (copies tend to grow suffixes)."""
    by_host: dict[str, dict] = {}
    for p in presets:
        host = (p.get("print_host") or "").strip()
        if not host:
            continue
        cur = by_host.get(host)
        if cur is None or len(p["name"]) < len(cur["name"]):
            by_host[host] = p
    return sorted(by_host.values(), key=lambda p: p["name"].lower())


def printers_from_bundle() -> list[dict]:
    coll = orca.host.preset_bundle().printers
    out = []
    for i in range(coll.size()):
        p = coll.preset(i)
        out.append({
            "name": p.name,
            "print_host": p.config_value("print_host") or "",
            "host_type": p.config_value("host_type") or "",
            "model": p.config_value("printer_model") or "",
        })
    return dedupe(out)


_CAMERAS = "_cameras"  # ponytail: reserved key in the flat config; a preset with this exact name would collide


def cameras(cfg: dict) -> list[dict]:
    """Extra cameras not tied to a preset (#19): one 'Name = stream URL' per line."""
    out = []
    for line in (cfg.get(_CAMERAS) or "").splitlines():
        name, _, url = (part.strip() for part in line.partition("="))
        if name and url:
            out.append({"name": name, "url": url})
    return out


def tiles(printers: list[dict], cfg: dict) -> list[dict]:
    cams = cameras(cfg)
    _names.update({p["print_host"]: p["name"] for p in printers})
    _names.update({c["url"]: c["name"] for c in cams})
    out = []
    for p in printers:
        urls = [u] if (u := (cfg.get(p["name"]) or "").strip()) else candidate_urls(p["print_host"], p["host_type"])
        out.append({"name": p["name"], "host": p["print_host"], "url": urls[0] if urls else "", "alts": urls[1:], "model": p.get("model", "")})
    # Camera tiles have no printer behind them: the URL doubles as the tile's id and the page never status-polls them (#20).
    out += [{"name": c["name"], "host": c["url"], "url": c["url"], "alts": [], "camera": True} for c in cams]
    return out


# --- logging: one JSON-lines file, flotilla.log in the plugin's storage dir -----------
_LOG_MAX = 2_000_000  # bytes; rotate to flotilla.log.1
_log_lock = threading.Lock()
_BAMBU_CODE = re.compile(r"(bambu://)[^@\s\"]*@")  # access codes never reach the log; people post it in issues
_names: dict[str, str] = {}       # host -> preset name
_firmware: dict[str, str] = {}    # host -> firmware string, learned on first status


def log_path() -> "Path":
    from pathlib import Path
    try:
        d = Path(orca.host.plugin.storage())
    except Exception:
        d = Path(__file__).resolve().parent
    return d / "flotilla.log"


def log(event: str, host: str = "", level: str = "info", **fields) -> None:
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "level": level, "event": event}
    if host:
        fn = _proto.get(host)
        rec.update(printer=_names.get(host, ""), host=host, proto=getattr(fn, "__name__", None),
                   firmware=_firmware.get(host))
    rec.update(fields)
    try:
        p = log_path()
        with _log_lock:
            if p.exists() and p.stat().st_size > _LOG_MAX:
                p.replace(p.with_suffix(".log.1"))
            with p.open("a", encoding="utf-8") as f:
                f.write(_BAMBU_CODE.sub(r"\1***@", json.dumps(rec, default=str)) + "\n")
    except Exception:
        pass  # logging must never break the plugin


# --- Moonraker --------------------------------------------------------------------
# ponytail: Moonraker and Elegoo SDCP. OctoPrint/PrusaLink get "unsupported".
# Klipper has no fixed chamber object; these are the usual names, and it answers {} for any it does not have.
_CHAMBER = ("heater_generic chamber", "temperature_sensor chamber", "temperature_fan chamber")
_QUERY = "/printer/objects/query?print_stats&display_status&extruder&heater_bed&" + "&".join(c.replace(" ", "%20") for c in _CHAMBER)
_ACTIONS = {"pause": "/printer/print/pause", "resume": "/printer/print/resume",
            "cancel": "/printer/print/cancel", "estop": "/printer/emergency_stop"}


def _http(url: str, method: str = "GET") -> dict:
    req = urllib.request.Request(url, method=method, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=4) as r:
        return json.loads(r.read().decode())


def summarize(result: dict) -> dict:
    """Flatten a Moonraker objects/query reply into what the strip shows."""
    st = result.get("status", {})
    ps, ds, ex, hb = (st.get(k, {}) for k in ("print_stats", "display_status", "extruder", "heater_bed"))
    prog = ds.get("progress") or 0
    ch = next((st[c] for c in _CHAMBER if (st.get(c) or {}).get("temperature") is not None), None)
    dur = ps.get("print_duration") or 0
    return {"state": ps.get("state", "?"), "file": ps.get("filename", ""), "progress": round(prog * 100),
            "elapsed": int(dur), "remaining": int(dur / prog - dur) if prog > 0.01 else None,
            "nozzle": [round(ex.get("temperature", 0)), round(ex.get("target", 0))],
            "bed": [round(hb.get("temperature", 0)), round(hb.get("target", 0))],
            "chamber": [round(ch["temperature"]), round(ch.get("target") or 0)] if ch else None}


def moonraker(host: str, cmd: str) -> dict:
    base = base_url(host)
    if cmd == "status":
        if host not in _firmware:
            _firmware[host] = "moonraker " + str(_http(base + "/printer/info")["result"].get("software_version", "?"))
        return {"type": "status", "host": host, "data": summarize(_http(base + _QUERY)["result"])}
    _http(base + _ACTIONS[cmd], "POST")
    return {"type": "done", "host": host, "cmd": cmd}


# --- Elegoo SDCP (websocket on :3030) ------------------------------------------------
# Minimal RFC 6455 client: text frames only, no fragmentation. Enough for request/response.
def _ws_connect(host: str, port: int, path: str, timeout: float = 5) -> socket.socket:
    s = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        buf += s.recv(4096)
    if b" 101 " not in buf.split(b"\r\n", 1)[0]:
        raise ConnectionError("websocket handshake refused")
    return s


def _ws_read(s: socket.socket, n: int) -> bytes:
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise ConnectionError("websocket closed")
        b += c
    return b


def _ws_recv(s: socket.socket) -> str:
    h = _ws_read(s, 2)
    ln = h[1] & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", _ws_read(s, 2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", _ws_read(s, 8))[0]
    return _ws_read(s, ln).decode(errors="replace")


def _ws_send(s: socket.socket, text: str) -> None:
    p = text.encode()
    m = os.urandom(4)
    h = bytes([0x81]) + (bytes([0x80 | len(p)]) if len(p) < 126 else bytes([0x80 | 126]) + struct.pack(">H", len(p)))
    s.sendall(h + m + bytes(b ^ m[i % 4] for i, b in enumerate(p)))


_SDCP_CMD = {"pause": 129, "cancel": 130, "resume": 131}
_SDCP_STATE = {0: "standby", 1: "homing", 5: "pausing", 6: "paused", 7: "stopping", 8: "cancelled",
               9: "complete", 13: "printing", 15: "heating", 16: "printing", 20: "resuming"}


def summarize_sdcp(status: dict) -> dict:
    pi = status.get("PrintInfo", {})
    code = pi.get("Status", 0)
    done, total = pi.get("CurrentTicks") or 0, pi.get("TotalTicks") or 0
    return {"state": _SDCP_STATE.get(code, f"status {code}"), "file": pi.get("Filename", ""),
            "progress": pi.get("Progress", 0), "elapsed": int(done),
            "remaining": int(total - done) if total > done else None,
            "nozzle": [round(status.get("TempOfNozzle", 0)), round(status.get("TempTargetNozzle", 0))],
            "bed": [round(status.get("TempOfHotbed", 0)), round(status.get("TempTargetHotbed", 0))],
            "chamber": [round(status["TempOfBox"]), round(status.get("TempTargetBox") or 0)] if status.get("TempOfBox") is not None else None}


def sdcp_enable_video(host: str) -> None:
    """Elegoo boots with the camera off: :3031/video answers 200 and never sends a frame until
    SDCP Cmd 386 Enable=1 is sent (#12). The camera also leaks client slots: after a few reloads
    :3031/video answers "500 too many client" even with no client connected, and only Enable=0
    clears them. So always cycle 0 then 1. Called in a thread, never from the UI."""
    t0 = time.time()
    hostname = base_url(host).split("://", 1)[1].split("/")[0].split(":")[0]
    try:
        s = _ws_connect(hostname, 3030, "/websocket")
        try:
            for enable in (0, 1):
                _ws_send(s, json.dumps({"Id": "", "Data": {"Cmd": 386, "Data": {"Enable": enable}, "RequestID": os.urandom(8).hex(),
                                        "MainboardID": "", "TimeStamp": int(time.time() * 1000), "From": 1}}))
                for _ in range(8):
                    msg = json.loads(_ws_recv(s))
                    if msg.get("Data", {}).get("Cmd") == 386:
                        break
                else:
                    raise ConnectionError("no SDCP ack for video Enable=%d" % enable)
            log("video_enabled", host, ms=int((time.time() - t0) * 1000), ack=msg["Data"].get("Data", {}).get("Ack"))
        finally:
            s.close()
    except Exception as e:
        log("video_enable_failed", host, level="warn", ms=int((time.time() - t0) * 1000), error=f"{e.__class__.__name__}: {e}")


def bambu_read_frame(recv) -> bytes:
    """One frame of the A1/P1 camera feed: a 16-byte header whose first 4 bytes are the little-endian payload size, then a JPEG.
    recv(n) must return exactly n bytes."""
    size = struct.unpack_from("<I", recv(16))[0]
    if not 0 < size < 4_000_000:
        raise ValueError(f"bad frame size {size}")
    jpg = recv(size)
    if not (jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9")):
        raise ValueError("frame is not a JPEG")
    return jpg


def bambu_frame(url: str, timeout: float = 5) -> bytes:
    """One JPEG from a Bambu A1/P1 camera, url = bambu://ACCESS_CODE@PRINTER_IP (#24). TLS on port 6000 with a self-signed
    cert, one 80-byte auth packet (user bblp, the access code as password), then frames. ponytail: a fresh connection per
    frame, which is what the snapshot path wants; hold the socket open if a zoomed tile at one frame per 2s is not enough."""
    u = urllib.parse.urlsplit(url)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((u.hostname, u.port or 6000), timeout=timeout) as raw, \
            ctx.wrap_socket(raw, server_hostname=u.hostname) as s:
        s.sendall(struct.pack("<IIII", 0x40, 0x3000, 0, 0) + b"bblp".ljust(32, b"\0")
                  + urllib.parse.unquote(u.username or "").encode().ljust(32, b"\0"))

        def recv(n: int) -> bytes:
            buf = b""
            while len(buf) < n:
                chunk = s.recv(n - len(buf))
                if not chunk:
                    raise ConnectionError("printer closed the camera socket (wrong access code?)")
                buf += chunk
            return buf
        return bambu_read_frame(recv)


def snapshot(urls: list[str], timeout: float = 5) -> tuple[str, bytes]:
    """One JPEG from the first URL that yields one (MJPEG stream or plain JPEG): read until FFD8..FFD9, close.
    Idle tiles use this every few seconds instead of holding a stream open, so WebKit never decodes them (#7, #9)."""
    err: Exception = ValueError("no urls")
    for url in urls:
        try:
            if url.startswith("bambu://"):
                return url, bambu_frame(url, timeout)
            with urllib.request.urlopen(url, timeout=timeout) as r:
                buf = b""
                while len(buf) < 4_000_000:
                    chunk = r.read(16384)
                    if not chunk:
                        break
                    buf += chunk
                    st = buf.find(b"\xff\xd8")
                    if st >= 0:
                        en = buf.find(b"\xff\xd9", st + 2)
                        if en >= 0:
                            return url, buf[st:en + 2]
            raise ValueError("no JPEG frame")
        except Exception as e:
            err = e
    raise err


_snap_fail: dict[str, int] = {}  # host -> consecutive snapshot failures, for log throttling


def is_elegoo_stream(url: str) -> bool:
    return ":3031/video" in (url or "")


def sdcp(host: str, cmd: str) -> dict:
    if cmd == "estop":
        raise ValueError("Elegoo SDCP has no emergency stop; use Cancel")
    hostname = base_url(host).split("://", 1)[1].split("/")[0].split(":")[0]
    s = _ws_connect(hostname, 3030, "/websocket")
    try:
        # Ask for status (Cmd 0) explicitly: unsolicited pushes can be seconds apart while paused.
        _ws_send(s, json.dumps({"Id": "", "Data": {"Cmd": 0, "Data": {}, "RequestID": os.urandom(8).hex(),
                                "MainboardID": "", "TimeStamp": int(time.time() * 1000), "From": 1}}))
        for _ in range(8):
            msg = json.loads(_ws_recv(s))
            if "Status" in msg:
                break
        else:
            raise ConnectionError("no SDCP status frame")
        if cmd == "status":
            if host not in _firmware:  # Cmd 1 = request attributes; answered in <1s
                _ws_send(s, json.dumps({"Id": "", "Data": {"Cmd": 1, "Data": {}, "RequestID": os.urandom(8).hex(),
                                        "MainboardID": msg["MainboardID"], "TimeStamp": int(time.time() * 1000), "From": 1}}))
                for _ in range(6):
                    m2 = json.loads(_ws_recv(s))
                    if "Attributes" in m2:
                        a = m2["Attributes"]
                        _firmware[host] = f"{a.get('MachineName', '?')} {a.get('FirmwareVersion', '?')} sdcp {a.get('ProtocolVersion', '?')}"
                        break
            return {"type": "status", "host": host, "data": summarize_sdcp(msg["Status"])}
        rid = os.urandom(8).hex()
        _ws_send(s, json.dumps({"Id": "", "Data": {"Cmd": _SDCP_CMD[cmd], "Data": {}, "RequestID": rid,
                                "MainboardID": msg["MainboardID"], "TimeStamp": int(time.time() * 1000), "From": 1}}))
        for _ in range(10):
            r = json.loads(_ws_recv(s))
            if r.get("Data", {}).get("RequestID") == rid:
                if r["Data"].get("Data", {}).get("Ack", 1) != 0:
                    raise RuntimeError("printer refused; probably already in that state")
                return {"type": "done", "host": host, "cmd": cmd}
        raise TimeoutError("no SDCP ack")
    finally:
        s.close()


_proto: dict[str, object] = {}  # host -> client fn that last worked
_status_busy: set[str] = set()  # hosts with a status request in flight


def control(host: str, cmd: str) -> dict:
    fns = [_proto[host]] if host in _proto else [moonraker, sdcp]
    err: Exception = RuntimeError("no client")
    for fn in fns:
        t0 = time.time()
        try:
            out = fn(host, cmd)
            _proto[host] = fn
            log("command" if cmd != "status" else "status", host, cmd=cmd, ms=int((time.time() - t0) * 1000),
                state=out.get("data", {}).get("state") if cmd == "status" else None)
            return out
        except Exception as e:
            err = e
            log("command_failed" if cmd != "status" else "status_failed", host, level="warn", cmd=cmd,
                client=fn.__name__, ms=int((time.time() - t0) * 1000), error=f"{e.__class__.__name__}: {e}")
    _proto.pop(host, None)  # ponytail: forget the cached client so a rebooted printer gets re-detected
    raise err


_CSS = """
body{margin:0;background:var(--orca-bg,#1b1b1b);color:var(--orca-fg,#eee);font:14px var(--orca-font,system-ui)}
.bar{display:flex;gap:8px;align-items:center;padding:8px 12px;border-bottom:1px solid var(--orca-border,#333)}
.bar button{background:transparent;color:inherit;border:1px solid var(--orca-border,#444);border-radius:6px;padding:6px 10px;cursor:pointer}
.bar .retry{margin-left:auto;display:flex;gap:6px;align-items:center;white-space:nowrap} .bar .retry input{flex:none}
.bar select{background:transparent;color:inherit;border:1px solid var(--orca-border,#444);border-radius:6px;padding:6px}
.bar input{flex:1;max-width:360px;background:transparent;color:inherit;border:1px solid var(--orca-border,#444);border-radius:6px;padding:6px 10px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(var(--w,340px),1fr));gap:12px;padding:12px}
.tile{position:relative;background:#000;border:1px solid var(--orca-border,#333);border-radius:6px;overflow:hidden;aspect-ratio:4/3}
.tile img,.tile canvas{width:100%;height:100%;object-fit:cover;display:block}
.tile img,.tile.dead canvas{display:none} .tile[data-mode=img][data-want=live] img{display:block} .tile[data-mode=img][data-want=live] canvas{display:none}
.tile .cap{position:absolute;left:0;right:0;bottom:0;padding:6px;text-align:center;background:rgba(0,0,0,.55);color:#fff}
.tile.dead img{display:none}
.tile.dead::before{content:'no stream';position:absolute;inset:0;display:grid;place-items:center;color:var(--orca-muted,#888)}
.tile.hidden{display:none}
.tile{cursor:zoom-in}
.tile.full{position:fixed;inset:0;z-index:9;aspect-ratio:auto;border:0;border-radius:0;cursor:zoom-out}
.tile.full img,.tile.full canvas{object-fit:contain}
.hud{display:none;position:absolute;left:0;right:0;bottom:0;padding:10px 14px;background:rgba(0,0,0,.7);color:#fff;cursor:default}
.tile.full .hud{display:flex;gap:10px;align-items:center;flex-wrap:wrap} .tile.full .cap{display:none}
.hud .st{flex:1;min-width:200px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hud .row{display:flex;gap:10px;align-items:center;flex:1;flex-wrap:wrap} .hud .row[hidden]{display:none}
.hud .yes.danger{background:#b33;border-color:#e55}
.hud button{background:#333;color:#fff;border:1px solid #555;border-radius:6px;padding:6px 12px;cursor:pointer}
.hud button:disabled{opacity:.4;cursor:default} .hud button.arm{background:#b33;border-color:#e55}
.hud button.estop{border-color:#b33}
.li{display:none} .tile.hidden{display:none!important} .bar.listing #w,.bar:not(.listing) #flow{display:none}
.grid.list{grid-template-columns:repeat(auto-fill,minmax(min(100%,600px),1fr));gap:8px}
.list .tile:not(.full){aspect-ratio:auto;display:flex;align-items:center;gap:14px;min-height:64px;padding:10px 14px;cursor:pointer;border-radius:10px;background:color-mix(in srgb,var(--orca-fg,#eee) 7%,transparent)}
.list .tile:not(.full)::before,.list .tile:not(.full) :is(img,canvas,.cap,.st,.estop,[data-cmd=open]){display:none}
.list .tile:not(.full) .li{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1.3fr) 136px;gap:14px;align-items:center;flex:1;min-width:0}
.li>div{min-width:0} .li .cut{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.li .nm{font-size:16px;font-weight:600} .li .sub,.li .left,.li .job,.li .tp span{color:var(--orca-muted,#999);font-size:12px}
.li .state{font-size:13px} .li .state[data-s=printing]{color:#3ba7e0} .li .state:is([data-s=paused],[data-s=pausing]){color:#d9932b} .li .state:is([data-s=error],[data-s=offline]){color:#e55}
.li .top{display:flex;justify-content:space-between;align-items:baseline} .li .pct{font-size:16px;font-weight:600} .li .job{min-height:16px}
.li progress{display:block;width:100%;height:6px;margin:4px 0;border:0;border-radius:3px;overflow:hidden;appearance:none;-webkit-appearance:none;background:rgba(128,128,128,.35)}
.li progress::-webkit-progress-bar{background:rgba(128,128,128,.35)} .li progress::-webkit-progress-value{background:#3ba7e0}
.li .tp div{white-space:nowrap;display:flex;justify-content:space-between;align-items:baseline;font-variant-numeric:tabular-nums} .li .tp div[hidden]{display:none}
.list .tile:not(.full) .hud{display:block;position:static;padding:0;background:none;color:inherit;width:190px;flex:none}
.list .tile:not(.full) .hud .row:not([hidden]){display:flex;gap:6px;justify-content:flex-end} .list .tile:not(.full) .q{width:100%;text-align:right;font-size:13px}
.list .tile:not(.full) [data-cmd=cancel]{border-color:#e55}
.list.across{flex:1;min-height:0;display:flex;flex-flow:column wrap;overflow-x:auto} body:has(.list.across){display:flex;flex-direction:column;height:100vh}
.list.across .tile:not(.full){flex:none;box-sizing:border-box;min-width:min(100%,600px);contain:inline-size}
.li.cam :is(.prog,.tp),.list .tile:not(.full) .li.cam~.hud{display:none}
@media(max-width:600px){.list .tile:not(.full){flex-wrap:wrap} .list .tile:not(.full) .li{flex-basis:100%} .list .tile:not(.full) .hud{width:100%}}
"""

_JS = r"""
const q=document.getElementById('q'), w=document.getElementById('w');
document.getElementById('log').onclick=()=>orca.postMessage({cmd:'openlog'});
q.oninput=()=>{const s=q.value.toLowerCase();for(const t of document.querySelectorAll('.tile')){t.classList.toggle('hidden',!t.dataset.name.includes(s));if(typeof sync==='function')sync(t);}};
// Orca keeps localStorage across restarts, but every plugin page shares it, hence the prefix.
const setW=()=>document.querySelector('.grid')?.style.setProperty('--w',w.value+'px');
try{const v=+localStorage.getItem('flotilla.w');if(v)w.value=v;}catch(e){} setW();
w.oninput=()=>{setW();try{localStorage.setItem('flotilla.w',w.value);}catch(e){}};
const send=m=>orca.postMessage(m);  // before the first start(): a bambu:// tile sends its snapshot request straight away
const plog=(t,event,fields)=>orca.postMessage({cmd:'log',host:t.dataset.host,event,fields:fields||{}});
const tiles=[...document.querySelectorAll('.tile')];
const LIVE_FPS=10, SNAP_S=10, STALL_S=10, ACTIVE=new Set(['printing','paused','pausing','homing','stopping','heating','resuming']);
const isElegoo=u=>(u||'').includes(':3031/video');
// Bambu A1/P1 (#24): Python reads the camera's own frame feed, so these tiles only ever take the snapshot path.
const isBambu=u=>(u||'').startsWith('bambu://');
const bust=u=>u+(u.includes('?')?'&':'?')+'_r='+Date.now();
const find=(b,x,y,from)=>{for(let i=from;i<b.length-1;i++)if(b[i]===x&&b[i+1]===y)return i;return -1;};
function live(t){t.querySelector('img').dataset.live='1';if(t.classList.contains('dead')){t.classList.remove('dead');plog(t,'stream_recovered');}}
function dead(t){if(!t.classList.contains('dead')){t.classList.add('dead');plog(t,'stream_dead',{url:t.dataset.src});}}
// Render path A: fetch the MJPEG stream and draw each JPEG on a canvas. WebKit's multipart <img> loader leaks a Mach port per
// frame until macOS kills the tab (#9); createImageBitmap does not. Live tiles are capped at LIVE_FPS; a snapshot takes one frame and aborts.
// ponytail: frames are found by FFD8..FFD9 scan instead of parsing part headers; a JPEG with an embedded EXIF thumbnail would truncate.
async function pump(t,url,snap,ac,arm){
  const r=await fetch(url,{signal:ac.signal,cache:'no-store'});
  if(!r.ok)throw new Error('http '+r.status);
  const rd=r.body.getReader(),cv=t.querySelector('canvas'),ctx=cv.getContext('2d');
  let buf=new Uint8Array(0),last=0;
  for(;;){const {value,done}=await rd.read();if(done)return;
    const nb=new Uint8Array(buf.length+value.length);nb.set(buf);nb.set(value,buf.length);buf=nb;
    for(;;){const st=find(buf,0xFF,0xD8,0);if(st<0){buf=new Uint8Array(0);break;}
      const en=find(buf,0xFF,0xD9,st+2);if(en<0){buf=buf.slice(st);break;}
      const jpg=buf.slice(st,en+2);buf=buf.slice(en+2);
      const now=performance.now();if(!snap&&now-last<1000/LIVE_FPS)continue;last=now;
      let bm;try{bm=await createImageBitmap(new Blob([jpg],{type:'image/jpeg'}));}catch(e){continue;}
      if(cv.width!==bm.width||cv.height!==bm.height){cv.width=bm.width;cv.height=bm.height;}
      ctx.drawImage(bm,0,0);bm.close();live(t);arm();
      if(snap){ac.abort();return;}}
    if(buf.length>8e6)buf=new Uint8Array(0);}
}
// Stall watchdog: a camera that stops sending with the socket open (the U1 does this to starved clients) never ends the read,
// so no frame for STALL_S aborts the fetch and reopens it. Mirrors the 15-minute <img> re-request (#6) for the canvas path.
async function run(t,snap){const img=t.querySelector('img');
  for(;;){const ac=new AbortController();t._ac=ac;let stall=null;
    const arm=()=>{clearTimeout(stall);stall=setTimeout(()=>{ac.stalled=true;ac.abort();},STALL_S*1000);};
    try{arm();await pump(t,bust(t.dataset.src),snap,ac,arm);if(!snap&&!ac.signal.aborted)dead(t);return;}
    catch(e){if(ac.stalled){plog(t,'stream_stalled',{url:t.dataset.src});continue;}
      if(ac.signal.aborted)return;
      if(e.name==='TypeError'&&!img.dataset.live){t.dataset.mode='img';t._fetchErr=String(e);return imgStart(t,snap);}
      if(t._alts.length&&!img.dataset.live){const next=t._alts.shift();plog(t,'stream_fallback',{from:t.dataset.src,to:next});t.dataset.src=next;continue;}
      dead(t);return;}
    finally{clearTimeout(stall);}}}
// Render path B: plain <img> MJPEG, used only when fetch is refused (fetch TypeError, then the image loads). If the image fails too the
// mode is forgotten so the next attempt tries fetch again. Elegoo still counts a half-closed <img> socket, so Python cycles its video
// (stream_reload) and we wait 2s. src is removed, not blanked: src='' fires error.
function imgStart(t,snap){const img=t.querySelector('img'),sid=t._sid;img.onerror=img.onload=null;img.removeAttribute('src');
  const el=isElegoo(t.dataset.src)&&!snap;if(el)plog(t,'stream_reload',{url:t.dataset.src});
  img.onload=()=>{if(!img.dataset.live){plog(t,'stream_mode',{mode:'img',error:t._fetchErr});if(t._fetchErr)fetchBlocked=true;}live(t);
    if(snap){const cv=t.querySelector('canvas');if(img.naturalWidth){cv.width=img.naturalWidth;cv.height=img.naturalHeight;cv.getContext('2d').drawImage(img,0,0);}img.onerror=null;img.removeAttribute('src');}};
  img.onerror=()=>{if(t._alts.length&&!img.dataset.live){const next=t._alts.shift();plog(t,'stream_fallback',{from:t.dataset.src,to:next});t.dataset.src=next;return imgStart(t,snap);}
    delete t.dataset.mode;dead(t);};
  setTimeout(()=>{if(t._sid===sid&&t.dataset.want!=='off')img.src=bust(t.dataset.src);},el?2000:0);}
// Once one tile proves fetch is refused here and <img> works, every tile skips the fetch probe (it may still open a socket, which the Elegoo counts).
let fetchBlocked=false;
const openStream=(t,snap)=>(fetchBlocked||t.dataset.mode==='img')?imgStart(t,snap):run(t,snap);
// What a tile should be doing: off when scrolled away, filtered out or the tab is hidden; live when expanded or the printer is
// busy (or its state is unknown); otherwise one snapshot every SNAP_S. Idle printers do not need video, but we keep tabs on them.
let hidden=false, list=false;
function want(t){if(!t.dataset.src||hidden||t._off||t.classList.contains('hidden')||(list&&!t.classList.contains('full')))return 'off';
  if(isBambu(t.dataset.src))return t.classList.contains('full')?'fast':'snap';
  if(t.classList.contains('full'))return 'live';const st=t.dataset.state;return st&&!ACTIVE.has(st)?'snap':'live';}
function stop(t){clearTimeout(t._snapT);if(t._ac)t._ac.abort();t._ac=null;const img=t.querySelector('img');img.onerror=img.onload=null;img.removeAttribute('src');}
function start(t){stop(t);t._sid=(t._sid||0)+1;const m=t.dataset.want=want(t);if(m==='off')return;
  if(m==='snap'||m==='fast'){const snap=()=>{send({cmd:'snap',host:t.dataset.host,urls:t._urls});t._snapT=setTimeout(snap,(m==='fast'?2:SNAP_S)*1000);};snap();}else openStream(t,false);}
const sync=t=>{if(want(t)!==t.dataset.want)start(t);};
for(const t of tiles){const img=t.querySelector('img');t.dataset.src=img.dataset.src||'';t._alts=JSON.parse(img.dataset.alts||'[]');t._urls=[t.dataset.src,...t._alts];}
const observer=new IntersectionObserver(es=>{for(const e of es){e.target._off=!e.isIntersecting;sync(e.target);}},{rootMargin:'200px'});tiles.forEach(t=>observer.observe(t));
document.addEventListener('visibilitychange',()=>{hidden=document.hidden;tiles.forEach(sync);});
// Dead live tiles retry on the user interval; dead snapshot tiles retry on their own SNAP_S timer. <img> live tiles are re-requested
// every REFRESH_MS (#6): WebKit never fires error on an MJPEG stream that stalls with the socket open, and it grows memory on long streams.
const REFRESH_MS=15*60*1000;
setInterval(()=>{for(const t of tiles)if(t.dataset.mode==='img'&&t.dataset.want==='live'&&!t.classList.contains('dead'))start(t);},REFRESH_MS);
const ar=document.getElementById('ar'), ai=document.getElementById('ai'); let retryTimer=null;
try{const sv=JSON.parse(localStorage.getItem('retry')||'{}');if('on'in sv)ar.checked=sv.on;if(sv.s)ai.value=String(sv.s);}catch(e){}
function retryDead(){for(const t of tiles)if(t.classList.contains('dead')&&t.dataset.want==='live')start(t);}
function schedule(){clearInterval(retryTimer);ai.disabled=!ar.checked;if(ar.checked)retryTimer=setInterval(retryDead,ai.value*1000);try{localStorage.setItem('retry',JSON.stringify({on:ar.checked,s:+ai.value}));}catch(e){}}
ar.onchange=ai.onchange=schedule; schedule();
// List mode: the same tiles laid out as rows, cameras off. The HUD's own buttons and confirm step sit at the end of each row.
const vb=document.getElementById('view'), grid=document.querySelector('.grid');
function setView(on){list=on;if(grid)grid.classList.toggle('list',on);document.querySelector('.bar').classList.toggle('listing',on);vb.textContent=on?'▦ Grid':'☰ List';}
try{setView(localStorage.getItem('view')==='list');}catch(e){}
vb.onclick=()=>{unfull();setView(!list);try{localStorage.setItem('view',list?'list':'grid');}catch(e){}tiles.forEach(t=>{t._stErr=0;sync(t);});pollAll();};
// List flow: across then down (default), or down then across, scrolling right.
const fb=document.getElementById('flow');
function setFlow(on){if(grid)grid.classList.toggle('across',on);fb.textContent=on?'↓ Flow down':'→ Flow right';}
try{setFlow(localStorage.getItem('flotilla.flow')==='right');}catch(e){}
fb.onclick=()=>{const on=!grid?.classList.contains('across');setFlow(on);try{localStorage.setItem('flotilla.flow',on?'right':'down');}catch(e){}};
// A plain mouse wheel only scrolls vertically, so turn it sideways when the list flows right.
grid?.addEventListener('wheel',e=>{if(list&&!document.querySelector('.tile.full')&&grid.classList.contains('across')&&!e.shiftKey&&Math.abs(e.deltaY)>Math.abs(e.deltaX)){grid.scrollLeft+=e.deltaY*(e.deltaMode?16:1);e.preventDefault();}},{passive:false});
tiles.forEach(start);
window.onerror=(m,src,line)=>orca.postMessage({cmd:'log',event:'js_error',level:'error',fields:{message:String(m),line}});
window.onunhandledrejection=e=>orca.postMessage({cmd:'log',event:'js_error',level:'error',fields:{message:'unhandled: '+String(e.reason&&e.reason.stack||e.reason)}});
const unfull=()=>{document.querySelectorAll('.tile.full').forEach(t=>t.classList.remove('full'));if(typeof watch==='function')watch(null);tiles.forEach(sync);};
const fmt=s=>s==null?'?':(s>=3600?Math.floor(s/3600)+'h':'')+Math.floor(s%3600/60)+'m';
let timer=null, cur=null;
function poll(){if(cur&&!cur.dataset.camera)send({cmd:'status',host:cur.dataset.host});}
function watch(t){cur=t;clearInterval(timer);if(t){poll();timer=setInterval(poll,3000);}}
// Every tile is polled every 10s so idle printers can drop to snapshots. ponytail: a printer that keeps answering with an error (unsupported,
// offline) is retried for a minute, then every 30th tick, 5 minutes, to keep status_failed out of the log.
function pollAll(){for(const t of tiles){if(t===cur||t.dataset.camera)continue;if(t._stErr&&++t._stErr>6&&t._stErr%30)continue;send({cmd:'status',host:t.dataset.host});}}
setInterval(pollAll,10000);pollAll();
for(const t of document.querySelectorAll('.tile')){t.onclick=e=>{if(e.target.closest('.hud'))return;if(t.querySelector('.hud').dataset.state==='confirm'){disarm(t);return;}const was=t.classList.contains('full');unfull();if(!was){t.classList.add('full');watch(t);sync(t);}else watch(null);};}
const QUESTION={pause:['Pause this print?','Yes, pause'],resume:['Resume this print?','Yes, resume'],cancel:['Cancel this print?','Yes, cancel'],estop:['Emergency stop?','Yes, stop']};
function disarm(t){const h=t.querySelector('.hud');clearTimeout(h._t);h.dataset.state='idle';h.querySelector('.confirm').hidden=true;h.querySelector('.actions').hidden=false;}
function arm(t,cmd){const h=t.querySelector('.hud');disarm(t);h.dataset.state='confirm';const [q,y]=QUESTION[cmd];
  h.querySelector('.q').textContent=q;const yes=h.querySelector('.yes');yes.textContent=y;yes.dataset.cmd=cmd;yes.classList.toggle('danger',cmd==='cancel'||cmd==='estop');
  h.querySelector('.actions').hidden=true;h.querySelector('.confirm').hidden=false;h._t=setTimeout(()=>disarm(t),6000);}
function fire(t,cmd){const h=t.querySelector('.hud');disarm(t);h.dataset.state='busy';h.querySelectorAll('button').forEach(b=>b.disabled=true);send({cmd,host:t.dataset.host});}
document.querySelectorAll('.hud .actions button').forEach(b=>b.onclick=()=>{const t=b.closest('.tile');if(b.dataset.cmd==='open')return send({cmd:'open',host:t.dataset.host});b.dataset.confirm?arm(t,b.dataset.cmd):fire(t,b.dataset.cmd);});
document.querySelectorAll('.hud .yes').forEach(b=>b.onclick=()=>fire(b.closest('.tile'),b.dataset.cmd));
document.querySelectorAll('.hud .no').forEach(b=>b.onclick=()=>disarm(b.closest('.tile')));
document.onkeydown=e=>{if(e.key!=='Escape')return;const c=document.querySelector('.hud[data-state=confirm]');c?disarm(c.closest('.tile')):unfull();};
const LABEL={standby:'Idle'}, cap=s=>LABEL[s]||s.charAt(0).toUpperCase()+s.slice(1);
function row(t,s,label,d){const $=c=>t.querySelector('.li .'+c),st=$('state');st.dataset.s=s;st.textContent=label;
  $('pct').textContent=d?d.progress+' %':'--';$('left').textContent=d&&d.remaining!=null&&ACTIVE.has(s)?fmt(d.remaining)+' left':'';
  t.querySelector('progress').value=d?d.progress:0;$('job').textContent=$('job').title=d?d.file:'';
  for(const k of ['nozzle','bed','chamber']){const v=d&&d[k];$(k).textContent=v?v[0]+'°'+(v[1]>0?' / '+v[1]+'°':''):'--';if(k==='chamber')$(k).parentElement.hidden=!v;}}
function render(t,d){
  row(t,d.state,cap(d.state),d);
  t.querySelector('.st').textContent=`${d.state}${d.file?' · '+d.file:''}${d.progress?' · '+d.progress+'%':''} · ${fmt(d.elapsed)}${d.remaining!=null?' / ~'+fmt(d.remaining)+' left':''} · nozzle ${d.nozzle[0]}/${d.nozzle[1]} · bed ${d.bed[0]}/${d.bed[1]}`;
  const printing=d.state==='printing', paused=d.state==='paused';
  const pr=t.querySelector('[data-cmd=pause],[data-cmd=resume]');
  pr.dataset.cmd=paused?'resume':'pause'; pr.textContent=paused?'▶ Resume':'⏸ Pause'; pr.disabled=!(printing||paused);
  t.querySelector('[data-cmd=cancel]').disabled=!(printing||paused);
}
orca.onMessage(m=>{
  if(typeof m==='string')m=JSON.parse(m);
  const t=document.querySelector(`.tile[data-host="${CSS.escape(m.host)}"]`); if(!t)return;
  if(m.type==='frame'){if(m.url!==t.dataset.src){plog(t,'stream_fallback',{from:t.dataset.src,to:m.url});t._alts=t._alts.filter(u=>u!==m.url);t.dataset.src=m.url;}
    const cv=t.querySelector('canvas');createImageBitmap(new Blob([Uint8Array.from(atob(m.jpg),c=>c.charCodeAt(0))],{type:'image/jpeg'})).then(bm=>{
      if(cv.width!==bm.width||cv.height!==bm.height){cv.width=bm.width;cv.height=bm.height;}cv.getContext('2d').drawImage(bm,0,0);bm.close();live(t);}).catch(()=>{});return;}
  if(m.type==='frame_failed'){dead(t);return;}
  // A refused command says nothing about whether the printer is reachable: show it, then ask for the real status.
  if(m.type==='error'&&m.cmd!=='status'){const s=t.querySelector('.li .state');s.dataset.s='error';s.textContent=cap(m.cmd)+' failed';setTimeout(()=>send({cmd:'status',host:m.host}),3000);}
  if(m.type==='status'){t.dataset.state=m.data.state;t._stErr=0;render(t,m.data);sync(t);}
  else if(m.type==='error'){if(m.cmd==='status'){t._stErr=t._stErr||1;
    // One slow answer mid-print is not an outage: a printer seen before keeps its last reading until the third miss.
    if(!t.dataset.state)row(t,'offline','Offline or unsupported');else if(t._stErr>2)row(t,'offline','Offline');}
    t.querySelector('.st').textContent=m.message;t.querySelectorAll('[data-cmd=pause],[data-cmd=resume],[data-cmd=cancel]').forEach(b=>b.disabled=true);}
  if(m.type==='done'){t.querySelector('.hud').dataset.state='idle';t.querySelectorAll('.hud button').forEach(b=>b.disabled=false);send({cmd:'status',host:m.host});}
  if(m.type==='error'){t.querySelector('.hud').dataset.state='idle';t.querySelectorAll('[data-cmd=estop],[data-cmd=open],.yes,.no').forEach(b=>b.disabled=false);}
});
"""


_PRINT_BUTTONS = ("<button data-cmd='pause' data-confirm='1' disabled>⏸ Pause</button><button data-cmd='cancel' data-confirm='1' disabled>⏹ Cancel</button>"
                  "<button class='estop' data-cmd='estop' data-confirm='1'>⚠ E-Stop</button>")


def _row_html(t: dict) -> str:
    """The list-mode half of a tile; CSS shows it only when the grid is in list mode."""
    model = t.get("model") or ""
    if model.lower() in t["name"].lower():
        model = ""
    sub = html.escape("camera" if t.get("camera") else " · ".join(x for x in (model, t["host"]) if x))  # never a camera URL: it can hold an access code
    temps = "".join(f"<div{' hidden' if k == 'chamber' else ''}><span>{k.capitalize()}</span><b class='{k}'>--</b></div>" for k in ("nozzle", "bed", "chamber"))
    return (f"<div class='li{' cam' if t.get('camera') else ''}'><div><div class='nm cut'>{html.escape(t['name'])}</div><div class='state cut'>{'Camera only' if t.get('camera') else 'Connecting…'}</div>"
            f"<div class='sub cut' title='{sub}'>{sub}</div></div>"
            f"<div class='prog'><div class='top'><span class='pct'>--</span><span class='left'></span></div><progress max='100' value='0'></progress><div class='job cut'></div></div>"
            f"<div class='tp'>{temps}</div></div>")


def page_html(items: list[dict]) -> str:
    if not items:
        body = "<p style='padding:24px'>No printer presets have a print host set. Extra cameras can be added on the plugin's config page.</p>"
    else:
        body = "".join(
            f"<div class='tile{'' if t['url'] else ' dead'}' data-name='{html.escape(t['name'].lower())}' data-host='{html.escape(t['host'])}'{" data-camera='1'" if t.get('camera') else ''}>"
            f"<img data-src='{html.escape(t['url'])}' data-alts='{html.escape(json.dumps(t.get('alts', [])))}' alt=''><canvas></canvas><div class='cap'>{html.escape(t['name'])}</div>"
            f"{_row_html(t)}"
            f"<div class='hud' data-state='idle'><span class='st'>{html.escape(t['name'])} · {'camera only' if t.get('camera') else 'connecting…'}</span>"
            f"<div class='row actions'>{'' if t.get('camera') else _PRINT_BUTTONS}{'' if t['url'].startswith('bambu://') else "<button data-cmd='open'>↗ Open in browser</button>"}</div>"
            f"<div class='row confirm' hidden><span class='q'></span><button class='yes'></button><button class='no'>No</button></div></div></div>"
            for t in items)
        body = f"<div class='grid'>{body}</div>"
    return (f"<!doctype html><html><head><meta charset='utf-8'><style>{_CSS}</style></head><body>"
            f"<div class='bar'><input id='q' placeholder='Search printers…'>"
            f"<button id='view' title='Switch between camera grid and list'>☰ List</button>"
            f"<button id='flow' title='Switch between a list that scrolls down and one that scrolls right'>→ Flow right</button>"
            f"<input id='w' type='range' min='200' max='800' value='340' style='max-width:160px'>"
            f"<label class='retry'><input id='ar' type='checkbox' checked> Auto-retry</label>"
            f"<select id='ai'><option value='1'>1 second</option><option value='5'>5 seconds</option><option value='10'>10 seconds</option>"
            f"<option value='30'>30 seconds</option><option value='60' selected>1 minute</option><option value='300'>5 minutes</option></select>"
            f"<button id='log' title='Open flotilla.log'>Log</button></div>"
            f"{body}<script>{_JS}</script></body></html>")


def config_html(printers: list[dict]) -> str:
    rows = "".join(
        f"<label><span>{html.escape(p['name'])}</span>"
        f"<input name='{html.escape(p['name'])}' placeholder='{html.escape(default_url(p['print_host'], p['host_type']))}'></label>"
        for p in printers)
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
body{{font:14px var(--orca-font,system-ui);color:var(--orca-fg);background:var(--orca-bg);padding:12px}}
label{{display:block;margin-bottom:10px}} label span{{display:block;font-weight:600;margin-bottom:3px}}
input,textarea{{width:100%;box-sizing:border-box;padding:6px 8px;background:transparent;color:inherit;border:1px solid var(--orca-border,#444);border-radius:6px}}
</style></head><body><p>Camera stream URL per printer. Leave empty to use the placeholder default.</p>
<form id="f">{rows}<label><span>Extra cameras</span>
<textarea name="{_CAMERAS}" rows="4" placeholder="One per line: Name = stream URL&#10;Bambu X2D = http://127.0.0.1:1984/api/stream.mjpeg?src=x2d"></textarea></label><button type="submit">Save</button></form><script>
const f=document.getElementById('f');
orca.onConfig(cfg=>{{for(const el of f.elements)if(el.name)el.value=cfg[el.name]||'';}});
f.addEventListener('submit',e=>{{e.preventDefault();const cfg={{}};for(const el of f.elements)if(el.name)cfg[el.name]=el.value.trim();orca.saveConfig(cfg);}});
</script></body></html>"""


if orca is not None:
    _PagesBase = getattr(getattr(orca, "pages", None), "PagesPluginCapabilityBase", None)

    if _PagesBase is not None:
        class FlotillaPage(_PagesBase):
            def get_name(self):
                return "Flotilla"

            def _cfg(self) -> dict:
                try:
                    return json.loads(self.get_config() or "{}") or {}
                except (ValueError, TypeError):
                    return {}

            def get_ui(self):
                try:
                    ts = tiles(printers_from_bundle(), self._cfg())
                    for t in ts:
                        if is_elegoo_stream(t["url"]):
                            threading.Thread(target=sdcp_enable_video, args=(t["host"],), daemon=True).start()
                    return page_html(ts)
                except Exception as e:  # never take the tab down
                    log("get_ui_failed", level="error", error=repr(e))
                    return f"<pre style='padding:16px;color:var(--orca-fg)'>Flotilla error: {html.escape(str(e))}</pre>"

            def on_load(self):
                try:
                    v = orca.host.preset_bundle  # proves the host module is live
                    bundle = printers_from_bundle()
                except Exception:
                    bundle = []
                log("plugin_loaded", plugin_version="0.5.2", python=sys.version.split()[0], platform=f"{sys.platform} {platform.machine()}",
                    printers=[{"name": p["name"], "host": p["print_host"], "host_type": p["host_type"]} for p in bundle])

            def has_config_ui(self):
                return True

            def get_config_ui(self):
                return config_html(printers_from_bundle())

            def get_default_config(self):
                return {}

            def on_message(self, msg):
                if isinstance(msg, str):
                    msg = json.loads(msg)
                host, cmd = msg.get("host", ""), msg.get("cmd", "")
                if cmd == "open":
                    log("open_browser", host)
                    webbrowser.open(base_url(host))
                    return
                if cmd == "openlog":
                    webbrowser.open(log_path().as_uri())
                    return
                if cmd == "log":  # page-side events: stream dead/recovered, js errors
                    if msg.get("event") != "stream_reload":  # reloads are routine, keep the log for state changes
                        log(msg.get("event", "page"), host, level=msg.get("level", "info"), **msg.get("fields", {}))
                    if msg.get("event") in ("stream_dead", "stream_reload") and is_elegoo_stream(msg.get("fields", {}).get("url")):
                        threading.Thread(target=sdcp_enable_video, args=(host,), daemon=True).start()
                    return
                if cmd == "snap":
                    def snap():
                        urls = msg.get("urls") or []
                        try:
                            url, jpg = snapshot(urls)
                            _snap_fail.pop(host, None)
                            self.post_message({"type": "frame", "host": host, "url": url, "jpg": base64.b64encode(jpg).decode()})
                        except Exception as e:
                            n = _snap_fail[host] = _snap_fail.get(host, 0) + 1
                            if n in (1, 2) or n % 30 == 0:  # ponytail: 1st, 2nd, then every 5 min while it keeps failing
                                log("snap_failed", host, level="warn", fails=n, error=f"{e.__class__.__name__}: {e}")
                            self.post_message({"type": "frame_failed", "host": host})
                            if any(is_elegoo_stream(u) for u in urls):
                                sdcp_enable_video(host)
                    threading.Thread(target=snap, daemon=True).start()
                    return
                # A slow printer (the U1 can take 4-8s) gets a status request every 3s while zoomed; letting them stack up starves
                # its camera. ponytail: drop a status request while one is in flight for that host; commands always go through.
                if cmd == "status":
                    if host in _status_busy:
                        return
                    _status_busy.add(host)
                def work():
                    try:
                        self.post_message(control(host, cmd))
                    except Exception as e:
                        self.post_message({"type": "error", "host": host, "cmd": cmd, "message": f"unsupported or offline ({e.__class__.__name__})"})
                    finally:
                        if cmd == "status":
                            _status_busy.discard(host)
                # on_message runs on the UI thread; a dead host would freeze Orca for the timeout.
                try:
                    threading.Thread(target=work, daemon=True).start()
                except Exception:
                    work()

        _Capability = FlotillaPage
    else:
        class FlotillaNeedsPages(orca.script.ScriptPluginCapabilityBase):
            def get_name(self):
                return "Flotilla (needs OrcaSlicer 2.5+)"

            def execute(self):
                return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError,
                                                    "Flotilla needs an OrcaSlicer build with plugin pages (orca.pages).")

        _Capability = FlotillaNeedsPages

    @orca.plugin
    class FlotillaPlugin(orca.base):
        def register_capabilities(self):
            # One grant per host (scheme+host) covers every URL, port and raw socket on it, asked once
            # at load. network_http/network_socket grants are exact-target and re-prompt per URL (#11).
            try:
                hosts = sorted({base_url(p["print_host"]) for p in printers_from_bundle()})
                orca.request_permissions(network=hosts, threading=True)
                print(f"[flotilla] request_permissions network={hosts}")
            except Exception as e:
                print(f"[flotilla] request_permissions failed: {e.__class__.__name__}: {e}")  # first use prompts instead
            orca.register_capability(_Capability)
