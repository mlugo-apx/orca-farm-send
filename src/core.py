"""Farm Send core: printer protocols and job logic. Pure standard library, no OrcaSlicer imports,
so it can be tested outside the slicer against real printers."""
import base64
import errno as errno_module
import hashlib
import http.client
import json
import os
import re
import socket
import struct
import sys
import contextlib
import threading
import time
import urllib.parse
import uuid

try:
    import fcntl
except ImportError:   # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:   # everything else
    msvcrt = None

CHUNK = 1024 * 1024
KEEP_PARTS_WAIT = 900.0   # seconds a start may take (leveling, heat-up) before the skip commands get through
KEEP_PARTS_POLL = 1.0
CC2_UPLOAD_TRIES = 5      # per piece, when the printer says busy (HTTP 429) or drops the connection
CC2_UPLOAD_PAUSE = 3.0    # seconds before the first retry; grows with each one. The printer needed about 6 s.
KIND_CC2 = "elegoo_cc2"
KIND_MOONRAKER = "moonraker"
KIND_CC1 = "elegoo_cc1"     # the first Centauri Carbon: tested by a user and confirmed to work (2026-12)
KINDS = {KIND_CC2: "Elegoo Centauri Carbon 2 (ElegooLink)", KIND_MOONRAKER: "Moonraker / Klipper (Snapmaker U1)",
         KIND_CC1: "Elegoo Centauri Carbon"}


class FarmError(Exception):
    """An error whose message is safe and useful to show to the user."""


class NotStarted(FarmError):
    """A start that certainly did not happen: the printer answered no, a check refused it before the
    request, or the connection never opened. Anything else raised after a start call may have started it."""


_NEVER_CONNECTED = {getattr(errno_module, name) for name in ("ECONNREFUSED", "EHOSTUNREACH", "ENETUNREACH", "EHOSTDOWN")
                    if hasattr(errno_module, name)}


# --------------------------------------------------------------------------------------
# G-code metadata
# --------------------------------------------------------------------------------------

_META_KEYS = {
    "printer_model": "printer_model",
    "printer_settings_id": "printer_preset",
    "filament_settings_id": "filament_preset",
    "print_settings_id": "process_preset",
    "filament_type": "filament_type",
    "nozzle_diameter": "nozzle_diameter",
    "total filament used [g]": "filament_g",
    "filament used [g]": "filament_g",
    "total filament weight [g]": "filament_g",
    "estimated printing time (normal mode)": "time_text",
    "model printing time": "time_text",
    "total estimated time": "time_text",
    "post_process": "post_process",
    "total layer number": "layers",
    "total layers count": "layers",
    "curr_bed_type": "bed_type",
}


def _parse_duration(text):
    total = 0
    found = False
    for value, unit in re.findall(r"(\d+)\s*([dhms])", text or ""):
        total += int(value) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
        found = True
    return total if found else None


def _sum_numbers(text):
    values = re.findall(r"-?\d+(?:\.\d+)?", text or "")
    return round(sum(float(v) for v in values), 2) if values else None


def parse_gcode_meta(path, head_bytes=256 * 1024, tail_bytes=768 * 1024):
    """Read the slicer comments at the head and tail of a G-code file.

    OrcaSlicer writes the estimates in the header block and the full config dump at the end, so
    only those two regions are read; a 150 MB file costs the same as a 1 MB one."""
    size = os.path.getsize(path)
    with open(path, "rb") as handle:
        head = handle.read(min(size, head_bytes))
        tail = b""
        if size > head_bytes:
            handle.seek(max(head_bytes, size - tail_bytes))
            tail = handle.read()
    text = (head + b"\n" + tail).decode("utf-8", errors="replace")
    meta = {"size": size}
    for line in text.splitlines():
        if not line.startswith(";"):
            continue
        body = line[1:].strip()
        # The header packs two estimates on one line: "model printing time: 1h; total estimated time: 2h"
        parts = [body]
        if "total estimated time" in body and ";" in body:
            parts = [p.strip() for p in body.split(";")]
        for part in parts:
            sep = "=" if "=" in part and (":" not in part or part.index("=") < part.index(":")) else ":"
            if sep not in part:
                continue
            key, _, value = part.partition(sep)
            key = key.strip().lower()
            field = _META_KEYS.get(key)
            if field is None:
                continue
            value = value.strip().strip('"')
            if field == "time_text":
                # Prefer the total estimate over the model-only time when both exist.
                if key == "model printing time" and "time_text" in meta:
                    continue
                meta["time_text"] = value
            elif field == "filament_g":
                number = _sum_numbers(value)
                if number is not None and (key.startswith("total") or "filament_g" not in meta):
                    meta["filament_g"] = number
            elif field == "layers":
                digits = re.findall(r"\d+", value)
                if digits:
                    meta["layers"] = int(digits[0])
            else:
                meta[field] = value.split(";")[0].strip().strip('"') if field != "printer_model" else value
    meta["time_s"] = _parse_duration(meta.get("time_text"))
    meta["filaments"] = _filaments_used(text)
    return meta


def _config_list(text, key):
    match = re.search(r"^; %s = (.*)$" % re.escape(key), text, re.M)
    if not match:
        return []
    return [item.strip().strip('"') for item in match.group(1).strip().split(";")]


def _filaments_used(text):
    """Which filament slots the G-code actually extrudes with: [{slot, grams, color, preset, type}].

    Slot 1 is the printer's first toolhead. A plate assigned to the wrong slot prints in the wrong
    color, and nothing else in the slice summary shows it."""
    match = re.search(r"^; filament used \[g\] = (.*)$", text, re.M)
    if not match:
        return []
    grams = [float(value) if re.match(r"^-?\d+(\.\d+)?$", value.strip()) else 0.0 for value in match.group(1).split(",")]
    colors, presets, types = (_config_list(text, key) for key in ("filament_colour", "filament_settings_id", "filament_type"))
    used = []
    for index, amount in enumerate(grams):
        if amount > 0:
            used.append({"slot": index + 1, "grams": round(amount, 2),
                         "color": colors[index] if index < len(colors) else "",
                         "preset": presets[index] if index < len(presets) else "",
                         "type": types[index] if index < len(types) else ""})
    return used


def normalize_model(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def model_key(name):
    """Stable key for a printer type: 'Elegoo Centauri Carbon 2' and 'CentauriCarbon2' share one."""
    key = normalize_model(name)
    for vendor in ("elegoo", "snapmaker"):
        if key.startswith(vendor) and len(key) > len(vendor):
            key = key[len(vendor):]
    return key


def model_matches(gcode_model, printer_model):
    """True when G-code sliced for gcode_model may be sent to a printer of printer_model.

    Compared after dropping case, spaces and punctuation, and an "elegoo"/"snapmaker" vendor
    prefix, because the printers report e.g. "Centauri Carbon 2" or "CentauriCarbon2" while the
    presets say "Elegoo Centauri Carbon 2"."""
    a, b = normalize_model(gcode_model), normalize_model(printer_model)
    if not a or not b:
        return False
    for vendor in ("elegoo", "snapmaker"):
        if a.startswith(vendor):
            a = a[len(vendor):]
        if b.startswith(vendor):
            b = b[len(vendor):]
    return a == b


def safe_filename(name):
    name = os.path.basename(name or "").strip()
    # ASCII only: the Centauri Carbon 2 takes the name in a raw HTTP header, and the same name is
    # later sent back to start the print, so it must survive both trips byte for byte.
    name = re.sub(r"[^A-Za-z0-9_.+\- ()\[\]]", "_", name)
    name = re.sub(r"\s+", "_", name).strip("._")
    return name or "plate"


MODEL_SUFFIXES = (".gcode.3mf", ".gcode", ".3mf", ".stl", ".step", ".stp", ".obj", ".amf")


def plate_key(name):
    """A plate name reduced for matching: 'Fixed Lanai_Lighting_Clip_Standard v3_2.stl' and
    'fixed lanai lighting clip standard v3.2' give the same key. Case, spaces, _ - . and the model
    file's extension do not count; the digits do, so v3.2 and v3.3 stay different."""
    return re.sub(r"[^0-9a-z]+", "", strip_model_suffix(name).lower())


SEND_BATCH_GAP_S = 1800     # sends of one plate this close together are one batch (one send to several printers)


def send_index(runs):
    """plate_key -> sorted start times of the runs, for send_batches."""
    index = {}
    for run in runs:
        key = plate_key(run.get("item") or part_name(run.get("file", "")))
        if len(key) >= 3:
            index.setdefault(key, []).append(float(run.get("started_at") or 0))
    for times in index.values():
        times.sort()
    return index


def send_batches(index, name, before=None):
    """How many separate times a plate of this name was sent from Farm Send, before the time given.
    One send to five printers is one time. index: from send_index."""
    count, last = 0, None
    for at in index.get(plate_key(name), ()):
        if before is not None and at >= before:
            break
        if last is None or at - last > SEND_BATCH_GAP_S:
            count += 1
        last = at
    return count


def library_match(entries, name, model):
    """The library plate for this printer model that looks like the plate named, or None. A plate saved
    from 0.6.10 on remembers the name it was sliced under; an older one is matched by its library name,
    which the user may have written around the part name ("U1 Regular Clips Fixed Lanai Clip v3.2")."""
    key = plate_key(name)
    if len(key) < 3:
        return None
    found = None
    for entry in entries:
        if not model_matches(entry.get("printer_model"), model):
            continue
        source, item = plate_key(entry.get("source") or ""), plate_key(entry.get("item") or "")
        if source:
            hit = source == key
        else:
            hit = item == key or (len(key) >= 10 and key in item)
        if hit and (found is None or (entry.get("saved_at") or 0) > (found.get("saved_at") or 0)):
            found = entry
    return found


def strip_model_suffix(name):
    """'bracket.stl' -> 'bracket': object names carry the extension of the file they came from.
    OrcaSlicer also numbers copies of an object after the extension ('bracket.stl_2')."""
    name = (name or "").strip()
    copy = re.match(r"^(.+?)\.(?:stl|3mf|step|stp|obj|amf)_\d+$", name, re.IGNORECASE)
    if copy:
        return copy.group(1)
    for suffix in MODEL_SUFFIXES:
        if name.lower().endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def job_filename(base, when=None, ext=".gcode"):
    """base + '_YYYYMMDD-HHMMSS' + ext, so two sends of the same plate never overwrite each other."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(when))
    stem = safe_filename(strip_model_suffix(base))
    return "%s_%s%s" % (stem[:80], stamp, ext)


def file_md5(path):
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def host_of(address):
    """Accept '192.168.0.5', '192.168.0.5:7125' or 'http://192.168.0.5/' and return host[:port]."""
    address = (address or "").strip()
    if "://" in address:
        address = urllib.parse.urlsplit(address).netloc
    return address.strip("/")


# --------------------------------------------------------------------------------------
# HTTP helper
# --------------------------------------------------------------------------------------

def _split_url(url):
    parts = urllib.parse.urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return parts.hostname, parts.port or 80, path


def http_request(url, method="GET", data=None, headers=None, timeout=6):
    """One plain-HTTP request through http.client. urllib is avoided on purpose: OrcaSlicer's
    plugin audit keys a urllib grant on the full URL, while a connection is keyed on the host."""
    host, port, path = _split_url(url)
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        send_headers = {"Accept": "application/json"}
        send_headers.update(headers or {})
        if data is not None:
            send_headers.setdefault("Content-Length", str(len(data)))
        started = time.monotonic()
        connection.request(method, path, body=data, headers=send_headers)
        response = connection.getresponse()
        raw = response.read()
        if _debug_sink is not None:
            debug("http", "%s %s:%s%s -> %d, sent %d bytes, got %d bytes in %d ms: %s" % (
                method, host, port, path, response.status, len(data or b""), len(raw),
                (time.monotonic() - started) * 1000, debug_reply(raw[:16384]) if raw else "-"))
        return response.status, raw
    except PermissionError:
        raise
    except (socket.timeout, TimeoutError):
        debug("http", "%s %s:%s%s -> timed out after %s s" % (method, host, port, path, timeout))
        raise FarmError("Cannot reach printer: timed out")
    except (OSError, http.client.HTTPException) as error:
        debug("http", "%s %s:%s%s -> %s" % (method, host, port, path, debug_trace()))
        # Refused or unreachable means the connection never opened, so the request never left.
        kind = NotStarted if getattr(error, "errno", None) in _NEVER_CONNECTED else FarmError
        raise kind("Cannot reach printer: %s" % (getattr(error, "strerror", None) or error))
    finally:
        connection.close()


def http_json(url, method="GET", data=None, headers=None, timeout=6):
    status, raw = http_request(url, method, data, headers, timeout)
    if status in (401, 403):
        raise FarmError("Access denied (HTTP %d). Check the access code or API key." % status)
    if status >= 300:
        detail = raw[:200].decode("utf-8", errors="replace").strip()
        if detail.startswith("<"):
            detail = ""
        try:
            detail = json.loads(raw.decode("utf-8", errors="replace")).get("error", {}).get("message", detail)
        except (ValueError, AttributeError):
            pass
        raise FarmError("HTTP %d from printer%s" % (status, (": " + str(detail)) if detail else ""))
    try:
        value = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        return value if isinstance(value, dict) else {}
    except ValueError:
        raise FarmError("Printer sent an unreadable reply (HTTP %d)" % status)


# --------------------------------------------------------------------------------------
# Minimal websocket JSON-RPC call (RFC 6455, text frames): some Moonraker methods are not
# offered over HTTP at all
# --------------------------------------------------------------------------------------

MAX_REPLY_BYTES = 4 * 1024 * 1024    # no printer reply this plugin reads is anywhere near this
MAX_WS_FRAMES = 2000                 # unrelated notifications tolerated while waiting for one reply


# --------------------------------------------------------------------------------------
# Debug log: off by default, switched on in Settings for DEBUG_LOG_HOURS, for trouble reports
# --------------------------------------------------------------------------------------
#
# The log is meant to be pasted into a public issue, and this farm prints personalised orders whose
# file and part names carry customers' names. So it works by ALLOW-LIST: what a printer sends is passed
# through sanitize_json(), which keeps numbers, true/false and a short list of known-safe text fields,
# and replaces every other text value. Farm Send's own lines are built from safe parts only: printer
# numbers (P1, P2...), codes of file names, states and numbers. redact() then scrubs the whole line a
# second time, for anything that slipped through.

DEBUG_LOG_FILE = "farm_send_debug.log"
DEBUG_SALT_FILE = "farm_send_debug_salt"
DEBUG_LOG_MAX = 1024 * 1024        # bytes per file; one previous file is kept, so 2 MB at most
DEBUG_LOG_HOURS = 24               # it switches itself off after this, so it is never left on for weeks
DEBUG_TEXT_MAX = 900               # characters of one line kept, counted AFTER redaction
_debug_sink = None

# Text values a printer sends that are safe to keep: states, result codes and versions. Matched without
# regard to case. Anything not listed is replaced, however harmless it looks.
_SAFE_TEXT_KEYS = frozenset(k.lower() for k in (
    "state", "status", "print_state", "result", "code", "success",
    "firmwareversion", "protocolversion", "firmware_version", "software_version", "klipper_version",
    "brandname", "model", "printer_model", "machine_model", "method", "jsonrpc", "type", "action",
    "Cmd", "Topic", "error_code", "level", "filament_color", "filament_type", "color", "material", "storage_media",
    "print_layout", "ota_version"))
# Keys whose text value is a file or path: kept as a code, with the file type, so lines about one file match.
_FILE_KEYS = frozenset(k.lower() for k in (
    "filename", "file", "filepath", "path", "url", "gcode_name", "thumbnail", "file_name", "current_file",
    "remote", "name_file"))
_VERSIONISH = re.compile(r"^[Vv]?\d+(\.\d+){1,3}([-+.][0-9A-Za-z]{1,12})?$")
_SHORT_CODE = re.compile(r"^[A-Za-z0-9_.:-]{0,12}$")        # "ok", "idle", "000000", "standby"
_STATEISH = re.compile(r"^[A-Za-z_]{1,24}$")       # one word: "printing", "standby", "complete"
_HEXCOLOR = re.compile(r"^#?[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")
_COLOR_KEYS = frozenset(("filament_color", "color"))

_SECRET_FIELD = re.compile(
    r"""(?i)((?<![a-z0-9_])["']?(?:access[_-]?code|lan[_-]?code|api[_-]?key|x-api-key|password|passwd|pin|token|"""
    r"""secret|serial|serial[_-]?number|sn|mainboard[_-]?id|mainboard[_-]?ip|mac|mac[_-]?address|client[_-]?id|"""
    r"""username|user|user[_-]?name|key|name|display[_-]?name|device[_-]?name|plate[_-]?name|object[_-]?name|"""
    r"""current[_-]?object|excluded[_-]?objects|objects|folder|machine[_-]?name|host|host[_-]?name|ssid|wifi|"""
    r"""email|owner|nickname|item|part|label|object)["']?\s*[:=]\s*)("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\[[^\]]*\]|[^,;}\]|&\n"']+)""")
_FILE_FIELD = re.compile(
    r"""(?i)((?<![a-z0-9_])["']?(?:file[_-]?name|file|filepath|path|url|gcode[_-]?name|thumbnail|remote|current[_-]?file)"""
    r"""["']?\s*[:=]\s*)("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""")
_FILE = re.compile(r"(?i)(?<![<\w%-])[^\s\"'/\\|<>:=,{}()\[\]&?]+\.(gcode|3mf|stl|step|stp|obj|amf|mp4|jpe?g|png|zip)\b(?!>)")
_TOPIC_ID = re.compile(r"(?i)\b(sdcp/[a-z]+/|elegoo/|device/)[0-9a-z_-]{6,}")
_LONG_TOKEN = re.compile(r"(?<![A-Za-z0-9+=_-])(?=[A-Za-z0-9+=_-]*\d)[A-Za-z0-9+=_-]{20,}(?![A-Za-z0-9+=_-])")
_BASE64 = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")
# Quoted text holding a file name ('/x/Kate gift.gcode' in an error message): coded whole, spaces and all.
# After a "/" or "\\" a file name runs to its extension, spaces included ("gcodes/Sarah Jones keychain.gcode").
_PATH_FILE = re.compile(r"(?i)(?<=[/\\])[^/\\\n\"'<>|]{1,160}?\.(gcode|3mf|stl|step|stp|obj|amf|mp4|jpe?g|png|zip)\b(?!>)")
_QUOTED_FILE = re.compile(r"""(["'])([^"'\n]{0,300}?\.(?:gcode|3mf|stl|step|stp|obj|amf|mp4|jpe?g|png|zip))\1""", re.I)
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
# Five or more groups, or a "::" form: a time of day (12:30:45) has only three.
_IPV6 = re.compile(r"(?i)(?<![0-9a-z:])\[?(?:(?:[0-9a-f]{1,4}:){4,7}[0-9a-f]{1,4}"
                   r"|(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?)"
                   r"(?:%\w+)?\]?(?![0-9a-z:])")
_MAC = re.compile(r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![0-9a-f:])")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_HOSTNAME = re.compile(r"(?i)\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.(?:local|lan|home|internal|localdomain)\b")
_HOME = re.compile(r"(?i)(?:[a-z]:)?(?:\\\\|\\|/)+(?:users|home|documents and settings)(?:\\\\|\\|/)+[^\\/\"'\n]+")


_debug_code = None


def set_debug_sink(sink, code=None):
    """sink(event, text) receives every debug message; None stops them. code(name) turns a file name
    into its short code for sanitize_json. One per OrcaSlicer window."""
    global _debug_sink, _debug_code
    _debug_sink, _debug_code = sink, code


def debug_reply(raw):
    """A printer's reply or message, sanitized for the log (see sanitize_json). Empty when the log is
    off, so callers pay nothing; never raises, so a strange reply can never break a send."""
    if _debug_sink is None:
        return ""
    try:
        return debug_json(raw, _debug_code or (lambda name: "<file>"))
    except Exception:          # RecursionError on deep nesting, or anything else odd
        return "<%d bytes, unreadable>" % len(raw or b"")


def debug(event, text=""):
    """Record one thing for the debug log, if it is on. Never raises and costs nothing when off."""
    sink = _debug_sink
    if sink is None:
        return
    try:
        sink(event, text)
    except Exception:
        pass


# Farm Send's own wording for why a printer stopped or what it is doing. Anything a debug line would show as
# a reason or a status that is not built from these is treated as the printer's own text and hidden.
_MATERIAL = r"(?: \([A-Za-z0-9+.\-]{1,12}\))?"           # "(PETG)" from _with_material: one short token
_OWN_PATTERNS = (r"toolhead \d{1,2}%s ran out of filament" % _MATERIAL,
                 r"filament tangled on toolhead \d{1,2}%s" % _MATERIAL,
                 r"idle \(error -?\d+(?:, -?\d+)*\)")
_OWN_FIXED = ("the print failed", "my mistake", "other reason",                 # Bed cleared answers
              "idle", "idle (last print complete)", "idle (last print cancelled)", "printing", "paused",
              "error", "unknown", "busy", "stopped on error", "offline")
_PRINTER_ERROR_NUMBERS = re.compile(r"\(error (-?\d+|\?)-(-?\d+|\?)-(-?\d+|\?)\)\.?$")
_own_phrases = None


def _own_reason(text):
    """True when text is wholly Farm Send's own wording (case and a final period ignored)."""
    global _own_phrases
    if _own_phrases is None:
        _own_phrases = frozenset(p.lower() for p in _OWN_FIXED + tuple(U1_CAMERA_REASONS.values())
                                 + tuple(CC2_STATUS_TEXT.values()) + tuple(CC1_PRINT_TEXT.values()))
    text = text.strip().rstrip(".").lower()
    if text in _own_phrases or any(re.fullmatch(p, text) for p in _OWN_PATTERNS):
        return True
    warning = re.fullmatch(r"idle \(warning: (.+)\)", text)
    parts = (warning.group(1) if warning else text).split("; ")
    cc2 = {v.lower() for v in CC2_EXCEPTIONS.values()}
    return all(re.fullmatch(r"code -?\d+", part) or
               (re.fullmatch(r"(.+) \(code \d+\)", part) and re.fullmatch(r"(.+) \(code \d+\)", part).group(1) in cc2)
               for part in parts)


def debug_printer_text(text):
    """A reason or status text for the debug log. Kept only when it is Farm Send's own wording
    ("toolhead 2 (PETG) ran out of filament", "filament ran out (code 109)", "Idle (last print complete)",
    a Bed cleared answer); anything else came from the printer (an unknown U1 exception, a Klipper error or
    state message, a state word Farm Send does not know) and could name a macro, file or folder, so only its
    length stays, plus the U1 error numbers, which moonraker_reason writes as digits only. "Error: " and
    "Klipper: " are Farm Send's own prefixes and are kept. An allow-list on purpose: a new kind of reason is
    hidden until it is added here, never shown by accident."""
    text = str(text or "")
    if not text or _own_reason(text):
        return text
    prefix = next((p for p in ("Error: ", "Klipper: ") if text.startswith(p)), "")
    numbers = _PRINTER_ERROR_NUMBERS.search(text)
    return "%sprinter text (%d chars)%s" % (prefix, len(text) - len(prefix),
                                           (" (error %s-%s-%s)" % numbers.groups()) if numbers else "")


def debug_on():
    """True when a debug sink is set; callers use it to skip building costly messages."""
    return _debug_sink is not None


def sanitize_json(value, code, key=""):
    """A copy of a printer's JSON with every text value not known to be safe replaced. code(text)
    turns a file name into a short code. Numbers, true/false and null are kept: they are what a
    trouble report needs (states, layers, temperatures, error and ack codes)."""
    if isinstance(value, dict):
        return {str(k): sanitize_json(v, code, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json(v, code, key) for v in value[:50]] + (["...%d more" % (len(value) - 50)] if len(value) > 50 else [])
    if not isinstance(value, str):
        return value
    lowered = key.lower()
    if lowered in _FILE_KEYS:
        return code(value) if value else ""
    if lowered in _COLOR_KEYS:
        return value if _HEXCOLOR.match(value) else "<text:%d>" % len(value)
    if lowered in _SAFE_TEXT_KEYS and (_STATEISH.match(value) or _SHORT_CODE.match(value) or _VERSIONISH.match(value)):
        return value
    if lowered == "topic":
        return _TOPIC_ID.sub(lambda m: m.group(1) + "<id>", value)
    if _VERSIONISH.match(value) or (len(value) <= 8 and re.match(r"^[0-9.+-]*$", value)):
        return value
    return "<text:%d>" % len(value)


def debug_json(raw, code):
    """Printer reply bytes or text, as safe text for the log: parsed and sanitized when it is JSON
    (with or without a number before it, as some Centauri firmware sends), else only its length."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    text = str(raw or "")
    stripped = re.sub(r"^\d+(?=[\[{])", "", text.strip())
    try:
        return json.dumps(sanitize_json(json.loads(stripped), code), separators=(",", ":"), ensure_ascii=False)
    except ValueError:
        if text.strip() in ("ping", "pong", "ok", ""):
            return text.strip()
        return "<%d bytes, not JSON>" % len(text)


def debug_trace():
    """The current exception for the log: where it happened in Farm Send's code and its type. Its message
    can carry file or part names, so it is scrubbed by redact() like everything else."""
    import traceback as _traceback
    kind, error, trace = sys.exc_info()
    frames = ["%s:%d %s" % (os.path.basename(f.filename), f.lineno, f.name) for f in _traceback.extract_tb(trace)][-6:]
    return "%s: %s [%s]" % (getattr(kind, "__name__", "Error"), error, " < ".join(reversed(frames)))


class DebugLog:
    """A small log file in the plugin's storage folder, shared by every OrcaSlicer window.

    redact() is the second layer over sanitize_json() and the safe-parts rule for Farm Send's own lines.
    Removed or replaced: saved access codes and API keys; printer names and addresses (P1, P2, ... by
    their order in the panel); other IPv4/IPv6/MAC addresses and local host names; e-mail addresses;
    home folders in paths; values of fields naming a person, device, network, credential, part or folder;
    device ids in message topics and long tokens; and file, part, item, folder and toolhead names, which
    can carry a customer's name: each becomes a short code, the same every time on this computer (salted,
    so a guessed name cannot be confirmed from the code), so lines about one file can still be matched up.
    The log never leaves the computer by itself."""

    def __init__(self, folder, window=""):
        self.folder = folder
        self.path = os.path.join(folder, DEBUG_LOG_FILE)
        self.window = window or "-"
        self.until = 0.0
        self._lock = threading.Lock()
        self._swaps = []          # (compiled whole-word pattern, replacement), longest first
        self._salt = None
        self._last = {}           # what each kind of message said last, and how often it repeated since

    def enabled(self, now=None):
        return (time.time() if now is None else now) < self.until

    def _salt_value(self):
        if self._salt is None:
            path = os.path.join(self.folder, DEBUG_SALT_FILE)
            try:
                with open(path, "r", encoding="ascii") as handle:
                    salt = handle.read().strip()
                if not re.fullmatch(r"[0-9a-f]{32}", salt):
                    raise ValueError
            except (OSError, ValueError):
                salt = uuid.uuid4().hex
                try:
                    write_private(path, salt)
                except OSError:
                    pass
            self._salt = salt
        return self._salt

    def code_of(self, text):
        digest = hashlib.sha256((self._salt_value() + "\n" + str(text)).encode("utf-8", errors="replace"))
        return digest.hexdigest()[:6]

    def file_code(self, name):
        """A file or path as <file-1a2b3c.gcode>: its type kept, its name replaced."""
        name = str(name or "")
        match = re.search(r"\.([A-Za-z0-9]{1,5})$", name)
        return "<file-%s%s>" % (self.code_of(name), ("." + match.group(1).lower()) if match else "")

    def set_context(self, printers, names=(), secrets=()):
        """What to remove from every line. printers: the saved printers, in panel order. names: part,
        item, folder, order and toolhead names. secrets: anything else that must never be written."""
        key = (tuple((p.get("name"), p.get("address"), p.get("access_code"), p.get("api_key")) for p in printers),
               tuple(sorted(str(n) for n in names if n)), tuple(str(v) for v in secrets if v))
        if key == getattr(self, "_context_key", None):
            return
        self._context_key = key
        swaps = []

        def add(value, replacement, minimum):
            value = str(value or "").strip()
            if len(value) < minimum or (value.isdigit() and len(value) < 6):
                return
            swaps.append((value, replacement))

        for number, printer in enumerate(printers, 1):
            label = "P%d" % number
            for field in ("access_code", "api_key"):
                add(printer.get(field), "<hidden>", 4)
            address = host_of(printer.get("address") or "")
            add(address, label, 3)
            if address.count(":") == 1:
                add(address.rsplit(":", 1)[0], label, 3)
            add(printer.get("name"), label, 2)
        for name in names:
            add(name, "<name-%s>" % self.code_of(str(name).strip().lower()), 2)
        for value in secrets:
            add(value, "<hidden>", 4)
        swaps.sort(key=lambda pair: len(pair[0]), reverse=True)
        self._swaps = [(re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])"), replacement)
                       for value, replacement in swaps]

    def redact(self, text):
        # Not URL-decoded on purpose: an encoded name ("Sarah%20Jones.gcode") stays one token and is coded whole.
        text = str(text)
        text = _HOME.sub("~", text)
        for pattern, replacement in self._swaps:           # known names first: before files are coded
            text = pattern.sub(replacement, text)
        text = _FILE_FIELD.sub(lambda m: m.group(1) + '"%s"' % self.file_code(m.group(2)[1:-1]), text)
        text = _QUOTED_FILE.sub(lambda m: m.group(1) + self.file_code(m.group(2)) + m.group(1), text)
        text = _PATH_FILE.sub(lambda m: self.file_code(m.group(0)), text)
        text = _FILE.sub(lambda m: self.file_code(m.group(0)), text)
        text = _EMAIL.sub("<email>", text)
        text = _SECRET_FIELD.sub(lambda m: m.group(1) + ('"<hidden>"' if m.group(2)[:1] in "\"'[" else "<hidden>"), text)
        text = _TOPIC_ID.sub(lambda m: m.group(1) + "<id>", text)
        text = _MAC.sub("<mac>", text)
        text = _IPV4.sub("<ip>", text)
        text = _IPV6.sub("<ip6>", text)
        text = _HOSTNAME.sub("<host>", text)
        text = _BASE64.sub("<data>", text)
        return _LONG_TOKEN.sub("<id>", text)

    def write(self, event, text="", now=None):
        now = time.time() if now is None else now
        if not self.enabled(now):
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + ".%03d" % int((now % 1) * 1000)
        # Redacted BEFORE it is cut, so a name cut in half is never written.
        line = self.redact("%s %s" % (event, text)).replace("\r", " ").replace("\n", " | ")
        if len(line) > DEBUG_TEXT_MAX:
            line = line[:DEBUG_TEXT_MAX] + "...(%d more)" % (len(line) - DEBUG_TEXT_MAX)
        # Status checks repeat the same answer every few seconds. A repeat is counted, not written, so
        # the 2 MB hold hours of changes instead of minutes of the same reply.
        same = re.sub(r"\b\d+ ms\b|\d{9,}(\.\d+)?|\b\d{5,}\.\d+", "#", line)
        key = re.split(r" -> |\{", same, 1)[0][:160]        # the question (request or topic), not the answer
        with self._lock:
            last = self._last.get(key)
            if last is not None and last[0] == same:
                last[1] += 1
                return
            repeated = last[1] if last is not None else 0
            if len(self._last) > 500:
                self._last.clear()
            self._last[key] = [same, 0]
        if repeated:
            line += " (the previous answer repeated %d more time%s)" % (repeated, "" if repeated == 1 else "s")
        data = ("%s %s %s\n" % (stamp, self.window, line)).encode("utf-8", errors="replace")
        with self._lock:
            try:
                try:
                    if os.path.getsize(self.path) + len(data) > DEBUG_LOG_MAX:
                        os.replace(self.path, self.path + ".1")
                except OSError:
                    pass
                # Owner-only from the start, like the printer file; appended through a call that names it.
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                try:
                    os.write(fd, data)
                finally:
                    os.close(fd)
            except OSError:
                pass        # a log that cannot be written must never break a print

    def size(self):
        total = 0
        for path in (self.path, self.path + ".1"):
            try:
                total += os.path.getsize(path)
            except OSError:
                pass
        return total

    def tail(self, lines=300):
        """The newest lines, oldest first, across the current and the previous file."""
        found = []
        for path in (self.path, self.path + ".1"):
            try:
                with open(path, "rb") as handle:
                    found = handle.read().decode("utf-8", errors="replace").splitlines() + found
            except OSError:
                pass
            if len(found) >= lines:
                break
        return found[-lines:]

    def clear(self):
        with self._lock:
            for path in (self.path, self.path + ".1"):
                try:
                    os.remove(path)
                except OSError:
                    pass


class RpcError(Exception):
    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code = code


def websocket_rpc(address, method, params, timeout=20, path="/websocket"):
    """Open a websocket, make one JSON-RPC call, return its result, close."""
    host, _, port = address.partition(":")
    request_id = 4242
    try:
        sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
    except PermissionError:
        raise
    except (socket.timeout, TimeoutError):
        raise NotStarted("Cannot reach printer: timed out")       # no connection: nothing was sent
    except OSError as error:
        raise NotStarted("Cannot reach printer: %s" % (error.strerror or error))
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        sock.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, key)).encode("ascii"))
        deadline = time.monotonic() + timeout
        buffer = b""

        def fill(count):
            nonlocal buffer
            while len(buffer) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout()
                sock.settimeout(remaining)
                chunk = sock.recv(65536)
                if not chunk:
                    raise FarmError("Printer closed the connection")
                buffer += chunk

        while b"\r\n\r\n" not in buffer:
            if len(buffer) > 65536:
                raise FarmError("Printer sent an oversized reply")
            fill(len(buffer) + 1)
        head, _, buffer = buffer.partition(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n")[0] + b" ":
            raise RpcError(-32601, "Printer does not offer a websocket API")
        payload = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}).encode("utf-8")
        debug("ws", "%s:%s%s send %s" % (host, port or 80, path, debug_reply(payload)))
        mask = os.urandom(4)
        size = len(payload)
        if size < 126:
            frame = bytes([0x81, 0x80 | size])
        elif size < 65536:
            frame = bytes([0x81, 0x80 | 126]) + struct.pack("!H", size)
        else:
            frame = bytes([0x81, 0x80 | 127]) + struct.pack("!Q", size)
        sock.sendall(frame + mask + bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload)))
        message = bytearray()
        for _ in range(MAX_WS_FRAMES):
            fill(2)
            final, opcode, length = buffer[0] & 0x80, buffer[0] & 0x0F, buffer[1] & 0x7F
            offset = 2
            if length == 126:
                fill(4)
                length, offset = struct.unpack("!H", buffer[2:4])[0], 4
            elif length == 127:
                fill(10)
                length, offset = struct.unpack("!Q", buffer[2:10])[0], 10
            # The length comes from the peer. Refuse before reading, so a hostile or broken device
            # cannot make the plugin buffer gigabytes inside OrcaSlicer.
            if length > MAX_REPLY_BYTES or len(message) + length > MAX_REPLY_BYTES:
                raise FarmError("Printer sent an oversized reply")
            fill(offset + length)
            data, buffer = buffer[offset:offset + length], buffer[offset + length:]
            if opcode == 8:
                raise FarmError("Printer closed the connection")
            if opcode not in (0, 1):
                continue        # ping/pong/binary: nothing this one-shot call needs
            message += data
            if not final:
                continue
            try:
                reply = json.loads(bytes(message).decode("utf-8", errors="replace"))
            except ValueError:
                reply = None
            message = bytearray()
            if not isinstance(reply, dict) or reply.get("id") != request_id:
                continue        # status notifications the printer pushes to every client
            debug("ws", "%s:%s%s reply %s" % (host, port or 80, path, debug_reply(json.dumps(reply)[:16384])))
            if "error" in reply:
                error = reply["error"] if isinstance(reply["error"], dict) else {}
                raise RpcError(error.get("code", -1), str(error.get("message", "printer error")))
            return reply.get("result")
        raise FarmError("Printer did not answer the request")
    except PermissionError:
        raise
    except (socket.timeout, TimeoutError):
        raise FarmError("Printer did not answer in time")
    except (FarmError, RpcError):
        raise
    except OSError as error:
        raise FarmError("Lost connection to printer: %s" % (error.strerror or error))
    finally:
        try:
            sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------------------
# Minimal MQTT 3.1.1 client (QoS 0/1, no TLS): all the CC2 needs
# --------------------------------------------------------------------------------------

def _mqtt_str(text):
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def _mqtt_len(length):
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        out.append(byte | (0x80 if length else 0))
        if not length:
            return bytes(out)


class MiniMqtt:
    def __init__(self, host, port=1883, username=None, password=None, client_id=None, timeout=6):
        self.host, self.port = host, port
        self.username, self.password = username, password
        self.client_id = client_id or ("fs" + uuid.uuid4().hex[:8])
        self.timeout = timeout
        self.sock = None
        self._packet_id = 0
        self._buffer = b""

    def connect(self):
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except PermissionError:
            raise
        except (socket.timeout, TimeoutError):
            raise FarmError("Cannot reach printer: timed out")
        except OSError as error:
            raise FarmError("Cannot reach printer: %s" % (error.strerror or error))
        flags = 0x02
        payload = _mqtt_str(self.client_id)
        if self.username is not None:
            flags |= 0x80
            payload += _mqtt_str(self.username)
        if self.password is not None:
            flags |= 0x40
            payload += _mqtt_str(self.password)
        body = _mqtt_str("MQTT") + bytes([4, flags]) + struct.pack("!H", 60) + payload
        self._send(0x10, body)
        try:
            kind, data = self._read_packet(self.timeout)
        except (socket.timeout, TimeoutError):
            raise FarmError("Printer did not answer the MQTT connection")
        except PermissionError:
            raise
        except OSError as error:
            raise FarmError("Lost connection to printer: %s" % (error.strerror or error))
        if kind != 0x20 or len(data) < 2:
            raise FarmError("Printer refused the MQTT connection")
        if data[1] != 0:
            if data[1] in (4, 5):
                raise FarmError("Access denied. Check the access code.")
            raise FarmError("Printer refused the MQTT connection (code %d)" % data[1])

    def close(self):
        if self.sock is not None:
            try:
                self.sock.sendall(b"\xe0\x00")
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _next_id(self):
        self._packet_id = self._packet_id % 65535 + 1
        return self._packet_id

    def _send(self, header, body):
        try:
            self.sock.sendall(bytes([header]) + _mqtt_len(len(body)) + body)
        except OSError as error:
            raise FarmError("Lost connection to printer: %s" % error)

    def subscribe(self, topic):
        self._send(0x82, struct.pack("!H", self._next_id()) + _mqtt_str(topic) + b"\x01")

    def publish(self, topic, payload):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        debug("mqtt", "%s publish %s %s" % (self.host, topic, debug_reply(payload)))
        self._send(0x32, _mqtt_str(topic) + struct.pack("!H", self._next_id()) + payload)

    def _recv_exact(self, count, deadline):
        while len(self._buffer) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout()
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise FarmError("Printer closed the connection")
            self._buffer += chunk
        out, self._buffer = self._buffer[:count], self._buffer[count:]
        return out

    def _read_packet(self, timeout):
        deadline = time.monotonic() + timeout
        header = self._recv_exact(1, deadline)[0]
        length, shift = 0, 0
        while True:
            byte = self._recv_exact(1, deadline)[0]
            length |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            shift += 7
        if length > MAX_REPLY_BYTES:
            raise FarmError("Printer sent an oversized reply")
        return header & 0xF0, (self._recv_exact(length, deadline) if length else b"")

    def read_message(self, timeout):
        """Return (topic, payload_bytes) for the next PUBLISH, or None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                # Re-read the fixed header byte ourselves: QoS lives in its low nibble.
                first = self._recv_exact(1, time.monotonic() + remaining)[0]
            except socket.timeout:
                return None
            except OSError as error:
                raise FarmError("Lost connection to printer: %s" % error)
            hard_deadline = time.monotonic() + self.timeout
            try:
                length, shift = 0, 0
                while True:
                    byte = self._recv_exact(1, hard_deadline)[0]
                    length |= (byte & 0x7F) << shift
                    if not byte & 0x80:
                        break
                    shift += 7
                if length > MAX_REPLY_BYTES:
                    raise FarmError("Printer sent an oversized reply")
                data = self._recv_exact(length, hard_deadline) if length else b""
            except socket.timeout:
                raise FarmError("Printer stopped responding")
            except OSError as error:
                raise FarmError("Lost connection to printer: %s" % error)
            if first & 0xF0 != 0x30:
                continue
            qos = (first >> 1) & 0x03
            topic_len = struct.unpack("!H", data[:2])[0]
            topic = data[2:2 + topic_len].decode("utf-8", errors="replace")
            offset = 2 + topic_len
            if qos:
                packet_id = data[offset:offset + 2]
                offset += 2
                if qos == 1:
                    self._send(0x40, packet_id)
            if _debug_sink is not None:
                debug("mqtt", "%s message %s %s" % (self.host, topic, debug_reply(data[offset:offset + 16384])))
            return topic, data[offset:]


# --------------------------------------------------------------------------------------
# Elegoo Centauri Carbon 2
# --------------------------------------------------------------------------------------

CC2_STATUS = {
    -1: "offline", 0: "busy", 1: "idle", 2: "printing", 3: "busy", 4: "busy", 5: "busy", 6: "busy", 7: "busy",
    8: "busy", 9: "busy", 10: "busy", 11: "busy", 12: "busy", 13: "busy", 14: "error", 15: "busy", 16: "busy",
    17: "busy",
}
CC2_STATUS_TEXT = {
    0: "Initializing", 1: "Idle", 2: "Printing", 3: "Loading filament", 4: "Unloading filament",
    5: "Auto leveling", 6: "PID calibration", 7: "Resonance test", 8: "Self check", 9: "Upgrading",
    10: "Homing", 11: "Receiving file", 12: "Building time-lapse", 13: "Extruding", 14: "Emergency stop",
    15: "Power-loss resume", 16: "Upgrading component", 17: "Foreign object detection",
}
CC2_GET_BASIC_INFO = 1002
CC2_START_PRINT = 1020
CC2_GET_FILE_LIST = 1044
CC2_GET_CANVAS = 2005     # the rolls in the Canvas unit
CC2_GET_HISTORY = 1036    # the last prints, each with the state of its time-lapse
CC2_DELETE_HISTORY = 1038
CC2_FRAME_LIMIT = 3000    # frames asked to be removed when the print's layer count is unknown
CC2_FRAME_SLACK = 5       # frames past the layer count, in case the printer takes a few more
CC2_FRAME_BATCH = 50
# The printer keeps G-code in /opt/usr/gcode/local, finished videos in /opt/usr/video and the
# frames of each print in /opt/usr/picture/<name>/0000.jpeg. Its delete-file command does not keep
# to the G-code folder, which is the only way to reach the other two over the network. Verified
# on two printers on 2026-11-21; a firmware update may close it.
CC2_VIDEO_PATH = "../../video/%s.mp4"
CC2_FRAME_PATH = "../../picture/%s/%04d.jpeg"
CC2_GET_FILE_DETAIL = 1046
CC2_DELETE_FILE = 1047
CC2_DELETE_BATCH = 10      # files per delete request
CC2_MAX_LISTED = 5000      # stop paging a list that never ends
CC2_MANY_FILES = 250       # uploads began failing (error 9002) on printers holding 355 and 516 files
CC2_ERR_BED_MESH_MISSING = 1026
CC2_ERRORS = {
    109: "filament runout", 1000: "access code rejected", 1003: "invalid parameter", 1004: "the printer could not write the file",
    1009: "the printer is busy", 1014: "the printer rejected the G-code file as invalid", 1021: "the file is not on the printer",
    1026: "bed mesh data is missing", 1036: "a printer module upgrade is not finished",
    9000: "upload offset mismatch", 9001: "the printer could not open the file for writing", 9002: "the printer could not write the file",
    9004: "checksum mismatch after upload", 9007: "the printer's upload folder is missing", 9010: "the printer could not replace a file of the same name",
}


class ElegooCC2:
    kind = KIND_CC2

    def __init__(self, address, access_code="", timeout=6, mqtt_port=1883):
        self.address = host_of(address)
        self.host = self.address.split(":")[0]
        self.token = access_code or "123456"
        self.timeout = timeout
        self.mqtt_port = int(mqtt_port or 1883)
        self._sn = None

    # -- HTTP -------------------------------------------------------------------------
    def system_info(self):
        url = "http://%s/system/info?X-Token=%s" % (self.address, urllib.parse.quote(self.token))
        reply = http_json(url, headers={"X-Token": self.token, "Accept": "application/json"}, timeout=self.timeout)
        if reply.get("error_code", -1) != 0:
            raise FarmError("Printer returned an error: %s (%s)" % (reply.get("message", "unknown"), reply.get("error_code")))
        info = reply.get("system_info") or {}
        if not info.get("sn"):
            raise FarmError("Printer did not report a serial number")
        self._sn = info["sn"]
        return info

    def serial(self):
        if not self._sn:
            self.system_info()
        return self._sn

    def identify(self):
        info = self.system_info()
        return {"model": info.get("machine_model", ""), "name": info.get("hostname", ""), "serial": info.get("sn", ""),
                "firmware": (info.get("software_version") or {}).get("ota_version", "")}

    def upload(self, path, filename, progress=None, cancelled=None):
        """Send the file in 1 MB pieces over ONE kept-open connection, as OrcaSlicer's own ElegooLink
        client does. The printer answers HTTP 429 once a few connections arrive within seconds, so a
        connection per piece fails on any plate larger than about 3 MB (seen on a 23 MB plate; the
        same plate took 6 s over one connection). A 429 or a dropped connection is retried on a new
        connection after a pause, resending the same piece."""
        filename = safe_filename(filename)
        size = os.path.getsize(path)
        if size <= 0:
            raise FarmError("The G-code file is empty")
        md5 = file_md5(path)
        host, port, target = _split_url("http://%s/upload" % self.address)
        connection, sent = None, 0
        try:
            with open(path, "rb") as handle:
                while sent < size:
                    chunk = handle.read(CHUNK)
                    if not chunk:
                        raise FarmError("The G-code file changed while uploading")
                    headers = {
                        "Accept": "application/json",
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(len(chunk)),
                        "Content-Range": "bytes %d-%d/%d" % (sent, sent + len(chunk) - 1, size),
                        "X-File-Name": filename,   # raw, exactly as OrcaSlicer's own ElegooLink client sends it
                        "X-File-MD5": md5,
                        "X-Token": self.token,
                    }
                    for attempt in range(CC2_UPLOAD_TRIES):
                        if cancelled is not None and cancelled():
                            raise FarmError("Upload cancelled")
                        status, raw, problem = 0, b"", ""
                        try:
                            if connection is None:
                                connection = http.client.HTTPConnection(host, port, timeout=180)
                            connection.request("PUT", target, body=chunk, headers=headers)
                            response = connection.getresponse()
                            status, raw = response.status, response.read()
                        except PermissionError:
                            raise
                        except (socket.timeout, TimeoutError):
                            problem = "timed out"
                        except (OSError, http.client.HTTPException) as error:
                            problem = str(getattr(error, "strerror", None) or error)
                        if status == 200:
                            break
                        if status in (401, 403):
                            raise FarmError("Access denied (HTTP %d). Check the access code or API key." % status)
                        # Busy or dropped: start over on a fresh connection after a growing pause.
                        if connection is not None:
                            connection.close()
                            connection = None
                        if attempt == CC2_UPLOAD_TRIES - 1 or (status and status != 429):
                            raise FarmError("Upload failed: %s" % (("HTTP %d from printer" % status) if status else
                                                                   ("cannot reach printer: " + problem)))
                        time.sleep(CC2_UPLOAD_PAUSE * (attempt + 1))
                    try:
                        reply = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                    except ValueError:
                        reply = {}
                    _cc2_check(reply if isinstance(reply, dict) and "error_code" in reply else {"error_code": -1}, "Upload failed")
                    sent += len(chunk)
                    if progress is not None:
                        progress(sent, size)
        finally:
            if connection is not None:
                connection.close()
        return filename

    # -- MQTT -------------------------------------------------------------------------
    def _session(self):
        return _CC2Session(self.host, self.serial(), self.token, self.timeout, self.mqtt_port)

    def status(self):
        with self._session() as session:
            info = session.request(CC2_GET_BASIC_INFO, {})
            out = normalize_cc2_status(info)
            out["tools"] = [{key: roll.get(key) for key in ("slot", "color", "type", "name", "loaded")} for roll in self._rolls(session)]
            out["last_job"], out["last_job_file"] = self._last_job(session, info)
            return out

    def forget_last_job(self):
        """Read the newest job afresh next time (after Farm Send itself removed history entries)."""
        _CC2_LAST_JOBS.pop((self.host, self.mqtt_port), None)

    def _last_job(self, session, info):
        """(id, file) of the printer's newest job, or (None, ""). Read on both CC2s, 2026-11-29/30: a job's
        print_status.uuid while it runs becomes its history task_id when it ends; an idle printer reports an
        empty uuid, and the newest history entry is the job it last ran, also after a power cycle. The
        history (up to 50 entries) is read at most once a minute while idle."""
        status = (info or {}).get("print_status") or {}
        uuid_now = str(status.get("uuid") or "")
        if uuid_now:
            known = (uuid_now, str(status.get("filename") or ""), time.monotonic(), True)
            _CC2_LAST_JOBS[(self.host, self.mqtt_port)] = known
            return known[0], known[1]
        known = _CC2_LAST_JOBS.get((self.host, self.mqtt_port))
        if known is not None and known[3]:
            # The job seen running has just ended: its uuid is now its history id (measured), so keep it instead
            # of a history read that may not list it yet.
            known = (known[0], known[1], time.monotonic(), False)
            _CC2_LAST_JOBS[(self.host, self.mqtt_port)] = known
        if known is None or time.monotonic() - known[2] > 60:
            try:
                reply = session.request(CC2_GET_HISTORY, {}, timeout=10)
                tasks = [t for t in (reply.get("history_task_list") or []) if isinstance(t, dict) and t.get("task_id")]
                # Newest by start time when the printer gives it (the list has always been oldest first).
                if all(isinstance(t.get("begin_time"), (int, float)) for t in tasks):
                    tasks.sort(key=lambda t: t["begin_time"])
                newest = tasks[-1] if tasks else {}
                known = (str(newest.get("task_id") or "") or None, str(newest.get("task_name") or ""), time.monotonic(), False)
                _CC2_LAST_JOBS[(self.host, self.mqtt_port)] = known
            except FarmError:
                return (known[0], known[1]) if known else (None, "")
        return known[0], known[1]

    def _rolls(self, session):
        """The rolls in the Canvas unit, or [] for a printer without one. A printer that does not
        answer the question is not asked again by this window."""
        if self.host in _CC2_NO_ROLLS:
            return []
        try:
            return cc2_rolls(session.request(CC2_GET_CANVAS, {}, timeout=5))
        except FarmError:
            _CC2_NO_ROLLS.add(self.host)
            return []

    def raw_status(self):
        with self._session() as session:
            return session.request(CC2_GET_BASIC_INFO, {})

    def list_files(self, limit=50):
        with self._session() as session:
            reply = session.request(CC2_GET_FILE_LIST, {"storage_media": "local", "offset": 0, "limit": limit}, timeout=15)
        _cc2_check(reply, "Could not list files")
        return [entry.get("filename", "") for entry in reply.get("file_list") or []]

    def list_stored(self):
        """Every stored file as {name, modified, size}. The printer hands out 100 per request."""
        files = []
        with self._session() as session:
            while len(files) < CC2_MAX_LISTED:
                reply = session.request(CC2_GET_FILE_LIST, {"storage_media": "local", "offset": len(files), "limit": 100}, timeout=15)
                _cc2_check(reply, "Could not list files")
                page = [entry for entry in reply.get("file_list") or [] if isinstance(entry, dict)]
                files += [{"name": str(entry.get("filename") or ""), "modified": float(entry.get("create_time") or 0),
                           "size": int(entry.get("size") or 0)}
                          for entry in page if entry.get("type", "file") == "file" and entry.get("filename")]
                total = reply.get("total")
                if not page or len(page) < 100 or (isinstance(total, int) and len(files) >= total):
                    break
        return files

    def delete_files(self, names, progress=None, cancelled=None):
        """Delete stored files in one session, a few per request. Returns how many requests of
        names were sent; the printer answers "ok" even for a file it did not delete, so the caller
        lists again to see what is really gone."""
        names, done = list(names), 0
        with self._session() as session:
            for start in range(0, len(names), CC2_DELETE_BATCH):
                if cancelled is not None and cancelled():
                    break
                batch = names[start:start + CC2_DELETE_BATCH]
                reply = session.request(CC2_DELETE_FILE, {"storage_media": "local", "file_path": batch}, timeout=20)
                _cc2_check(reply, "Could not delete files")
                done += len(batch)
                if progress is not None:
                    progress(done, len(names))
        return done

    def delete_file(self, filename):
        with self._session() as session:
            # The printer takes a list of paths; a bare string is rejected as "invalid parameter".
            reply = session.request(CC2_DELETE_FILE, {"storage_media": "local", "file_path": [filename]})
        _cc2_check(reply, "Could not delete file")

    def list_videos(self):
        """The time-lapses the printer holds, one per finished print in its history that has frames
        or a video: [{name, modified, size, video, task, layers}]. size is 0 until a video was
        exported; layers is the print's layer count, or 0 when its G-code is no longer stored."""
        with self._session() as session:
            reply = session.request(CC2_GET_HISTORY, {}, timeout=15)
        _cc2_check(reply, "Could not read the print history")
        found = cc2_recordings(reply.get("history_task_list") or [])
        self._add_layers(found)
        return found

    def print_history(self):
        """The prints in the printer's history, whoever started them: [{task_id, begin_time, end_time}].
        The printer keeps only its last 50 (measured on firmware 02.01.01.13, 2026-12-03)."""
        with self._session() as session:
            reply = session.request(CC2_GET_HISTORY, {}, timeout=15)
        _cc2_check(reply, "Could not read the print history")
        return [t for t in reply.get("history_task_list") or [] if isinstance(t, dict) and t.get("task_id")]

    def _add_layers(self, recordings):
        """Fill in each recording's layer count from its G-code file, which the printer makes one
        frame per layer from. Counts are read while the G-code is still there (a later G-code
        clean-up removes it) and saved in the plugin's storage folder, so they outlast a restart."""
        known = _cc2_layer_cache(self.host)
        missing = [item for item in recordings if item["task"] not in known and item.get("gcode")]
        if missing:
            try:
                stored = {entry["name"] for entry in self.list_stored()}
                with self._session() as session:
                    for item in missing:
                        if item["gcode"] not in stored:
                            known[item["task"]] = 0
                            continue
                        reply = session.request(CC2_GET_FILE_DETAIL, {"storage_media": "local", "filename": item["gcode"]}, timeout=10)
                        layers = reply.get("layer") if reply.get("error_code", 0) in (0, None) else None
                        known[item["task"]] = layers if isinstance(layers, int) and 0 < layers < CC2_MAX_LAYERS else 0
            except FarmError:
                pass      # the ones not read yet are tried at the next listing
        for item in recordings:
            item["layers"] = known.get(item["task"], 0)
        if missing:
            # Only the prints still in the history are kept, so the file stays small.
            _cc2_save_layers(self.host, {item["task"]: known[item["task"]] for item in recordings if item["task"] in known})

    def _video_served(self, name):
        """True when the printer hands out the exported video of this recording. A missing file
        gets no answer at all, so this waits out the timeout."""
        url = "http://%s/download?X-Token=%s&file_name=%s" % (
            self.address, urllib.parse.quote(self.token), urllib.parse.quote("video/%s.mp4" % name))
        try:
            status, body = http_request(url, headers={"Accept": "*/*"}, timeout=8)
        except FarmError:
            return False
        return status == 200 and len(body) > 0

    def delete_videos(self, items, progress=None, cancelled=None):
        """Remove each recording: its exported video, its frames, then its line in the history.
        The frames are asked for up to the print's layer count when it is known (one request for
        most prints), else up to CC2_FRAME_LIMIT.

        The names come from the printer's own history and were checked by cc2_recordings, because
        the paths reach outside the G-code folder. The printer answers "ok" whether or not it
        deleted anything, so an exported video is asked for again afterwards; when it is still
        there, the history line is kept and the recording stays listed."""
        items, done = list(items), 0
        for item in items:
            if cancelled is not None and cancelled():
                break
            name = cc2_safe_name(item.get("name"))
            if not name or not item.get("task"):
                continue
            with self._session() as session:
                if item.get("video"):
                    session.request(CC2_DELETE_FILE, {"storage_media": "local", "file_path": [CC2_VIDEO_PATH % name]}, timeout=20)
                frames = item["layers"] + CC2_FRAME_SLACK if item.get("layers") else CC2_FRAME_LIMIT
                for start in range(0, frames, CC2_FRAME_BATCH):
                    if cancelled is not None and cancelled():
                        break
                    session.request(CC2_DELETE_FILE, {"storage_media": "local", "file_path": [
                        CC2_FRAME_PATH % (name, index) for index in range(start, min(frames, start + CC2_FRAME_BATCH))]}, timeout=20)
            if cancelled is not None and cancelled():
                break
            if not (item.get("video") and self._video_served(name)):
                with self._session() as session:
                    _cc2_check(session.request(CC2_DELETE_HISTORY, {"list": [item["task"]]}, timeout=20), "Could not remove the history entry")
            done += 1
            if progress is not None:
                progress(done, len(items))
        return done

    def start_print(self, filename, options=None):
        """Start a file already on the printer. Returns which rolls it was told to print from
        ("roll 1"), or "" when none were named.

        options["filament_slots"] lists the filament numbers the G-code prints with. Each is sent to
        the roll of the same number (or the one options["toolhead_map"] names). Without that, the
        printer reuses the roll assignment of its previous print: a plate sliced with filament 1
        printed from roll 2 on two printers because their last print had used roll 2."""
        options = options or {}
        config = {
            "delay_video": bool(options.get("timelapse", False)),
            "printer_check": bool(options.get("bed_leveling", True)),
            "print_layout": options.get("plate", "A"),
        }
        params = {"filename": filename, "storage_media": "local", "config": config}
        named = ""
        asked = False      # until the start request is sent, any failure means nothing started
        try:
            with self._session() as session:
                slots = options.get("filament_slots") or []
                rolls = self._rolls(session) if slots else []
                if rolls:
                    config["slot_map"] = cc2_slot_map(rolls, slots, options.get("toolhead_map"))
                    numbers = [str(row["tray_id"] + 1) for row in config["slot_map"]]
                    named = "roll%s %s" % ("" if len(numbers) == 1 else "s", ", ".join(numbers))
                asked = True
                reply = session.request(CC2_START_PRINT, params, timeout=20)
                if reply.get("error_code") == CC2_ERR_BED_MESH_MISSING:
                    config["bedlevel_force"] = True
                    reply = session.request(CC2_START_PRINT, params, timeout=20)
        except FarmError as error:
            if asked or isinstance(error, NotStarted):
                raise
            raise NotStarted(str(error))
        _cc2_check(reply, "Printer refused to start the print", NotStarted)
        return named


_CC2_NO_ROLLS = set()
_CC2_LAST_JOBS = {}        # {(host, mqtt port): (newest job id or None, its file, monotonic time read, read while printing)}
_CC2_LAYERS = {}           # {printer address: {history task id: layer count, 0 when unknown}}
CC2_MAX_LAYERS = 20000
CC2_LAYERS_FILE = "farm_send_cc2_layers.json"


def _cc2_layer_cache(host):
    """This printer's known layer counts, read once per window from the storage folder."""
    if host not in _CC2_LAYERS:
        counts = {}
        if _CC2_SHARED_DIR:
            try:
                with open(os.path.join(_CC2_SHARED_DIR, CC2_LAYERS_FILE), "r", encoding="utf-8") as handle:
                    stored = json.load(handle).get(host) or {}
                counts = {str(task): int(layers) for task, layers in stored.items()
                          if isinstance(layers, int) and 0 <= layers < CC2_MAX_LAYERS}
            except (OSError, ValueError, AttributeError):
                counts = {}
        _CC2_LAYERS[host] = counts
    return _CC2_LAYERS[host]


def _cc2_save_layers(host, counts):
    """Store a printer's layer counts next to the other printers' ones. A failed write only means
    they are read from the printer again next time."""
    _CC2_LAYERS[host] = dict(counts)
    if not _CC2_SHARED_DIR:
        return
    path = os.path.join(_CC2_SHARED_DIR, CC2_LAYERS_FILE)
    try:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                everything = json.load(handle)
            if not isinstance(everything, dict):
                everything = {}
        except (OSError, ValueError):
            everything = {}
        everything[host] = counts
        replace_private(path, json.dumps(everything))
    except OSError:
        pass


def cc2_safe_name(name):
    """The recording name when it is safe to put into a path on the printer, else "".

    Nothing that could point anywhere but one entry of the video or picture folder: no folder
    separators, no ".." and no control characters."""
    name = str(name or "")
    if not name or "/" in name or "\\" in name or ".." in name or name.startswith(".") or any(ord(char) < 32 for char in name):
        return ""
    return name


def cc2_recordings(tasks):
    """Time-lapses from a CC2 print history: finished prints that have frames or an exported video.

    The printer reports "picture/<name>" for frames waiting to be exported and "video/<name>.mp4"
    once exported. A print that is running or paused, or whose name is not safe, is left out."""
    out = []
    for task in tasks:
        if not isinstance(task, dict) or task.get("task_status") not in (1, 2, 3):
            continue
        state, url = task.get("time_lapse_video_status"), str(task.get("time_lapse_video_url") or "")
        if state not in (1, 2, 3) or "/" not in url:
            continue
        folder, name = url.split("/", 1)
        if folder == "video" and name.lower().endswith(".mp4"):
            name = name[:-4]
        elif folder != "picture":
            continue
        name = cc2_safe_name(name)
        if not name or not task.get("task_id"):
            continue
        out.append({"name": name, "modified": float(task.get("end_time") or task.get("begin_time") or 0),
                    "size": int(task.get("time_lapse_video_size") or 0) if state == 2 else 0,
                    "video": state == 2, "task": str(task["task_id"]), "parts": [],
                    "gcode": str(task.get("task_name") or "")})
    return out


def cc2_rolls(reply):
    """The rolls a CC2 reports in its Canvas unit: [{slot, color, type, name, loaded, canvas, tray}], slot from 1.

    [] when no Canvas unit is connected. The color is what was entered on the printer, from Elegoo's
    fixed list, so it can differ from the real spool. A tray's "status" is 0 when no filament is at its
    feeder, 1 when a roll is loaded and waiting, 2 when it feeds the extruder (read on both CC2s,
    2026-11-29: an emptied tray keeps its type and colour, so only the status says it is empty)."""
    for unit in ((reply or {}).get("canvas_info") or {}).get("canvas_list") or []:
        if not unit.get("connected"):
            continue
        rolls = []
        for tray in unit.get("tray_list") or []:
            if not isinstance(tray.get("tray_id"), int):
                continue
            color = str(tray.get("filament_color") or "")
            rolls.append({"slot": tray["tray_id"] + 1, "color": color if re.match(r"^#[0-9A-Fa-f]{6}$", color) else "",
                          "type": str(tray.get("filament_type") or ""),
                          "name": str(tray.get("filament_name") or ""),
                          "loaded": tray.get("status") != 0,
                          "canvas": unit.get("canvas_id", 0), "tray": tray["tray_id"]})
        return rolls
    return []


def cc2_slot_map(rolls, slots, mapping=None):
    """The rows that tell a CC2 which roll each G-code tool prints from: [{t, canvas_id, tray_id}].

    slots are the filament numbers the G-code uses, from 1; mapping is {filament number: roll} for
    the ones that should print from another roll. Verified on two CC2s: started with tool 0 sent to
    roll 1, both changed their active roll from 2 to 1 before the first layer."""
    have = {roll["slot"]: roll for roll in rolls}
    rows = []
    for slot in sorted({int(slot) for slot in slots}):
        try:
            roll = int((mapping or {}).get(slot, (mapping or {}).get(str(slot), slot)))
        except (TypeError, ValueError):
            roll = slot
        if roll not in have:
            raise NotStarted("Not started: the plate prints with filament %d and the printer reports no roll %d." % (slot, roll))
        rows.append({"t": slot - 1, "canvas_id": have[roll]["canvas"], "tray_id": have[roll]["tray"]})
    return rows


def _cc2_check(reply, what, error=None):
    code = reply.get("error_code", 0)
    if code not in (0, None):
        reason = CC2_ERRORS.get(code) or str(reply.get("message") or "")
        raise (error or FarmError)("%s: %s" % (what, reason) if reason else "%s (printer error %s)" % (what, code))


_CC2_CLIENT_IDS = {}
_CC2_CLIENT_LOCK = threading.Lock()
_CC2_SERIAL_LOCKS = {}
_CC2_SHARED_DIR = None


def set_shared_dir(path):
    """Folder that every OrcaSlicer window of this user shares (the plugin's storage folder).

    With it set, all windows use the same client id for a printer and take turns through a lock
    file, so together they occupy one of the printer's few client slots instead of one each."""
    global _CC2_SHARED_DIR
    with _CC2_CLIENT_LOCK:
        if path != _CC2_SHARED_DIR:
            _CC2_SHARED_DIR = path
            _CC2_CLIENT_IDS.clear()


def write_private(path, text, exclusive=False):
    """Write a small file readable only by the owner, created that way in one step.

    Only calls that name the file are used. OrcaSlicer's permission check asks the user about any
    file call it cannot show a path for, which rules out os.fdopen() and os.fchmod() on a bare
    descriptor: both raised an "allow this operation with no visible target" prompt. So the file
    is created with its final permissions by os.open(), written with os.write(), and a leftover
    from an earlier run is removed first instead of having its permissions changed. O_EXCL makes
    the create fail if anything, including a planted symlink, is already at the name."""
    if not exclusive:
        try:
            os.unlink(path)
        except OSError:
            pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        data = text.encode("utf-8")
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)


def _cc2_install_token(folder):
    """A random token kept in the shared folder, so two computers never pick the same client id."""
    path = os.path.join(folder, "cc2_client_token")
    for _ in range(3):   # read; or replace a damaged file, create, then read back
        try:
            with open(path, "r", encoding="ascii") as handle:
                token = handle.read().strip()
            if re.fullmatch(r"[0-9a-f]{32}", token):
                return token
        except (OSError, ValueError):
            pass
        try:
            # O_EXCL: when two windows start together, one creates the file and the other reads it.
            write_private(path, uuid.uuid4().hex, exclusive=True)
        except FileExistsError:
            try:   # present but unreadable or damaged: replace it
                if os.path.getsize(path) != 32:
                    os.unlink(path)
            except OSError:
                pass
        except OSError:
            return None
    return None


def _cc2_client_id(serial):
    """One client id per printer: shared by every window when a shared folder is set, otherwise
    for the life of this process.

    The printer keeps a registration slot per client id for about a minute after the client goes
    away and has only a few slots. A fresh id on every status poll fills them all within a minute
    and locks out ElegooSlicer and the printer's own web page; a stable id re-uses one slot."""
    with _CC2_CLIENT_LOCK:
        if serial not in _CC2_CLIENT_IDS:
            token = _cc2_install_token(_CC2_SHARED_DIR) if _CC2_SHARED_DIR else None
            tail = hashlib.sha256(("%s/%s" % (token, serial)).encode("utf-8")).hexdigest() if token else uuid.uuid4().hex
            # Same shape as the vendor web client: "0" + tag + hex, 10 characters.
            _CC2_CLIENT_IDS[serial] = ("0fs" + tail)[:10]
            _CC2_SERIAL_LOCKS.setdefault(serial, threading.Lock())
        return _CC2_CLIENT_IDS[serial]


def replace_private(path, text):
    """Write a shared file whole: an owner-only temp file, then os.replace. The temp name is this
    process's and this call's own (pid + random): with one fixed name, two windows saving at once
    unlinked each other's half-written temp and could move it into place (found in review, 2026-11-29).
    A plugin reload leaves two instances in one process, so the pid alone is not enough."""
    temp = "%s.%d.%s.tmp" % (path, os.getpid(), uuid.uuid4().hex[:8])
    try:
        write_private(temp, text, exclusive=True)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


class StoreUnreadable(Exception):
    """A shared file exists but could not be read: saving over it would lose what it holds."""


def read_store(path):
    """The JSON object a shared file holds, or None when there is no file yet.

    Only a missing file counts as empty. A file that is not valid JSON is moved aside to
    <name>.damaged-<time> (kept for the user) and None is returned, with the new name in .damaged.
    Any other read error (a denied permission, a disk error) raises StoreUnreadable: before 0.5.2 such a
    file loaded as empty and the next save wrote the empty store over it."""
    read_store.damaged = ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise StoreUnreadable("%s could not be read (%s)" % (os.path.basename(path), error.__class__.__name__))
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data
    except ValueError:
        aside = "%s.damaged-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
        try:
            os.replace(path, aside)
        except OSError:
            raise StoreUnreadable("%s is damaged and could not be moved aside" % os.path.basename(path))
        read_store.damaged = os.path.basename(aside)
        return None


read_store.damaged = ""


class _FileLock:
    """Lock between processes on one computer. Released by the system if the process dies."""

    def __init__(self, path):
        self.path, self._handle = path, None

    def acquire(self, timeout):
        if fcntl is None and msvcrt is None:
            return True
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError:
            return True   # cannot lock here: carry on unshared instead of failing every request
        deadline = time.monotonic() + timeout
        while True:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                self._handle = fd
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(0.05)

    def release(self):
        fd, self._handle = self._handle, None
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            os.close(fd)


def _cc2_file_lock(serial):
    if not _CC2_SHARED_DIR:
        return None
    name = "cc2_%s.lock" % hashlib.sha256(serial.encode("utf-8")).hexdigest()[:16]
    return _FileLock(os.path.join(_CC2_SHARED_DIR, name))


class _CC2Session:
    """One short-lived registered MQTT session. The printer allows only a few clients, so every
    operation connects, registers, talks and disconnects instead of holding a slot open."""

    def __init__(self, host, serial, token, timeout, port=1883):
        self.serial, self.timeout = serial, timeout
        self.client_id = _cc2_client_id(serial)
        self.mqtt = MiniMqtt(host, port, "elegoo", token, client_id=self.client_id, timeout=timeout)
        self._request_id = 0

    def __enter__(self):
        self._serial_lock = _CC2_SERIAL_LOCKS[self.serial]
        if not self._serial_lock.acquire(timeout=30):
            raise FarmError("The printer is busy answering another request")
        # Other OrcaSlicer windows use the same client id, so only one may talk at a time.
        self._file_lock = _cc2_file_lock(self.serial)
        if self._file_lock is not None and not self._file_lock.acquire(timeout=30):
            self._serial_lock.release()
            raise FarmError("The printer is busy answering another OrcaSlicer window")
        try:
            self.mqtt.connect()
        except BaseException:
            self.mqtt.close()   # the socket may be open even though the MQTT handshake failed
            self._release()
            raise
        try:
            base = "elegoo/%s" % self.serial
            self.mqtt.subscribe("%s/%s/register_response" % (base, self.client_id))
            self.mqtt.subscribe("%s/%s/api_response" % (base, self.client_id))
            self.mqtt.publish("%s/api_register" % base, {"client_id": self.client_id, "request_id": self.client_id})
            deadline = time.monotonic() + self.timeout
            while True:
                message = self.mqtt.read_message(max(0.05, deadline - time.monotonic()))
                if message is None:
                    raise FarmError("Printer did not answer the registration request")
                topic, payload = message
                if not topic.endswith("/register_response"):
                    continue
                reply = _loads(payload)
                error = str(reply.get("error", ""))
                if error in ("ok", "already registered"):
                    return self
                if error == "too many clients":
                    raise FarmError("The printer has too many connected apps. Close ElegooSlicer or another client and retry.")
                raise FarmError("Printer rejected the registration: %s" % (error or "unknown reason"))
        except BaseException:
            self.mqtt.close()
            self._release()
            raise

    def _release(self):
        try:
            if self._file_lock is not None:
                self._file_lock.release()
        finally:
            self._serial_lock.release()

    def __exit__(self, *exc):
        try:
            self.mqtt.close()
        finally:
            self._release()
        return False

    def request(self, method, params, timeout=None):
        timeout = timeout or self.timeout
        self._request_id += 1
        request_id = self._request_id
        topic = "elegoo/%s/%s/api_request" % (self.serial, self.client_id)
        self.mqtt.publish(topic, {"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FarmError("Printer did not answer in time")
            message = self.mqtt.read_message(remaining)
            if message is None:
                raise FarmError("Printer did not answer in time")
            if not message[0].endswith("/api_response"):
                continue
            reply = _loads(message[1])
            if reply.get("id") == request_id:
                result = reply.get("result")
                return result if isinstance(result, dict) else {}


def _loads(payload):
    try:
        value = json.loads(payload.decode("utf-8", errors="replace"))
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


# What a Centauri Carbon 2's exception codes (machine_status.exception_status) mean, in Elegoo's own words.
# Source: the exception table in ElegooSlicer's LAN printer page (resources/plugins/elegoolink/web/
# lan_service_web/index.html), read 2026-12-02; docs/printer-error-codes.md keeps the full list and where it came from.
CC2_EXCEPTIONS = {
    101: "failed to heat the bed", 102: "bed temperature sensor disconnected", 103: "failed to heat the nozzle",
    104: "nozzle temperature sensor disconnected", 105: "nozzle temperature sensor shorted",
    106: "bed temperature sensor shorted", 107: "toolhead overheating protection", 108: "bed overheating protection",
    109: "filament ran out", 205: "chamber temperature sensor disconnected", 206: "chamber temperature sensor shorted",
    304: "Z-axis homing failed", 401: "accelerometer chip error", 605: "pressure sensor data error",
    701: "mainboard fan error", 702: "heatbreak fan error", 703: "model fan error", 704: "leveling failed",
    705: "auxiliary fan error", 706: "case fan error", 707: "toolhead front cover detached",
    801: "mainboard-extruder communication error", 802: "leveling sensor communication error",
    803: "critical system error", 901: "chamber temperature too high", 902: "chamber overheating protection",
    903: "mainboard driver overheating protection", 904: "USB drive is full", 905: "USB drive read error",
    906: "update failed", 1101: "exhaust vent failed to open", 1102: "exhaust vent failed to close",
    1103: "X-axis motor error", 1104: "Y-axis motor error", 1105: "Z-axis motor error", 1106: "extruder motor error",
    1210: "CANVAS communication error", 1211: "filament ran out (CANVAS)", 1220: "extruder error",
    1231: "filament cut failed", 1232: "cutter handle not released", 1241: "filament loading error",
    1242: "failed to unload filament at the toolhead", 1243: "filament extrusion failed at the toolhead",
    1244: "filament extrusion failed at the toolhead", 1251: "filament extrusion failed at the toolhead",
    1252: "failed to unload filament at the toolhead", 1261: "toolhead front cover detached",
    1262: "cutter handle not released", 1263: "filament extrusion failed at the toolhead",
    1264: "filament extrusion failed at the toolhead", 1265: "filament extrusion failed at the toolhead",
    1266: "filament detection error at the toolhead: clear the toolhead and PTFE tube",
    1267: "no filament at the toolhead: it may be broken inside the PTFE tube", 1300: "print file unavailable",
}


def cc2_reason(codes):
    """The CC2's exception codes as words: "filament ran out (CANVAS)"; an unknown code stays "code N"."""
    texts = []
    for code in codes or []:
        text = CC2_EXCEPTIONS.get(code) if isinstance(code, int) else None
        text = "%s (code %s)" % (text, code) if text else "code %s" % _digits(code)
        if text not in texts:
            texts.append(text)
    return "; ".join(texts)


U1_CAMERA_REASONS = {1: "camera saw a dirty bed", 2: "camera saw spaghetti", 3: "camera saw residue on the bed",
                     4: "camera saw a dirty nozzle"}


def _digits(value):
    """A number from a printer as digits, or "?": never the printer's own text."""
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "?"


def moonraker_reason(exception):
    """Why a Snapmaker U1 paused, from print_stats.exception {id, index, code, message, level}, or "".
    Read in Snapmaker's U1 Klipper source (github.com/Snapmaker/u1-klipper, 2026-11-04): id 523 is a
    toolhead and index which one, from 0 (runout code 0, tangle 38); 525 the feeder; 532 the camera's defect
    checks. The printer empties it when the print resumes, so a reason seen is the current pause's."""
    if not isinstance(exception, dict) or not exception.get("message"):
        return ""
    ident, index, code = exception.get("id"), exception.get("index"), exception.get("code")
    toolhead = index + 1 if isinstance(index, int) and not isinstance(index, bool) else None
    if ident == 523 and toolhead and code == 0:
        return "toolhead %d ran out of filament" % toolhead
    if ident == 523 and toolhead and code == 38:
        return "filament tangled on toolhead %d" % toolhead
    if ident == 532 and code in U1_CAMERA_REASONS:
        return U1_CAMERA_REASONS[code]
    message = str(exception["message"]).splitlines()[0].strip()
    return "%s (error %s-%s-%s)" % (message, _digits(ident), _digits(index), _digits(code))


def filename_duration(filename):
    """Seconds from the print time OrcaSlicer puts in a G-code name ("clip_PETG_2h57m_2026...")."""
    found = re.findall(r"(?:^|_)((?:\d+d)?(?:\d+h)?\d+m)(?=[_.])", os.path.basename(filename or ""))
    return _parse_duration(found[-1]) if found else None


def normalize_cc2_status(info):
    machine = info.get("machine_status") or {}
    job = info.get("print_status") or {}
    code = machine.get("status", 0)
    state = CC2_STATUS.get(code, "busy")
    out = {
        "state": state,
        "state_text": CC2_STATUS_TEXT.get(code, "Busy"),
        "filename": job.get("filename") or "",
        "progress": None,
        "remaining_s": None,
        "nozzle": _temp(info.get("extruder")),
        "bed": _temp(info.get("heater_bed")),
        "errors": list(machine.get("exception_status") or []),
    }
    if state == "printing":
        progress = machine.get("progress")
        if isinstance(progress, (int, float)):
            out["progress"] = max(0.0, min(100.0, float(progress)))
        remaining = job.get("remaining_time_sec")
        if isinstance(remaining, (int, float)):
            out["remaining_s"] = int(remaining)
        # While it heats and levels the CC2 reports 0 seconds left, which read as "done now".
        # Until it is nearly finished, trust the slicer's time in the file name, or show none.
        if not out["remaining_s"] and (out["progress"] or 0) < 99:
            estimate = filename_duration(out["filename"])
            out["remaining_s"] = int(estimate * (1 - (out["progress"] or 0) / 100.0)) if estimate else None
        sub = job.get("state") or ""
        if str(sub).lower() in ("paused", "pausing"):
            out["state"], out["state_text"] = "paused", "Paused"
    # An idle printer keeps showing 100% after a print that ran to the end, and 0 before any print.
    progress = machine.get("progress")
    out["last_result"] = "complete" if state == "idle" and isinstance(progress, (int, float)) and progress >= 100 else ""
    out["reason"] = cc2_reason(out["errors"])
    if out["errors"] and state == "idle":
        out["state_text"] = "Idle (warning: %s)" % out["reason"]
    return out


WATCHED_STATES = ("idle", "printing", "paused", "error")


def part_name(filename):
    """The part a printer's file is for, as people call it: the name Farm Send gave a file without its
    filament, time and date ("Pool_Drain_v26_PETG_4h24m_20261125-211432.gcode" -> "Pool_Drain_v26").
    Matches partName() in the panel. Any other file keeps its name without the .gcode."""
    name = os.path.basename(str(filename or "")).strip()
    name = re.sub(r"\.gcode(\.3mf)?$", "", name, flags=re.I)
    ours = re.sub(r"_\d{8}-\d{6}$", "", name)
    if ours != name:
        ours = re.sub(r"_[^_]+_(\d+h)?\d+m$", "", ours)
    ours = re.sub(r"\.(stl|3mf|step|stp|obj|amf)(_\d+)?$", "", ours, flags=re.I)
    return ours or name


def short_part(name, limit=28):
    """A part name short enough for a two-line alert: cut before the first size or count in it
    ("nicolle_clip_W142.88_H39.69_nub12.8x6.4_v3_qty22" -> "nicolle_clip"), else cut at limit."""
    name = str(name or "")
    cut = re.search(r"_(?=[A-Za-z]{0,4}\d)", name)
    if cut and cut.start() >= 4:
        name = name[:cut.start()]
    return name if len(name) <= limit else name[:limit - 1].rstrip("_ -") + "\u2026"


def _with_material(reason, tools):
    """Name what a toolhead holds: "toolhead 2 ran out" -> "toolhead 2 (PETG) ran out"."""
    found = re.search(r"toolhead (\d)", reason or "")
    if not found:
        return reason
    slot = int(found.group(1))
    tool = next((t for t in tools or [] if t.get("slot") == slot), None)
    material = str((tool or {}).get("type") or "").strip()     # also after a runout: what to load
    return reason[:found.end()] + (" (%s)" % material if material else "") + reason[found.end():]


ALERT_ADVICE = (("ran out", "Load filament, then resume on the printer."),
                ("tangled", "Free the filament, then resume on the printer."),
                ("spaghetti", "Look at the print: resume or cancel it on the printer."),
                ("dirty bed", "Check the bed, then resume on the printer."),
                ("residue", "Check the bed, then resume on the printer."),
                ("dirty nozzle", "Check the nozzle, then resume on the printer."),
                ("cover detached", "Close the toolhead cover, then resume on the printer."))


def alert_advice(kind, reason):
    """What to do about a pause or an error, in a few words."""
    if kind not in ("paused", "error", "problem"):
        return ""
    for words, advice in ALERT_ADVICE:
        if words in (reason or "").lower():
            return advice
    return "Check the printer, then resume on it." if kind == "paused" else "Check the printer."


def status_alert(before, now, name):
    """What changed on a printer between two status reads that is worth telling the user, or None.

    before: the last status seen in a watched state, or None on the first read. "Offline" and "busy" reads
    are skipped by the caller, so a print that ends while the network blips is still reported from the
    last "printing" read. Returns {kind, level, part, file, reason, advice, progress, text}: text is one or
    two lines (Orca shows two). level: error (red), pause (orange: the printer waits for you), info."""
    if not before or now.get("state") not in WATCHED_STATES:
        return None
    was, state = before.get("state"), now.get("state")
    filename = before.get("filename") or now.get("filename") or ""
    full = part_name(filename) or "its print"
    part = short_part(full) if filename else full
    reason = _with_material(now.get("reason") or "", now.get("tools") or before.get("tools"))
    progress = before.get("progress") if state == "idle" else (now.get("progress") if now.get("progress") is not None else before.get("progress"))
    pct = (" \u00b7 %d%%" % round(progress)) if isinstance(progress, (int, float)) and not isinstance(progress, bool) else ""
    kind = None
    if state == "error" and was != "error":
        kind, level, head = "error", "error", "%s stopped with an error \u00b7 %s" % (name, part)
        reason = reason or now.get("state_text") or "Error"
    elif state == "paused" and was == "printing":
        kind, level, head = "paused", "pause", "%s paused \u00b7 %s%s" % (name, part, pct)
    elif state == "printing" and was == "paused":
        # Orca cannot take back the pause notice (the plugin API only posts), so say that it is over.
        kind, level, head = "resumed", "info", "%s resumed %s" % (name, part)
        reason = ""
    elif state == "idle" and was in ("printing", "paused"):
        result, level, reason = now.get("last_result") or "", "info", ""
        if result == "cancelled":
            kind, head = "cancelled", "%s: %s was cancelled" % (name, part)
        elif result == "complete" or (isinstance(progress, (int, float)) and progress >= 99):
            kind, head = "finished", "%s finished %s" % (name, part)
        else:
            # No result reported (Centauri Carbon 2) and not near the end: do not claim it finished.
            kind, head = "stopped", "%s stopped printing %s at %d%%" % (name, part, progress or 0)
    elif state in ("printing", "paused"):
        fresh = [code for code in now.get("errors") or [] if code not in (before.get("errors") or [])]
        if fresh:
            kind, level, head = "problem", "error", "%s reports a problem \u00b7 %s%s" % (name, part, pct)
            reason = cc2_reason(fresh)
    if kind is None:
        return None
    advice = alert_advice(kind, reason)
    if kind in ("finished", "cancelled", "resumed"):
        # The last read before the end is often 99%: a finished print showing "99%" looks stuck.
        progress, pct = None, ""
    if kind == "paused" and not reason:
        detail = "The printer gave no reason. " + advice
    else:
        detail = " ".join(x for x in ((reason[:1].upper() + reason[1:] + ".") if reason else "", advice) if x)
    return {"kind": kind, "level": level, "part": full, "short": part, "file": os.path.basename(filename), "reason": reason,
            "advice": advice, "progress": progress if pct else None, "head": head, "detail": detail,
            "text": head + ("\n" + detail if detail else "")}


def _temp(block):
    if not isinstance(block, dict):
        return None
    value = block.get("temperature")
    if not isinstance(value, (int, float)):
        return None
    target = block.get("target")
    return {"current": round(float(value), 1), "target": round(float(target), 1) if isinstance(target, (int, float)) else 0.0}


# --------------------------------------------------------------------------------------
# Elegoo Centauri Carbon (the first model): tested by a user and confirmed to work (2026-12); only status, upload and start
# --------------------------------------------------------------------------------------
#
# Elegoo's SDCP over a WebSocket on port 3030, and a chunked HTTP upload. Built from OrcaSlicer's own
# src/slic3r/Utils/ElegooLink.cpp, which uploads to and starts this printer, and from Elegoo's elegoo-link
# SDK for status. Guard rails, because a wrong message can crash the printer's control program and kill
# a print that is running:
# - only the commands in CC1_SAFE_COMMANDS are ever sent, with exactly the fields OrcaSlicer sends;
# - nothing is uploaded unless the printer clearly reports idle and is not holding a file of that name;
# - the start command is sent once and never repeated: if no answer comes, the status is read and shown;
# - each connection is closed with a proper close frame, as the printer takes only about five at once.

CC1_WS_PORT = 3030
CC1_UPLOAD_PORTS = (80, 3030)      # OrcaSlicer and Elegoo's SDK post to port 80; the protocol paper says 3030
CC1_CHUNK = 1024 * 1024
CC1_CMD_STATUS, CC1_CMD_ATTRIBUTES, CC1_CMD_START, CC1_CMD_STOP = 0, 1, 128, 130
CC1_SAFE_COMMANDS = frozenset((CC1_CMD_STATUS, CC1_CMD_ATTRIBUTES, CC1_CMD_START, CC1_CMD_STOP))
CC1_FILE_CHECK_WAIT = 60.0          # seconds the printer may spend checking a new file before a start
CC1_START_ACK_WAIT = 30.0
CC1_MACHINE_TEXT = {0: "Idle", 1: "Printing", 2: "Receiving file", 4: "Self check", 5: "Auto leveling",
                    6: "Resonance test", 7: "Busy", 8: "Checking file", 9: "Homing", 10: "Unloading filament",
                    11: "PID calibration"}
CC1_PRINT_TEXT = {1: "Homing", 5: "Pausing", 6: "Paused", 7: "Stopping", 8: "Stopped", 9: "Complete",
                  10: "Checking file", 11: "Checking printer", 12: "Resuming", 13: "Printing", 14: "Stopped on error",
                  15: "Auto leveling", 16: "Preheating", 17: "Resonance test", 18: "Starting", 19: "Leveled",
                  20: "Preheated", 21: "Homed", 22: "Resonance test done"}
CC1_IDLE_PRINT_CODES = frozenset((0, 8, 9))        # nothing running: never printed, cancelled, finished
CC1_START_ACKS = {1: "the printer is busy", 2: "the printer cannot find the file", 3: "the file arrived damaged (MD5 check failed)",
                  4: "the printer could not read the file", 5: "the file does not match this printer",
                  6: "the printer does not recognise the file format", 7: "the file was sliced for another printer model"}
_CC1_UPLOAD_PORT = {}              # host -> the upload port that worked, so later sends try it first


def _cc1_codes(value):
    """CurrentStatus as a list of ints; it is a list on current firmware, a number on some older builds."""
    values = value if isinstance(value, list) else [value]
    return [v for v in values if isinstance(v, int) and not isinstance(v, bool)]


def _cc1_temp(current, target):
    """A temperature pair. Older firmware sends [target, actual] as one list."""
    if isinstance(current, list) and len(current) == 2:
        target, current = current[0], current[1]
    if not isinstance(current, (int, float)) or isinstance(current, bool):
        return None
    return {"current": round(float(current), 1),
            "target": round(float(target), 1) if isinstance(target, (int, float)) and not isinstance(target, bool) else 0.0}


def cc1_is_idle(status):
    """True only when the printer clearly reports idle: every machine code 0, and the job either never
    started, was stopped or completed. Anything unknown is busy."""
    status = status if isinstance(status, dict) else {}
    codes = _cc1_codes(status.get("CurrentStatus"))
    job = status.get("PrintInfo") if isinstance(status.get("PrintInfo"), dict) else {}
    job_code = job.get("Status", 0)
    return bool(codes) and all(code == 0 for code in codes) and job_code in CC1_IDLE_PRINT_CODES


def normalize_cc1_status(status):
    status = status if isinstance(status, dict) else {}
    codes = _cc1_codes(status.get("CurrentStatus"))
    job = status.get("PrintInfo") if isinstance(status.get("PrintInfo"), dict) else {}
    job_code = job.get("Status")
    filename = str(job.get("Filename") or "")
    if filename.startswith("/local/"):
        filename = filename[len("/local/"):]
    out = {"state": "busy", "state_text": "Busy", "filename": filename, "progress": None, "remaining_s": None,
           "nozzle": _cc1_temp(status.get("TempOfNozzle"), status.get("TempTargetNozzle")),
           "bed": _cc1_temp(status.get("TempOfHotbed"), status.get("TempTargetHotbed")),
           "errors": [job["ErrorNumber"]] if isinstance(job.get("ErrorNumber"), int) and job.get("ErrorNumber") else [],
           "last_result": ""}
    if cc1_is_idle(status):
        out["state"], out["state_text"] = "idle", "Idle"
        out["last_result"] = {9: "complete", 8: "cancelled"}.get(job_code, "")
    elif job_code == 14:
        out["state"], out["state_text"] = "error", "Stopped on error"
    elif job_code in (5, 6):
        out["state"], out["state_text"] = "paused", CC1_PRINT_TEXT[job_code]
    elif 1 in codes or job_code in (13, 16, 18, 19, 20, 21):
        # A job is running (or warming up for one): the bed is taken.
        out["state"], out["state_text"] = "printing", CC1_PRINT_TEXT.get(job_code, "Printing")
    else:
        known = [CC1_MACHINE_TEXT[c] for c in codes if c in CC1_MACHINE_TEXT and c != 0]
        out["state_text"] = known[0] if known else (CC1_PRINT_TEXT.get(job_code) or "Busy")
    if out["state"] in ("printing", "paused"):
        progress = job.get("Progress")
        if isinstance(progress, (int, float)) and not isinstance(progress, bool):
            out["progress"] = max(0.0, min(100.0, float(progress)))
        total, done = job.get("TotalTicks"), job.get("CurrentTicks")
        if isinstance(total, (int, float)) and isinstance(done, (int, float)) and total > 0:
            out["remaining_s"] = max(0, int(total - done))     # seconds on the FDM printer
    if out["errors"] and out["state"] == "idle":
        out["state_text"] = "Idle (error %s)" % ", ".join(str(e) for e in out["errors"])
    return out


class _WebSocket:
    """A small WebSocket client for one short conversation with a printer (text frames, ping/pong,
    a proper close). Farm Send's websocket_rpc() is one-shot JSON-RPC; SDCP needs several messages."""

    def __init__(self, host, port, path="/websocket", timeout=6):
        self.host, self.port, self.timeout = host, port, timeout
        self._buffer = b""
        try:
            self.sock = socket.create_connection((host, port), timeout=timeout)
        except PermissionError:
            raise
        except (socket.timeout, TimeoutError):
            raise FarmError("Cannot reach printer: timed out")
        except OSError as error:
            raise FarmError("Cannot reach printer: %s" % (error.strerror or error))
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            self.sock.sendall(("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key)).encode("ascii"))
            deadline = time.monotonic() + timeout
            while b"\r\n\r\n" not in self._buffer:
                if len(self._buffer) > 65536:
                    raise FarmError("Printer sent an oversized reply")
                self._fill(len(self._buffer) + 1, deadline)
            head, _, self._buffer = self._buffer.partition(b"\r\n\r\n")
            first = head.split(b"\r\n")[0]
            if b" 101 " not in first + b" ":
                debug("ws", "%s:%d%s handshake refused: %s %s" % (host, port, path, first[:60].decode("latin-1"),
                                                                 self._buffer[:60].decode("latin-1")))
                if b" 500 " in first + b" " or b"too many" in (head + self._buffer).lower():
                    raise FarmError("The printer is already talking to as many apps as it allows (Elegoo app, a slicer, "
                                    "other Farm Send windows). Close one, or wait a moment.")
                raise FarmError("The printer refused the connection on port %d" % port)
        except (socket.timeout, TimeoutError):
            self._drop()
            raise FarmError("Printer did not answer in time")
        except OSError as error:
            self._drop()
            if isinstance(error, PermissionError):
                raise
            raise FarmError("Lost connection to printer: %s" % (error.strerror or error))
        except Exception:
            self._drop()
            raise

    def _fill(self, count, deadline):
        while len(self._buffer) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout()
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise FarmError("Printer closed the connection")
            self._buffer += chunk

    def _send_frame(self, opcode, payload=b""):
        mask = os.urandom(4)
        size = len(payload)
        if size < 126:
            head = bytes([0x80 | opcode, 0x80 | size])
        elif size < 65536:
            head = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack("!H", size)
        else:
            head = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack("!Q", size)
        self.sock.sendall(head + mask + bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload)))

    def send_json(self, value):
        text = json.dumps(value, separators=(",", ":"))
        debug("sdcp", "%s send %s" % (self.host, debug_reply(text)))
        self._send_frame(1, text.encode("utf-8"))

    def receive(self, deadline):
        """The next text message, parsed: a dict or a list. "pong" and pings are handled here.
        Raises socket.timeout at the deadline."""
        message = bytearray()
        for _ in range(MAX_WS_FRAMES):
            self._fill(2, deadline)
            final, opcode, length = self._buffer[0] & 0x80, self._buffer[0] & 0x0F, self._buffer[1] & 0x7F
            offset = 2
            if length == 126:
                self._fill(4, deadline)
                length, offset = struct.unpack("!H", self._buffer[2:4])[0], 4
            elif length == 127:
                self._fill(10, deadline)
                length, offset = struct.unpack("!Q", self._buffer[2:10])[0], 10
            if length > MAX_REPLY_BYTES or len(message) + length > MAX_REPLY_BYTES:
                raise FarmError("Printer sent an oversized reply")
            self._fill(offset + length, deadline)
            data, self._buffer = self._buffer[offset:offset + length], self._buffer[offset + length:]
            if opcode == 8:
                raise FarmError("Printer closed the connection")
            if opcode == 9:
                self._send_frame(10, bytes(data))
                continue
            if opcode not in (0, 1):
                continue
            message += data
            if not final:
                continue
            text = bytes(message).decode("utf-8", errors="replace").strip()
            message = bytearray()
            debug("sdcp", "%s got %s" % (self.host, debug_reply(text[:16384])))
            # Some firmware puts the message length in front of the JSON: "123{...}".
            text = re.sub(r"^\d+(?=[\[{])", "", text)
            if text in ("pong", "ping", ""):
                continue
            try:
                return json.loads(text)
            except ValueError:
                continue
        raise FarmError("Printer did not answer the request")

    def _drop(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def close(self):
        """Close politely, so the printer frees the connection at once."""
        try:
            self._send_frame(8, struct.pack("!H", 1000))
        except OSError:
            pass
        self._drop()


class ElegooCC1:
    """The first Elegoo Centauri Carbon. See the guard rails above this class."""
    kind = "elegoo_cc1"

    def __init__(self, address, timeout=6, ws_port=None, upload_ports=None):
        self.address = host_of(address)
        self.host = self.address.rsplit(":", 1)[0] if self.address.count(":") == 1 else self.address
        self.timeout = timeout
        self.ws_port = ws_port or CC1_WS_PORT
        self.upload_ports = tuple(upload_ports or CC1_UPLOAD_PORTS)

    # ---- one conversation ------------------------------------------------------------------
    def _open(self):
        return _WebSocket(self.host, self.ws_port, "/websocket", self.timeout)

    def _command(self, sock, cmd, data, wait):
        """Send one command and return the printer's answer to it (Data.Data of the reply).
        Status messages that arrive meanwhile are kept in self._seen_status."""
        if cmd not in CC1_SAFE_COMMANDS:
            raise FarmError("Refused to send command %s to a Centauri Carbon: not known to be safe" % cmd)
        request_id = uuid.uuid4().hex
        sock.send_json({"Id": "", "Data": {"Cmd": cmd, "Data": data, "RequestID": request_id, "MainboardID": "",
                                           "TimeStamp": int(time.time() * 1000), "From": 1}})
        deadline = time.monotonic() + wait
        while True:
            reply = sock.receive(deadline)
            if not isinstance(reply, dict):
                continue
            if isinstance(reply.get("Status"), dict):
                self._seen_status = reply["Status"]
            body = reply.get("Data") if isinstance(reply.get("Data"), dict) else {}
            # Matched by RequestID; or by command, should a firmware not echo the id. Only one command
            # is ever waiting on a connection, so the command number is enough to tell.
            if body.get("RequestID") == request_id or (body.get("Cmd") == cmd and isinstance(body.get("Data"), dict)):
                answer = body.get("Data")
                return answer if isinstance(answer, dict) else {}

    def _read_status(self, sock, wait=None):
        """Ask for the status and wait for it to arrive (it comes as its own message after the answer)."""
        self._seen_status = None
        wait = wait or self.timeout
        deadline = time.monotonic() + wait
        self._command(sock, CC1_CMD_STATUS, {}, wait)
        while self._seen_status is None:
            reply = sock.receive(deadline)
            if isinstance(reply, dict) and isinstance(reply.get("Status"), dict):
                self._seen_status = reply["Status"]
        return self._seen_status

    def _conversation(self, work):
        try:
            sock = self._open()
        except PermissionError:
            raise
        try:
            return work(sock)
        except PermissionError:
            raise
        except (socket.timeout, TimeoutError):
            raise FarmError("Printer did not answer in time")
        except FarmError:
            raise
        except OSError as error:
            raise FarmError("Lost connection to printer: %s" % (error.strerror or error))
        finally:
            sock.close()

    # ---- what Farm Send asks ---------------------------------------------------------------
    def raw_status(self):
        return self._conversation(self._read_status)

    def status(self):
        return normalize_cc1_status(self.raw_status())

    def identify(self):
        def work(sock):
            answer = self._command(sock, CC1_CMD_ATTRIBUTES, {}, self.timeout)
            return answer
        self._conversation(work)
        return {"model": "Elegoo Centauri Carbon"}

    def upload(self, path, filename, progress=None, cancelled=None):
        """Upload one G-code file in 1 MB pieces. Refused unless the printer is idle and not holding a
        file of that name, so a running print's file is never written over."""
        status = self.raw_status()
        if not cc1_is_idle(status):
            raise FarmError("Not uploaded: the printer is %s." % normalize_cc1_status(status)["state_text"].lower())
        current = normalize_cc1_status(status)["filename"]
        if current and current == filename:
            raise FarmError("Not uploaded: the printer's current file has the same name.")
        total = os.path.getsize(path)
        digest = file_md5(path)
        upload_id = uuid.uuid4().hex
        ports = list(self.upload_ports)
        known = _CC1_UPLOAD_PORT.get(self.host)
        if known in ports:
            ports.remove(known)
            ports.insert(0, known)
        port, offset = None, 0
        with open(path, "rb") as handle:
            while True:
                if cancelled and cancelled():
                    raise FarmError("Upload cancelled")
                piece = handle.read(CC1_CHUNK)
                if not piece and offset:
                    break
                tries = [port] if port else ports
                for index, candidate in enumerate(tries):
                    try:
                        self._post_piece(candidate, piece, filename, digest, upload_id, offset, total)
                        port = candidate
                        break
                    except _CC1WrongPort:
                        if index == len(tries) - 1:
                            raise FarmError("The printer did not take the upload on port %s" %
                                            " or ".join(str(p) for p in tries))
                offset += len(piece)
                if progress:
                    progress(offset, total)
                if offset >= total:
                    break
        _CC1_UPLOAD_PORT[self.host] = port
        return filename

    def _post_piece(self, port, piece, filename, digest, upload_id, offset, total):
        boundary = "----FarmSend%s" % uuid.uuid4().hex
        fields = (("Check", "1"), ("S-File-MD5", digest), ("Offset", str(offset)), ("Uuid", upload_id),
                  ("TotalSize", str(total)))
        body = b"".join(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value)).encode("utf-8")
                        for name, value in fields)
        body += ("--%s\r\nContent-Disposition: form-data; name=\"File\"; filename=\"%s\"\r\n"
                 "Content-Type: application/octet-stream\r\n\r\n" % (boundary, filename)).encode("utf-8") + piece + \
                ("\r\n--%s--\r\n" % boundary).encode("ascii")
        try:
            status, raw = http_request("http://%s:%d/uploadFile/upload" % (self.host, port), "POST", body,
                                       {"Content-Type": "multipart/form-data; boundary=%s" % boundary},
                                       timeout=max(self.timeout, 30))
        except FarmError:
            if offset == 0:
                raise _CC1WrongPort()       # nothing listening there: try the other port
            raise
        if status == 404 and offset == 0:
            raise _CC1WrongPort()
        try:
            reply = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        except ValueError:
            reply = {}
        # OrcaSlicer's ElegooLink checks code == "000000"; "success" is accepted too.
        if status >= 300 or not isinstance(reply, dict) or not (reply.get("code") == "000000" or reply.get("success") is True):
            detail = ""
            messages = reply.get("messages") if isinstance(reply, dict) else None
            if isinstance(messages, list) and messages and isinstance(messages[0], dict):
                detail = " (code %s)" % messages[0].get("message")
            raise FarmError("The printer refused the upload (HTTP %d%s)" % (status, detail))

    def start_print(self, filename, options=None):
        """Start an uploaded file. The start command goes out once; it is never repeated."""
        options = options or {}
        data = {"Filename": "/local/%s" % filename, "StartLayer": 0,
                "Calibration_switch": 1 if options.get("bed_leveling") else 0,
                "PrintPlatformType": 1 if str(options.get("bed_type") or "").lower() == "cool plate" else 0,
                "Tlp_Switch": 1 if options.get("timelapse") else 0}

        def work(sock):
            # A new file is checked by the printer first; it cannot start until that is done.
            deadline = time.monotonic() + CC1_FILE_CHECK_WAIT
            while True:
                status = self._read_status(sock)
                if 8 not in _cc1_codes(status.get("CurrentStatus")) or time.monotonic() > deadline:
                    break
                time.sleep(1.0)
            if not cc1_is_idle(status):                     # checked again right before the start
                raise NotStarted("Uploaded, but not started: the printer is %s." % normalize_cc1_status(status)["state_text"].lower())
            try:
                answer = self._command(sock, CC1_CMD_START, data, CC1_START_ACK_WAIT)
            except (socket.timeout, TimeoutError):
                answer = None
            if answer is None:
                try:
                    after = normalize_cc1_status(self._read_status(sock))
                except (socket.timeout, TimeoutError, FarmError):
                    after = {}
                if after.get("state") == "printing":
                    return ""
                raise FarmError("The printer did not confirm the start and now shows %s. Farm Send does not send the "
                                "start again; check the printer." % (after.get("state_text") or "no status").lower())
            ack = answer.get("Ack", 0)
            if ack:
                raise NotStarted("The printer refused to start: %s (code %s)" % (CC1_START_ACKS.get(ack, "unknown reason"), ack))
            return ""
        return self._conversation(work)

    def cancel_print(self):
        def work(sock):
            answer = self._command(sock, CC1_CMD_STOP, {}, self.timeout)
            if answer.get("Ack", 0):
                raise FarmError("The printer did not stop the print (code %s)" % answer.get("Ack"))
        self._conversation(work)


class _CC1WrongPort(Exception):
    pass


# --------------------------------------------------------------------------------------
# Moonraker (Snapmaker U1 and other Klipper printers)
# --------------------------------------------------------------------------------------

_MOONRAKER_NOZZLES = {}   # {address: (nozzle diameter or None, monotonic time read)}


class Moonraker:
    kind = KIND_MOONRAKER

    def __init__(self, address, api_key="", timeout=6):
        self.address = host_of(address)
        self.api_key = api_key or ""
        self.timeout = timeout

    def _headers(self, extra=None):
        headers = dict(extra or {})
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        return headers

    def _get(self, path, timeout=None):
        return http_json("http://%s%s" % (self.address, path), headers=self._headers(), timeout=timeout or self.timeout)

    def _post(self, path, timeout=None):
        return http_json("http://%s%s" % (self.address, path), method="POST", data=b"", headers=self._headers(),
                         timeout=timeout or self.timeout)

    def identify(self):
        info = (self._get("/printer/info").get("result") or {})
        model = ""
        try:
            objects = self._get("/printer/objects/query?configfile=settings").get("result", {})
            settings = objects.get("status", {}).get("configfile", {}).get("settings", {})
            if any(key.startswith("extruder") for key in settings) and "extruder3" in settings:
                model = "Snapmaker U1"
        except FarmError:
            pass
        try:
            machine = self._get("/machine/system_info").get("result", {}).get("system_info", {})
            product = (machine.get("product_info") or {}).get("machine_type") or ""
            if product:
                model = product
        except FarmError:
            pass
        return {"model": model, "name": info.get("hostname", ""), "serial": "", "firmware": info.get("software_version", "")}

    def status(self):
        reply = self._get("/printer/objects/query?print_stats&virtual_sdcard&heater_bed&display_status&toolhead&extruder"
                          "&extruder1&extruder2&extruder3&print_task_config")
        status = reply.get("result", {}).get("status", {})
        filename = (status.get("print_stats") or {}).get("filename") or ""
        active = (status.get("print_stats") or {}).get("state") in ("printing", "paused")
        out = normalize_moonraker_status(status, self._klippy_state, self._estimated_time(filename) if active else None)
        out["last_job"] = self.last_job()
        out["last_job_file"] = getattr(self, "last_job_file", "")
        out["nozzle_size"] = self.nozzle_size()
        return out

    def nozzle_size(self):
        """The nozzle diameter in the printer's own config (first extruder), asked once per printer. The
        U1's OrcaSlicer presets carry none, so without this the nozzle check never ran on a U1."""
        known = _MOONRAKER_NOZZLES.get(self.address)
        if known is None or time.monotonic() - known[1] > 600:      # read again every 10 minutes
            try:
                settings = ((self._get("/printer/objects/query?configfile=settings").get("result") or {})
                            .get("status", {}).get("configfile", {}).get("settings", {}))
                value = (settings.get("extruder") or {}).get("nozzle_diameter")
                known = (float(value) if isinstance(value, (int, float)) and value > 0 else None, time.monotonic())
                _MOONRAKER_NOZZLES[self.address] = known
            except FarmError:
                # Not asked again for 10 minutes either way (a failing query would otherwise run every poll).
                known = (known[0] if known else None, time.monotonic())
                _MOONRAKER_NOZZLES[self.address] = known
        return known[0]

    def last_job(self):
        """The printer's own id of its newest print job (Moonraker job history), or None when unknown.
        A different id than when the bed was cleared means a print ran that Farm Send did not see
        (started at the printer, from another slicer, or while no panel was open)."""
        try:
            jobs = (self._get("/server/history/list?limit=1&order=desc").get("result") or {}).get("jobs") or []
        except FarmError:
            return None
        job = jobs[0].get("job_id") if jobs and isinstance(jobs[0], dict) else None
        self.last_job_file = str(jobs[0].get("filename") or "") if job else ""
        return str(job) if job else None

    def _estimated_time(self, filename):
        """The slicer's time estimate for a file, asked once per file and remembered."""
        if not filename:
            return None
        key = (self.address, filename)
        if key not in _MOONRAKER_ESTIMATES:
            try:
                reply = self._get("/server/files/metadata?filename=%s" % urllib.parse.quote(filename))
                value = (reply.get("result") or {}).get("estimated_time")
            except FarmError:
                return None   # not remembered: ask again on the next poll
            if len(_MOONRAKER_ESTIMATES) > 64:
                _MOONRAKER_ESTIMATES.clear()
            _MOONRAKER_ESTIMATES[key] = float(value) if isinstance(value, (int, float)) and value > 0 else None
        return _MOONRAKER_ESTIMATES[key]

    def _klippy_state(self):
        return (self._get("/printer/info").get("result") or {})

    def list_files(self, limit=None):
        reply = self._get("/server/files/list?root=gcodes", timeout=15)
        return [entry.get("path", "") for entry in reply.get("result") or []]

    def list_stored(self):
        """Every stored G-code file as {name, modified, size}."""
        reply = self._get("/server/files/list?root=gcodes", timeout=20)
        return [{"name": str(entry.get("path") or ""), "modified": float(entry.get("modified") or 0), "size": int(entry.get("size") or 0)}
                for entry in reply.get("result") or []
                if isinstance(entry, dict) and str(entry.get("path") or "").lower().endswith((".gcode", ".g", ".gco"))]

    def delete_files(self, names, progress=None, cancelled=None):
        names, done = list(names), 0
        for name in names:
            if cancelled is not None and cancelled():
                break
            self.delete_file(name)
            done += 1
            if progress is not None:
                progress(done, len(names))
        return done

    def delete_file(self, filename):
        http_json("http://%s/server/files/gcodes/%s" % (self.address, urllib.parse.quote(filename)), method="DELETE",
                  headers=self._headers(), timeout=self.timeout)

    def print_seconds(self):
        """The printer's lifetime print time in seconds, from Moonraker's job history, or None."""
        totals = ((self._get("/server/history/totals").get("result") or {}).get("job_totals") or {})
        value = totals.get("total_print_time")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None

    def list_videos(self):
        """The time-lapse recordings a Snapmaker keeps, one entry per recording (see video_sets).
        None when the printer has no camera folder to list."""
        try:
            reply = self._get("/server/files/list?root=camera", timeout=20)
        except FarmError:
            return None
        return video_sets(reply.get("result") or [])

    def delete_videos(self, items, progress=None, cancelled=None):
        """Remove each recording with its pictures. Returns how many recordings were worked through.

        On a Snapmaker U1 the camera folder is read-only to the file API (HTTP 405), so a recording
        is removed through Snapmaker's camera service by the 14-digit time its name ends with, as
        Snapmaker's own app does. Verified on a U1 on 2026-11-21: its video, picture and cover went.
        Other printers, and pictures with no such time, are removed file by file."""
        items, done = list(items), 0
        service = True
        for item in items:
            if cancelled is not None and cancelled():
                break
            stamp = re.search(r"_(\d{14})$", os.path.basename(str(item.get("name") or "")))
            if stamp and service:
                try:
                    websocket_rpc(self.address, "camera.delete_timelapse_instance", {"date_index": stamp.group(1)}, timeout=30)
                    stamp = "done"
                except RpcError as error:
                    if error.code != -32601:
                        raise FarmError("Could not remove the recording: %s" % error)
                    service = False     # not a Snapmaker: fall back to the file API
            if stamp != "done":
                for part in item.get("parts") or []:
                    http_json("http://%s/server/files/camera/%s" % (self.address, urllib.parse.quote(part)), method="DELETE",
                              headers=self._headers(), timeout=self.timeout)
            done += 1
            if progress is not None:
                progress(done, len(items))
        return done

    def upload(self, path, filename, progress=None, cancelled=None):
        size = os.path.getsize(path)
        if size <= 0:
            raise FarmError("The G-code file is empty")
        boundary = "----farmsend" + uuid.uuid4().hex
        head = ("--%s\r\nContent-Disposition: form-data; name=\"root\"\r\n\r\ngcodes\r\n"
                "--%s\r\nContent-Disposition: form-data; name=\"print\"\r\n\r\nfalse\r\n"
                "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n" % (boundary, boundary, boundary, filename.replace('"', "_"))
                ).encode("utf-8")
        tail = ("\r\n--%s--\r\n" % boundary).encode("utf-8")
        total = len(head) + size + len(tail)
        host, _, port = self.address.partition(":")
        connection = http.client.HTTPConnection(host, int(port or 80), timeout=60)
        try:
            connection.putrequest("POST", "/server/files/upload")
            connection.putheader("Content-Type", "multipart/form-data; boundary=%s" % boundary)
            connection.putheader("Content-Length", str(total))
            if self.api_key:
                connection.putheader("X-Api-Key", self.api_key)
            connection.endheaders()
            connection.send(head)
            sent = 0
            with open(path, "rb") as handle:
                while True:
                    if cancelled is not None and cancelled():
                        raise FarmError("Upload cancelled")
                    chunk = handle.read(256 * 1024)
                    if not chunk:
                        break
                    connection.send(chunk)
                    sent += len(chunk)
                    if progress is not None:
                        progress(sent, size)
            if sent != size:
                raise FarmError("The G-code file changed while uploading")
            connection.send(tail)
            connection.sock.settimeout(180)
            response = connection.getresponse()
            body = response.read()
        except (FarmError, PermissionError):
            raise
        except ConnectionRefusedError:
            raise FarmError("Cannot reach printer: connection refused")
        except (socket.timeout, TimeoutError):
            raise FarmError("Upload failed: the printer stopped responding")
        except (OSError, http.client.HTTPException) as error:
            raise FarmError("Upload failed: %s" % (getattr(error, "strerror", None) or error))
        finally:
            connection.close()
        if response.status in (401, 403):
            raise FarmError("Access denied (HTTP %d). Check the API key." % response.status)
        if response.status >= 300:
            raise FarmError("Upload failed: HTTP %d %s" % (response.status, body[:200].decode("utf-8", errors="replace")))
        try:
            item = json.loads(body.decode("utf-8", errors="replace")).get("result", {}).get("item", {})
            return item.get("path") or filename
        except ValueError:
            return filename

    def start_print(self, filename, options=None):
        """Start a file already on the printer.

        Snapmaker firmware decides bed leveling, flow calibration and time-lapse from options that
        travel WITH the start request (server.files.start_local_print, websocket only). A plain
        Moonraker start carries none, and the printer then silently skips auto bed leveling. So the
        Snapmaker call is tried first; a printer that does not know it gets the standard start."""
        options = options or {}
        table = toolhead_map_table(options.get("toolhead_map"))
        remapped = any(slot != tool for slot, tool in table)
        params = {"type": "gcode", "path": filename, "options": {
            "map_table": table,
            "bed_level": 1 if options.get("bed_leveling", True) else 0,
            "flow_calibrate": 1 if options.get("flow_calibrate", False) else 0,
            "time_lapse_camera": 1 if options.get("timelapse", False) else 0,
        }}
        try:
            result = websocket_rpc(self.address, "server.files.start_local_print", params, timeout=30)
        except RpcError as error:
            text = str(error).lower()
            if error.code == -32601 or "not found" in text or "unknown method" in text:
                if remapped:
                    # A plain start cannot carry the mapping: it would print from the sliced toolhead.
                    raise NotStarted("Not started: this printer cannot print from a different toolhead than the file was sliced for.")
                try:
                    self._post("/printer/print/start?filename=%s" % urllib.parse.quote(filename), timeout=30)
                except FarmError as refusal:
                    # An HTTP error is the printer answering no; only a lost answer may have started it.
                    if str(refusal).startswith(("HTTP ", "Access denied")):
                        raise NotStarted("Printer refused to start the print: %s" % refusal)
                    raise
                return "standard"
            raise NotStarted("Printer refused to start the print: %s" % error)
        if isinstance(result, dict) and str(result.get("state", "")).lower() not in ("success", "ok", ""):
            raise NotStarted("Printer refused to start the print: %s" % (result.get("message") or result.get("state")))
        return "snapmaker"

    def cancel_print(self):
        self._post("/printer/print/cancel", timeout=30)

    def keep_parts(self, keep, cancelled=None, wait=None):
        """Right after a start: print only the first `keep` labelled parts of the plate and skip the rest.

        The printer lists the plate's parts a moment after the file starts. The skip commands then
        wait in the printer's queue until its first heat-up pause ends, and take effect before
        anything is extruded (seen on a U1: 26 of 28 skipped, 0 mm used). Returns (kept, total).
        Raises FarmError when the skips cannot be confirmed; the caller must then stop the print."""
        wait = KEEP_PARTS_WAIT if wait is None else wait
        deadline = time.monotonic() + wait
        query = "/printer/objects/query?exclude_object&print_stats=state"
        names = []
        while not names:
            if cancelled is not None and cancelled():
                raise FarmError("cancelled")
            status = (self._get(query).get("result") or {}).get("status") or {}
            names = [str(o.get("name")) for o in (status.get("exclude_object") or {}).get("objects") or [] if o.get("name")]
            if names:
                break
            if (status.get("print_stats") or {}).get("state") not in ("printing", "paused") and time.monotonic() > deadline - wait + 20:
                raise FarmError("the printer is not printing")
            if time.monotonic() > deadline:
                raise FarmError("the printer did not list the parts on this plate")
            time.sleep(KEEP_PARTS_POLL)
        total = len(names)
        if not 1 <= keep <= total:
            raise FarmError("the plate has %d parts" % total)
        skip = names[keep:]
        for start in range(0, len(skip), 20):          # a few at a time keeps each request short
            script = "\n".join("EXCLUDE_OBJECT NAME=%s" % name for name in skip[start:start + 20])
            self._post("/printer/gcode/script?script=%s" % urllib.parse.quote(script), timeout=max(30, deadline - time.monotonic()))
        for _ in range(20):                            # the printer's own list is the proof
            status = (self._get(query).get("result") or {}).get("status") or {}
            if len((status.get("exclude_object") or {}).get("excluded_objects") or []) == len(skip):
                return keep, total
            time.sleep(KEEP_PARTS_POLL)
        raise FarmError("the printer did not confirm the skipped parts")


_MOONRAKER_ESTIMATES = {}


def count_objects(path):
    """How many separately labelled parts the G-code defines (Klipper EXCLUDE_OBJECT_DEFINE lines).
    0 when the slicer did not label objects, as on a Centauri Carbon 2."""
    found = 0
    with open(path, "rb") as handle:
        for line in handle:
            if line.startswith(b"EXCLUDE_OBJECT_DEFINE"):
                found += 1
    return found


def moonraker_remaining(progress, elapsed, estimated_time=None):
    """Seconds left. progress is 0..1 of the print, elapsed is Klipper's print_duration.

    With the slicer's estimate: the unprinted share of it. Without: extrapolate from elapsed
    time, but only once enough has printed, because print_duration also counts heating and bed
    leveling and that swamps the early figure (29 hours shown for a 5 hour job at 1%)."""
    if estimated_time:
        return int(estimated_time * (1.0 - progress))
    if isinstance(elapsed, (int, float)) and progress >= 0.10:
        return int(elapsed / progress - elapsed)
    return None


def normalize_moonraker_status(status, klippy_info=None, estimated_time=None):
    stats = status.get("print_stats") or {}
    sdcard = status.get("virtual_sdcard") or {}
    raw_state = str(stats.get("state") or "").lower()
    mapping = {"standby": ("idle", "Idle"), "complete": ("idle", "Idle (last print complete)"),
               "cancelled": ("idle", "Idle (last print cancelled)"), "printing": ("printing", "Printing"),
               "paused": ("paused", "Paused"), "error": ("error", "Error")}
    state, text = mapping.get(raw_state, ("busy", raw_state.capitalize() or "Unknown"))
    result = raw_state if raw_state in ("complete", "cancelled") else ""
    if not raw_state and klippy_info is not None:
        info = klippy_info()
        if info.get("state") != "ready":
            state, text = "error", "Klipper: %s" % (info.get("state_message") or info.get("state") or "not ready").splitlines()[0]
    if state == "error" and stats.get("message"):
        text = "Error: %s" % str(stats["message"]).splitlines()[0]
    out = {"state": state, "state_text": text, "filename": stats.get("filename") or "", "progress": None,
           "remaining_s": None, "nozzle": None, "bed": _temp(status.get("heater_bed")), "errors": [],
           "last_result": result,
           "reason": moonraker_reason(stats.get("exception")) if state in ("paused", "error") else ""}
    if isinstance(stats.get("filament_used"), (int, float)):
        out["extruded_mm"] = float(stats["filament_used"])      # 0 while a print is still heating
    # Report the hottest tool: on a tool changer the parked tools sit near ambient.
    tools = [_temp(status.get(name)) for name in ("extruder", "extruder1", "extruder2", "extruder3")]
    tools = [tool for tool in tools if tool]
    if tools:
        out["nozzle"] = max(tools, key=lambda tool: (tool["target"], tool["current"]))
    out["tools"] = _moonraker_tools(status.get("print_task_config"))
    out["has_print_options"] = isinstance(status.get("print_task_config"), dict)
    if state in ("printing", "paused"):
        # The slicer's own progress (M73, which Klipper reports as display_status and the printer's screen
        # shows) before the share of the file read: the file's header and start G-code are read before
        # heating, so the file share reads about 1% while the screen still says 0%.
        progress = (status.get("display_status") or {}).get("progress")
        if not isinstance(progress, (int, float)) or isinstance(progress, bool):
            progress = sdcard.get("progress")
        if isinstance(progress, (int, float)) and not isinstance(progress, bool):
            out["progress"] = max(0.0, min(100.0, float(progress) * 100.0))
            progress = max(0.0, min(1.0, float(progress)))
            out["remaining_s"] = moonraker_remaining(progress, stats.get("print_duration"), estimated_time)
    return out


def _moonraker_tools(config):
    """What a Snapmaker reports as loaded in each toolhead: [{slot, color, type, name, loaded}], name being
    the filament sub type the printer reports (used for the variant check)."""
    if not isinstance(config, dict):
        return []
    colors = config.get("filament_color_rgba") or []
    types = config.get("filament_type") or []
    exists = config.get("filament_exist") or []
    subs = config.get("filament_sub_type") or []
    tools = []
    for index in range(max(len(colors), len(types))):
        raw = str(colors[index]) if index < len(colors) else ""
        tools.append({"slot": index + 1,
                      "color": ("#" + raw[:6]) if re.match(r"^[0-9A-Fa-f]{6}", raw) else "",
                      "type": str(types[index]) if index < len(types) else "",
                      "name": str(subs[index]) if index < len(subs) and subs[index] else "",
                      "loaded": bool(exists[index]) if index < len(exists) else True})
    return tools


# --------------------------------------------------------------------------------------
# Printer registry
# --------------------------------------------------------------------------------------

def make_client(printer, timeout=6):
    kind = printer.get("kind")
    if kind == KIND_CC2:
        return ElegooCC2(printer.get("address", ""), printer.get("access_code", ""), timeout=timeout,
                         mqtt_port=printer.get("mqtt_port") or 1883)
    if kind == KIND_MOONRAKER:
        return Moonraker(printer.get("address", ""), printer.get("api_key", ""), timeout=timeout)
    if kind == KIND_CC1:
        return ElegooCC1(printer.get("address", ""), timeout=timeout, ws_port=printer.get("ws_port"),
                         upload_ports=printer.get("upload_ports"))
    raise FarmError("Unknown printer type: %s" % kind)


def validate_printer(printer):
    name = (printer.get("name") or "").strip()
    address = host_of(printer.get("address"))
    if not name:
        raise FarmError("Give the printer a name")
    if printer.get("kind") not in KINDS:
        raise FarmError("Choose a printer type")
    if not re.match(r"^[A-Za-z0-9._\-]+(:\d{1,5})?$", address):
        raise FarmError("Enter the printer's IP address or host name")
    if not (printer.get("model") or "").strip():
        raise FarmError("Enter the printer model, exactly as the printer preset names it")
    return {
        "id": printer.get("id") or uuid.uuid4().hex[:12],
        "name": name[:60],
        "kind": printer["kind"],
        "address": address,
        "model": printer["model"].strip()[:80],
        "access_code": (printer.get("access_code") or "").strip(),
        "api_key": (printer.get("api_key") or "").strip(),
        "mqtt_port": int(printer.get("mqtt_port") or 0),
        # Ports a test printer listens on; a real Centauri Carbon uses the defaults (0 / empty).
        "ws_port": int(printer.get("ws_port") or 0),
        "upload_ports": [int(port) for port in (printer.get("upload_ports") or [])][:3],
        "nozzle": first_number(printer.get("nozzle")),   # mm, from the printer preset; None when unknown
        # True when the nozzle size was read from the printer itself (no preset gave one): it then follows
        # the printer, e.g. after a nozzle swap.
        "nozzle_learnt": printer.get("nozzle_learnt") is True,
    }


def toolhead_map_table(mapping, count=4):
    """Snapmaker map_table rows [slicer slot index, physical toolhead index], both from 0.

    mapping is {slicer slot: toolhead}, both counted from 1 as the panel shows them; slots not
    named print from their own toolhead. Verified on a U1: the printer reports the table back in
    print_task_config.extruder_map_table and heats the mapped toolhead."""
    table = [[index, index] for index in range(count)]
    for slot, tool in (mapping or {}).items():
        try:
            slot, tool = int(slot), int(tool)
        except (TypeError, ValueError):
            continue
        if 1 <= slot <= count and 1 <= tool <= count:
            table[slot - 1] = [slot - 1, tool - 1]
    return table


COLOR_GAP = 90     # summed RGB difference above which two colors count as different (black vs dark gray passes)


def color_gap(a, b):
    """How far apart two #RRGGBB colors are, 0 when either is missing or unreadable."""
    values = []
    for color in (a, b):
        if not isinstance(color, str) or not re.match(r"^#[0-9a-fA-F]{6}", color):
            return 0
        values.append([int(color[i:i + 2], 16) for i in (1, 3, 5)])
    return sum(abs(x - y) for x, y in zip(*values))


def toolhead_color_problem(tools, tool, color):
    """Why this toolhead would print the wrong color, judged from what the printer reports, or ""."""
    match = [entry for entry in tools or [] if entry.get("slot") == tool]
    if match and match[0].get("loaded") and color_gap(match[0].get("color"), color) > COLOR_GAP:
        return "toolhead %s holds a different color than the plate was sliced with" % tool
    return ""


# Words in a filament's name that make it a different material for printing, so a roll labelled with one
# never stands in for a plate whose filament preset does not name it (a "PETG-CF" roll for a "RAPID PETG"
# plate). Agreed with the user, 2026-11-29; "RAPID" is not one of them.
FILAMENT_VARIANTS = ("CF", "GF", "HF", "PRO", "SILK", "MATTE", "WOOD", "MARBLE", "GLOW", "TRANSLUCENT")


def filament_variants(*texts):
    """The variant words found as whole words in these names: {"CF"} from "PETG-CF"."""
    words = set()
    for text in texts:
        words.update(re.split(r"[^A-Z0-9]+", str(text or "").upper()))
    return {word for word in FILAMENT_VARIANTS if word in words}


def toolhead_problem(tools, tool, material, preset=""):
    """Why a plate cannot print from this toolhead, judged from what the printer reports, or "".

    tools: the printer's toolhead report [{slot, color, type, name, loaded}]; empty when the printer
    reports none, in which case nothing can be checked. preset: the plate's filament preset name, whose
    variant words (CF, PRO...) the loaded roll's name must not exceed."""
    if not tools:
        return ""
    match = [entry for entry in tools if entry.get("slot") == tool]
    if not match:
        return "the printer has no toolhead %s" % tool
    if not match[0].get("loaded"):
        return "toolhead %s reports no filament" % tool
    loaded = str(match[0].get("type") or "").strip().upper()
    wanted = str(material or "").strip().upper()
    if loaded and wanted and loaded != wanted:
        return "toolhead %s holds %s and the plate was sliced for %s" % (tool, loaded, wanted)
    extra = filament_variants(match[0].get("name"), match[0].get("type")) - filament_variants(preset, material)
    if loaded and extra:
        return "toolhead %s holds %s (%s) and the plate was sliced for plain %s" % (
            tool, loaded, ", ".join(sorted(extra)), wanted or loaded)
    return ""


def first_number(value):
    """0.4 from 0.4, "0.4", "0.4,0.4,0.4,0.4", ["0.4", "0.4"] or "0.4;0.4". None when there is none."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if value > 0 else None
    match = re.match(r"\s*(\d+(?:\.\d+)?)", str(value or ""))
    return float(match.group(1)) if match and float(match.group(1)) > 0 else None


def nozzle_mismatch(plate_nozzle, printer_nozzle):
    """Text describing a nozzle-size mismatch, or "" when they agree or either side is unknown."""
    plate, printer = first_number(plate_nozzle), first_number(printer_nozzle)
    if plate is None or printer is None or abs(plate - printer) < 0.01:
        return ""
    return "this plate was sliced for a %g mm nozzle and the printer is set up with %g mm" % (plate, printer)


AUTO_OPEN_MARK = "farm_send_opening"


def auto_open_begin(folder):
    """Leave a mark before the panel is opened by itself. False when the mark of an earlier attempt
    is still there: that attempt never finished, so OrcaSlicer most likely went down while opening
    the panel at start, and it must not be tried again."""
    path = os.path.join(folder, AUTO_OPEN_MARK)
    if os.path.exists(path):
        return False
    write_private(path, "1")
    return True


def auto_open_done(folder):
    try:
        os.remove(os.path.join(folder, AUTO_OPEN_MARK))
    except OSError:
        pass


PRINTER_SECRETS = ("access_code", "api_key")     # held in memory only, never written to disk


class PrinterStore:
    """Printers saved as JSON in the plugin's storage folder, without their LAN access codes or API keys.
    Those are held in this window's memory only: read from the user's OrcaSlicer printer presets
    (set_preset_codes) or typed in the edit form, and gone when OrcaSlicer closes. A code found in a file
    written by an earlier version is not used, and the next save removes it."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self.printers = []
        self.combos = {}
        self.cleanup = dict(DEFAULT_CLEANUP)
        self.video_cleanup = dict(DEFAULT_CLEANUP)
        self.auto_open = True
        self.debug_until = 0.0      # the debug log records until this time (epoch seconds); 0 = off
        self._stamp = None
        self.problem = ""           # why the file could not be read; saving is refused while set
        self._typed = {}            # printer id -> {key: value} typed in this window's edit form
        self._from_presets = {}     # printer address -> {key: value} from OrcaSlicer's printer presets
        self.stale_on_disk = False  # a file holds codes from an earlier version; save() removes them
        self.load()

    def sync(self):
        """Pick up what another OrcaSlicer window saved. Called before every change, so a change made
        here is applied on top of the other window's and neither is lost. True when it reloaded."""
        if file_stamp(self.path) == self._stamp:
            return False
        self.load()
        return True

    def set_cleanup(self, rule):
        self.sync()
        self.cleanup = clean_rule(rule)
        self.save()

    def set_video_cleanup(self, rule):
        """The rule for time-lapse recordings. Recordings are only ever removed by hand."""
        self.sync()
        self.video_cleanup = dict(clean_rule(rule), auto=False)
        self.save()

    def set_auto_open(self, value):
        self.sync()
        self.auto_open = bool(value)
        self.save()

    def set_debug(self, on, now=None):
        """Switch the debug log on for DEBUG_LOG_HOURS, or off."""
        self.sync()
        self.debug_until = ((time.time() if now is None else now) + DEBUG_LOG_HOURS * 3600) if on else 0.0
        self.save()

    def _apply_codes(self, printer):
        """Give a printer the codes this window holds for it: typed ones first, then its preset's."""
        typed = self._typed.get(printer.get("id")) or {}
        preset = self._from_presets.get(printer.get("address")) or {}
        for key in PRINTER_SECRETS:
            printer[key] = typed.get(key) or preset.get(key) or ""

    def code_source(self, printer_id, key):
        """Where the printer's code comes from: "typed", "preset" or "" (none)."""
        printer = self.get(printer_id) or {}
        if (self._typed.get(printer_id) or {}).get(key):
            return "typed"
        if (self._from_presets.get(printer.get("address")) or {}).get(key):
            return "preset"
        return ""

    def set_preset_codes(self, codes):
        """Codes from OrcaSlicer's printer presets: {address: {key: value}}. True when any printer's changed."""
        codes = {address: {key: value for key, value in found.items() if key in PRINTER_SECRETS and value}
                 for address, found in (codes or {}).items() if address}
        if codes == self._from_presets:
            return False
        self._from_presets = codes
        for printer in self.printers:
            self._apply_codes(printer)
        return True

    def load(self):
        self.combos = {}
        self.cleanup = dict(DEFAULT_CLEANUP)
        self.video_cleanup = dict(DEFAULT_CLEANUP)
        self.auto_open = True
        self.debug_until = 0.0
        self._stamp = file_stamp(self.path)
        try:
            data = read_store(self.path)
        except StoreUnreadable as error:
            self.problem = str(error)
            return                  # keep what this window holds; nothing is saved over the file
        self.problem = ("Saved printers were damaged; kept as %s" % read_store.damaged) if read_store.damaged else ""
        self.stale_on_disk = os.path.exists(self._old_codes_file())
        try:
            data = data or {}
            self.printers = [p for p in data.get("printers", []) if isinstance(p, dict) and p.get("id")]
            for printer in self.printers:
                if any(printer.get(key) for key in PRINTER_SECRETS):
                    self.stale_on_disk = True
                self._apply_codes(printer)
            combos = data.get("combos", {})
            if isinstance(combos, dict):
                self.combos = {key: value for key, value in combos.items() if isinstance(value, dict) and value.get("printer")}
            self.cleanup = clean_rule(data.get("cleanup"))
            self.video_cleanup = dict(clean_rule(data.get("video_cleanup")), auto=False)
            self.auto_open = data.get("auto_open") is not False
            until = data.get("debug_until")
            self.debug_until = float(until) if isinstance(until, (int, float)) and until > 0 else 0.0
        except (OSError, ValueError, AttributeError):
            self.printers = []

    def _old_codes_file(self):
        """Where 0.5.3 test builds kept the codes; removed by the next save."""
        return os.path.splitext(self.path)[0] + "_secrets.json"

    def save(self):
        if self.problem and not self.problem.startswith("Saved printers were damaged"):
            raise FarmError("Not saved: " + self.problem)
        with self._lock:
            plain = [{key: value for key, value in p.items() if key not in PRINTER_SECRETS} for p in self.printers]
            replace_private(self.path, json.dumps({"version": 1, "printers": plain, "combos": self.combos,
                                            "cleanup": self.cleanup, "video_cleanup": self.video_cleanup,
                                            "auto_open": self.auto_open, "debug_until": self.debug_until}, indent=2))
            self._stamp = file_stamp(self.path)
            try:
                os.remove(self._old_codes_file())
            except OSError:
                pass
            self.stale_on_disk = False

    def get(self, printer_id):
        for printer in self.printers:
            if printer["id"] == printer_id:
                return printer
        return None

    def upsert(self, printer):
        printer = validate_printer(printer)
        self.sync()
        # A code that differs from the printer's preset was typed here: kept in memory, ahead of the preset's.
        preset = self._from_presets.get(printer["address"]) or {}
        typed = {key: printer[key] for key in PRINTER_SECRETS if printer.get(key) and printer[key] != preset.get(key)}
        if typed:
            self._typed[printer["id"]] = typed
        else:
            self._typed.pop(printer["id"], None)
        self._apply_codes(printer)
        for index, existing in enumerate(self.printers):
            if existing["id"] == printer["id"]:
                self.printers[index] = printer
                break
        else:
            self.printers.append(printer)
        self.save()
        return printer

    def remove(self, printer_id):
        self.sync()
        self.printers = [p for p in self.printers if p["id"] != printer_id]
        self._typed.pop(printer_id, None)
        self.save()

    def set_combo(self, model, printer, process, filaments):
        """Remember which presets to slice with for one printer type."""
        key = model_key(model)
        if not key or not printer:
            raise FarmError("Select a printer preset in OrcaSlicer first")
        self.sync()
        self.combos[key] = {"label": model.strip(), "printer": printer, "process": process or "",
                            "filaments": [name for name in (filaments or []) if name]}
        self.save()
        return key

    def remove_combo(self, key):
        self.sync()
        if self.combos.pop(key, None) is not None:
            self.save()

    def hosts(self):
        return sorted({host_of(p.get("address", "")).split(":")[0] for p in self.printers if p.get("address")})


# --------------------------------------------------------------------------------------
# Cleaning old G-code off the printers
# --------------------------------------------------------------------------------------

DEFAULT_CLEANUP = {"mode": "age", "days": 30, "keep": 50, "auto": False}


def clean_rule(rule):
    """A cleanup rule with every field present and within sane limits."""
    rule = rule if isinstance(rule, dict) else {}
    out = dict(DEFAULT_CLEANUP)
    if rule.get("mode") in ("age", "count"):
        out["mode"] = rule["mode"]
    for key, low, high in (("days", 1, 3650), ("keep", 1, 5000)):
        try:
            out[key] = max(low, min(high, int(rule.get(key, out[key]))))
        except (TypeError, ValueError):
            pass
    out["auto"] = bool(rule.get("auto", False))
    return out


def rule_text(rule):
    rule = clean_rule(rule)
    if rule["mode"] == "count":
        return "keep the newest %d files" % rule["keep"]
    return "keep files newer than %d day%s" % (rule["days"], "" if rule["days"] == 1 else "s")


def files_to_clean(files, rule, protect=(), now=None):
    """The stored files a rule removes, oldest first.

    Never chosen: a protected name (the file being printed), and in age mode a file with no
    date, because "unknown age" is not "old"."""
    rule = clean_rule(rule)
    now = time.time() if now is None else now
    protected = {os.path.basename(str(name)) for name in protect if name}
    newest_first = sorted(files, key=lambda item: item.get("modified") or 0, reverse=True)
    if rule["mode"] == "count":
        chosen = newest_first[rule["keep"]:]
    else:
        limit = now - rule["days"] * 86400
        chosen = [item for item in newest_first if 0 < (item.get("modified") or 0) < limit]
    chosen = [item for item in chosen if os.path.basename(item["name"]) not in protected]
    return sorted(chosen, key=lambda item: item.get("modified") or 0)


VIDEO_TYPES = (".mp4", ".jpg", ".jpeg", ".png")
VIDEO_LIVE = ("monitor",)      # the camera's live picture: never a recording


def video_sets(entries):
    """Group a camera folder listing into recordings: [{name, modified, size, parts, video}].

    A Snapmaker U1 writes each time-lapse as <print>_<time>.mp4 with <print>_<time>.jpg and
    <print>_<time>_cover.jpg next to it; they are kept or removed together. Pictures whose video
    is already gone form a recording of their own. The live camera picture is left out."""
    sets = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or "")
        base, kind = os.path.splitext(path)
        if kind.lower() not in VIDEO_TYPES:
            continue
        stem = base[:-len("_cover")] if base.endswith("_cover") else base
        if os.path.basename(stem).lower() in VIDEO_LIVE:
            continue
        item = sets.setdefault(stem, {"name": stem, "modified": 0.0, "size": 0, "parts": [], "video": False})
        item["parts"].append(path)
        item["size"] += int(entry.get("size") or 0)
        item["modified"] = max(item["modified"], float(entry.get("modified") or 0))
        item["video"] = item["video"] or kind.lower() == ".mp4"
    return list(sets.values())


def videos_to_clean(items, rule, running="", now=None):
    """The recordings a rule removes, oldest first. The recording of the print that is running
    (its name starts with the name of the file being printed) is never chosen."""
    stem = os.path.splitext(os.path.basename(str(running or "")))[0]
    if stem:
        items = [item for item in items if not os.path.basename(item["name"]).startswith(stem)]
    return files_to_clean(items, rule, (), now)


def storage_summary(files):
    dated = [item["modified"] for item in files if item.get("modified")]
    return {"count": len(files), "bytes": sum(item.get("size") or 0 for item in files), "oldest": min(dated) if dated else None}


OLD_LIST_MAX = 300   # old files listed by name in the clean-up dialog, per printer


def old_list(items, kept=()):
    """The files or recordings a clean-up would remove, for the dialog: name, date and size, oldest first.
    kept: item names of the library plates for this printer; a file sent from one of them is marked."""
    rows = []
    for item in items[:OLD_LIST_MAX]:
        name = os.path.basename(str(item.get("name") or ""))
        row = {"name": name, "modified": item.get("modified") or 0, "size": item.get("size") or 0}
        if kept:
            row["kept"] = kept_item(name, kept)
        rows.append(row)
    return rows


def kept_item(filename, items):
    """The library item a file on a printer was sent from, or "". Read from the name Farm Send gave
    the file: <item>_x<parts>_... when sent from the library, <item>_<filament>_<time>_... when
    sliced. A name is not proof the file is the same G-code, only that a kept plate of that name exists."""
    stem = re.sub(r"\.gcode(\.3mf)?$", "", os.path.basename(str(filename or "")), flags=re.I)
    stem = re.sub(r"_\d{8}-\d{6}$", "", stem).lower()
    for item in sorted(set(items), key=len, reverse=True):
        base = safe_filename(strip_model_suffix(item or ""))[:80].lower()
        if base and (stem == base or re.match(re.escape(base) + r"_x\d+(_|$)", stem)
                     or re.fullmatch(re.escape(base) + r"_[^_]+_(\d+h)?\d+m", stem)):
            return item
    return ""


def file_stamp(path):
    """Changes whenever the file is rewritten; None when it does not exist."""
    try:
        info = os.stat(path)
        return (info.st_mtime_ns, info.st_size)
    except OSError:
        return None


def plan_order(remaining, printers, entries):
    """What to start on which free printer to work off `remaining` parts, spread evenly.

    printers: free printers in the order to fill them. entries: the kept plates of the item.
    A printer that can skip parts (not a Centauri Carbon 2, plate labelled part by part) prints
    exactly its share, so ten parts over five such printers is two each. A printer that can only
    print whole plates gets the kept plate nearest its share, and is left out when that plate would
    be more than double the share. With no part-skipping printer at all, whole plates are handed
    out one printer after another until the order is covered (a few extras possible).
    Each pick: printer_id, entry_id, parts (to print there), plate (parts on that kept plate)."""
    def fitting(printer):
        return [e for e in entries if model_matches(e.get("printer_model"), printer.get("model"))
                and not nozzle_mismatch(e.get("nozzle_diameter"), printer.get("nozzle")) and (e.get("parts") or 0) > 0]

    def countable(printer):
        if printer.get("kind") != KIND_MOONRAKER:      # only Klipper printers skip parts
            return []
        return [e for e in fitting(printer) if e.get("objects") == e.get("parts") and e["parts"] > 1]

    usable = [p for p in printers if fitting(p)]
    flexible = [p for p in usable if countable(p)]
    plan = []
    if remaining <= 0 or not usable:
        return plan
    if not flexible:
        for printer in usable:
            if remaining <= 0:
                break
            fits = fitting(printer)
            under = [e for e in fits if e["parts"] <= remaining]
            pick = max(under, key=lambda e: e["parts"]) if under else min(fits, key=lambda e: e["parts"])
            plan.append({"printer_id": printer["id"], "entry_id": pick["id"], "parts": pick["parts"], "plate": pick["parts"]})
            remaining -= pick["parts"]
        return plan
    share = -(-remaining // len(usable))
    for printer in usable:
        if printer in flexible or remaining <= 0:
            continue
        fits = fitting(printer)
        over = [e for e in fits if share <= e["parts"] <= 2 * share]
        under = [e for e in fits if e["parts"] < share]
        pick = min(over, key=lambda e: e["parts"]) if over else (max(under, key=lambda e: e["parts"]) if under else None)
        if pick is not None:
            plan.append({"printer_id": printer["id"], "entry_id": pick["id"], "parts": pick["parts"], "plate": pick["parts"]})
            remaining -= pick["parts"]
    while remaining > 0 and flexible:
        base, extra = divmod(remaining, len(flexible))
        for index, printer in enumerate(list(flexible)):
            want = base + (1 if index < extra else 0)
            plates = countable(printer)
            pick = min([e for e in plates if e["parts"] >= want] or [max(plates, key=lambda e: e["parts"])], key=lambda e: e["parts"])
            count = min(want, pick["parts"])
            if count > 0:
                plan.append({"printer_id": printer["id"], "entry_id": pick["id"], "parts": count, "plate": pick["parts"]})
                remaining -= count
        break       # one plate per printer: whatever is still left waits for the next round
    order = {p["id"]: n for n, p in enumerate(printers)}
    return sorted(plan, key=lambda pick: order[pick["printer_id"]])


RESERVE_TTL_S = 3600   # a reserved order plate counts for an hour at most: an upload plus part skipping takes far less


class OrderBook:
    """Orders being worked off, kept in a file so an unfinished order survives a restart.

    An order: item, quantity wanted, optional toolhead and note, and the plates started for it.
    A plate is "printing" from its start until the user clears that bed and says how many parts
    were good; only then does it count toward the order."""

    def __init__(self, path):
        # RLock: a change (load, change, save) holds it whole, so a status refresh on another thread of this
        # window never reloads in the middle of it and loses the change.
        self.path, self._lock, self._stamp = path, threading.RLock(), None
        self.load()

    def sync(self):
        """As PrinterStore.sync: reload when another window rewrote the file."""
        with self._lock:
            if file_stamp(self.path) == self._stamp:
                return False
            self.load()
            return True

    def load(self):
        self._stamp = file_stamp(self.path)
        try:
            data = read_store(self.path)
        except StoreUnreadable as error:
            self.problem = str(error)
            if not hasattr(self, "orders"):
                self.orders, self.toolhead_names = [], ["", "", "", ""]
            return                  # keep what this window holds; nothing is saved over the file
        self.problem = ("Orders were damaged; kept as %s" % read_store.damaged) if read_store.damaged else ""
        self.orders, self.toolhead_names = [], ["", "", "", ""]
        data = data or {}
        try:
            self.orders = [o for o in data.get("orders", []) if isinstance(o, dict) and o.get("id")]
            names = data.get("toolhead_names")
            if isinstance(names, list):
                self.toolhead_names = ([str(n)[:20] for n in names] + [""] * 4)[:4]
        except (OSError, ValueError, AttributeError):
            pass

    def save(self):
        if self.problem and not self.problem.startswith("Orders were damaged"):
            raise FarmError("Not saved: " + self.problem)
        with self._lock:
            replace_private(self.path, json.dumps({"version": 1, "orders": self.orders,
                                                   "toolhead_names": self.toolhead_names}, indent=1))
            self._stamp = file_stamp(self.path)

    def get(self, order_id):
        return next((o for o in self.orders if o["id"] == order_id), None)

    def add(self, item, quantity, toolhead=None, note=""):
        order = {"id": uuid.uuid4().hex[:10], "item": item, "quantity": quantity, "toolhead": toolhead,
                 "note": note, "created": time.time(), "plates": []}
        self._changing(lambda: self.orders.append(order))
        return order

    def delete(self, order_id):
        """Remove an order; refused while one of its plates is being started (reserved and not stale), whose
        start would otherwise confirm into an order that no longer exists (0.6.12 and older)."""
        def change():
            order = self.get(order_id)
            if order and any(p.get("state") == "reserved" and not self.stale(p) for p in order["plates"]):
                raise FarmError("Not deleted: a plate of this order is being started on %s. Delete it once the "
                                "start has finished." % next(p.get("printer_name") or "a printer" for p in order["plates"]
                                                             if p.get("state") == "reserved"))
            self.orders = [o for o in self.orders if o["id"] != order_id]
        self._changing(change)

    def set_toolhead_names(self, names):
        def change():
            self.toolhead_names = ([" ".join(str(n).split())[:20] for n in names] + [""] * 4)[:4]
        self._changing(change)

    def open_plate(self, printer_id):
        """(order, plate) still on this printer and not yet counted, or (None, None)."""
        for order in self.orders:
            for plate in order["plates"]:
                if plate.get("printer_id") == printer_id and plate.get("state") == "printing":
                    return order, plate
        return None, None

    def _changing(self, change):
        """Run change() on a fresh copy of the file and save it, with every other OrcaSlicer window kept
        out meanwhile (an OS lock beside the file), so two windows never plan the same parts."""
        lock = _FileLock(self.path + ".lock")
        if not lock.acquire(2):
            raise FarmError("Orders are being changed in another OrcaSlicer window. Try again.")
        try:
            with self._lock:     # taken after the file lock; sync() never waits on the file lock
                # Always read afresh: the file stamp can miss a same-size rewrite within one clock tick.
                self._stamp = None
                self.load()
                kept = (json.loads(json.dumps(self.orders)), list(self.toolhead_names))
                try:
                    result = change()
                    self.save()
                except BaseException as error:
                    # A change that was not saved must not linger in this window (also when the file cannot
                    # be read, where reloading would keep it).
                    self.orders, self.toolhead_names = kept
                    if isinstance(error, OSError):
                        raise FarmError("The orders file could not be saved (%s)." % (error.strerror or error))
                    raise
                return result
        finally:
            lock.release()

    def reserve(self, order_id, printer_id, printer_name, parts, ref, expected=None):
        """Count `parts` of the order as printing on this printer from the moment its start is decided,
        before the upload and before part skipping is confirmed. Before 0.5.2 a plate was recorded only
        after the printer confirmed skipped parts (up to 15 minutes), so Print next could plan the same
        parts again, and a window closed meanwhile never recorded the plate at all."""
        def change():
            order = self.get(order_id)
            if order is None:
                raise FarmError("Not started: that order no longer exists.")
            remaining = self.totals(order)[2]
            if remaining <= 0:
                raise FarmError("Not started: the order is already covered (another printer took the last parts). Plan it again.")
            if expected is not None and remaining != max(0, expected):
                raise FarmError("Not started: the order changed since it was planned (%d to go now, %d then). Plan it again." % (
                    remaining, max(0, expected)))
            if self.open_plate(printer_id)[1] is not None:
                # A plate of an order is still printing or waiting for its count there. Planning from a view
                # that missed it (another window started it moments ago) must never write it off.
                raise FarmError("Not started: this printer still has an order plate that is printing or not "
                                "counted yet. Click Bed cleared and enter the good parts first.")
            for each in self.orders:           # reservations nobody settled (a window closed mid-start)
                each["plates"] = [p for p in each["plates"] if not self.stale(p)]
            if any(p.get("printer_id") == printer_id and p.get("state") == "reserved" for each in self.orders for p in each["plates"]):
                raise FarmError("Not started: another start of an order plate on this printer is in progress.")
            order["plates"].append({"printer_id": printer_id, "printer_name": printer_name, "parts": parts,
                                    "filename": "", "sent_at": time.time(), "state": "reserved", "good": None, "ref": ref})
        self._changing(change)

    def confirm(self, ref, parts=None, filename=""):
        """The printer accepted the start (and kept `parts` parts when it skips some): now printing."""
        def change():
            for plate in self._plates(ref):
                if plate.get("state") != "reserved":
                    continue                   # already settled (by this window or another): never reopen a count
                # A new print was accepted there, so an earlier uncounted plate on that printer was taken off
                # the bed without a count: it yields nothing (as before 0.5.2, when plates were added here).
                for order in self.orders:
                    for other in order["plates"]:
                        if (other is not plate and other.get("printer_id") == plate.get("printer_id")
                                and other.get("state") == "printing"):
                            other.update(state="counted", good=0)
                plate.update(state="printing", filename=filename or plate.get("filename", ""))
                if isinstance(parts, int) and parts > 0:
                    plate["parts"] = parts
        self._changing(change)

    def release(self, ref):
        """Nothing was sent to the printer: the reserved parts go back to the order."""
        def change():
            for order in self.orders:
                order["plates"] = [p for p in order["plates"] if not (p.get("ref") == ref and p.get("state") == "reserved")]
        self._changing(change)

    def _plates(self, ref):
        return [plate for order in self.orders for plate in order["plates"] if ref and plate.get("ref") == ref]

    def count(self, printer_id, good):
        def change():
            order, plate = self.open_plate(printer_id)
            if plate is None:
                return None
            plate.update(state="counted", good=max(0, min(int(good), 99999)))
            return order
        return self._changing(change)

    @staticmethod
    def stale(plate, now=None):
        """A reservation nobody settled (the window that made it closed or crashed): no longer counted."""
        if plate.get("state") != "reserved":
            return False
        age = (time.time() if now is None else now) - float(plate.get("sent_at") or 0)
        return age > RESERVE_TTL_S or age < 0          # a reservation from the future: the clock was set back

    @classmethod
    def totals(cls, order):
        good = sum(p.get("good") or 0 for p in order["plates"] if p.get("state") == "counted")
        printing = sum(p.get("parts") or 0 for p in order["plates"]
                       if p.get("state") == "printing" or (p.get("state") == "reserved" and not cls.stale(p)))
        return good, printing, max(0, order["quantity"] - good - printing)


RUN_LOG_LIMIT = 2000


def run_result(before, now):
    """How a print ended, read from two status reads, or None while nothing ended.
    finished, cancelled, error, or stopped (ended early with no reason reported)."""
    if not before or now.get("state") not in WATCHED_STATES:
        return None
    was, state = before.get("state"), now.get("state")
    if state == "error" and was in ("printing", "paused"):
        return "error"
    if state == "idle" and was in ("printing", "paused"):
        if (now.get("last_result") or "") == "cancelled":
            return "cancelled"
        progress = before.get("progress")
        if now.get("last_result") == "complete" or (isinstance(progress, (int, float)) and progress >= 99):
            return "finished"
        return "stopped"
    return None


class RunLog:
    """Every print the panel started: what, on which printer, when, and how it ended. Kept in one
    file that all OrcaSlicer windows share, newest last, capped at RUN_LOG_LIMIT entries."""

    def __init__(self, path):
        self.path, self._stamp, self.runs, self.problem = path, None, [], ""
        self._lock = threading.RLock()      # starts and endings arrive from different worker threads
        self.sync()

    def sync(self):
        with self._lock:
            self._sync()

    @contextlib.contextmanager
    def _writing(self):
        """A change, made on the file as it is now under an OS file lock: every OrcaSlicer window writes
        endings and pauses, and one window's older copy must not wipe another's change (2026-12-14)."""
        with self._lock:
            lock = _FileLock(self.path + ".lock")
            locked = lock.acquire(2)
            try:
                self._stamp = None
                yield
            finally:
                if locked:
                    lock.release()

    def _sync(self):
        stamp = file_stamp(self.path)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        try:
            data = read_store(self.path)
        except StoreUnreadable as error:
            self.problem = str(error)
            return                  # keep what this window holds; nothing is saved over the file
        self.problem = ("Print history was damaged; kept as %s" % read_store.damaged) if read_store.damaged else ""
        self.runs = []
        data = data or {}
        try:
            self.runs = [run for run in data.get("runs", []) if isinstance(run, dict) and run.get("printer_id")]
        except (OSError, ValueError, AttributeError):
            pass

    def _save(self):
        if self.problem and not self.problem.startswith("Print history was damaged"):
            return                  # never write over a history this window could not read
        try:
            replace_private(self.path, json.dumps({"version": 1, "runs": self.runs[-RUN_LOG_LIMIT:]}, indent=1))
            self._stamp = file_stamp(self.path)
        except OSError:
            pass                    # a history that cannot be written must never stop a print

    def start(self, printer, filename, item="", parts=None, kept=None, source="sliced", toolhead=None):
        with self._writing():
            return self._start(printer, filename, item, parts, kept, source, toolhead)

    def _start(self, printer, filename, item, parts, kept, source, toolhead):
        self._sync()
        run = {"id": uuid.uuid4().hex[:10], "started_at": time.time(), "printer_id": printer.get("id"),
               "printer": printer.get("name", ""), "model": printer.get("model", ""), "file": filename,
               "item": item or "", "parts": parts, "kept": kept, "source": source, "toolhead": toolhead,
               "ended_at": None, "result": None, "good": None}
        self.runs = (self.runs + [run])[-RUN_LOG_LIMIT:]
        self._save()
        return run["id"]

    def drop(self, run_id):
        """Remove a run noted before a start that then certainly did not happen."""
        with self._writing():
            self._sync()
            kept = [run for run in self.runs if run.get("id") != run_id]
            if len(kept) != len(self.runs):
                self.runs = kept
                self._save()

    def _open_run(self, printer_id):
        return next((run for run in reversed(self.runs) if run.get("printer_id") == printer_id), None)

    def end(self, printer_id, result, filename=""):
        """Close the newest run of this printer if it is still open and was this file."""
        with self._writing():
            return self._end(printer_id, result, filename)

    def _end(self, printer_id, result, filename):
        self._sync()
        run = self._open_run(printer_id)
        if run is None or run.get("result"):
            return False
        ours, theirs = os.path.basename(run.get("file") or ""), os.path.basename(filename or "")
        if ours and theirs and ours != theirs:
            return False            # the printer was printing something the panel did not start
        run["result"], run["ended_at"] = result, time.time()
        self._save()
        return True

    def good(self, printer_id, count):
        with self._writing():
            return self._good(printer_id, count)

    def _good(self, printer_id, count):
        self._sync()
        run = self._open_run(printer_id)
        if run is None or run.get("good") is not None:
            return False
        run["good"] = max(0, int(count))
        self._save()
        return True

    def paused(self, printer_id, reason="", filename="", now=None):
        """Note a pause on the open run of this printer (the same file only). Every OrcaSlicer window
        sees the pause; one seen within PAUSE_SAME_S with the same reason is the same pause."""
        now = time.time() if now is None else now
        with self._writing():
            self._sync()
            run = self._open_run(printer_id)
            if run is None or run.get("result"):
                return False
            ours, theirs = os.path.basename(run.get("file") or ""), os.path.basename(filename or "")
            if ours and theirs and ours != theirs:
                return False
            pauses = list(run.get("pauses") or [])
            if any(p.get("reason", "") == (reason or "") and abs(float(p.get("at") or 0) - now) < PAUSE_SAME_S for p in pauses):
                return False
            pauses.append({"at": now, "reason": reason or "", "resumed_at": None})
            run["pauses"] = pauses[-50:]
            self._save()
            return True

    def resumed(self, printer_id, now=None):
        """The open run's last pause is over."""
        now = time.time() if now is None else now
        with self._writing():
            self._sync()
            run = self._open_run(printer_id)
            pauses = (run or {}).get("pauses") or []
            if run is None or run.get("result") or not pauses or pauses[-1].get("resumed_at"):
                return False
            pauses[-1]["resumed_at"] = now
            self._save()
            return True

    def ending(self, printer_id, filename=""):
        """How the newest run of this printer ended early ("cancelled", "stopped", "error"), or "".
        The file is shared by every window and kept across restarts, so Bed cleared can still ask why a
        print was stopped when the printer does not say so itself (the Centauri Carbon 2 only reports a
        print that ran to the end). Only for a run of this file that nobody has given a reason for yet."""
        with self._lock:
            self._sync()
            run = self._open_run(printer_id)
        if run is None or run.get("result") not in ("cancelled", "stopped", "error") or "reason" in run:
            return ""
        ours, theirs = os.path.basename(run.get("file") or ""), os.path.basename(filename or "")
        return run["result"] if ours and ours == theirs else ""

    def reason(self, printer_id, reason, filename=""):
        """Why the newest run of this printer stopped (failed, operator, other or None), told at Bed cleared.
        Only for a run that ended early and was this file: a print started elsewhere has no run here."""
        with self._writing():
            self._sync()
            run = self._open_run(printer_id)
            if run is None or run.get("result") not in ("cancelled", "stopped", "error") or "reason" in run:
                return False
            ours, theirs = os.path.basename(run.get("file") or ""), os.path.basename(filename or "")
            if not ours or ours != theirs:
                return False
            run["reason"] = reason
            self._save()
            return True


PAUSE_SAME_S = 120         # the same pause, seen by another OrcaSlicer window a few reads later
EVENT_LOG_LIMIT = 2000     # history entries kept
EVENT_LOG_DAYS = 180


class EventLog:
    """What happened at the printers, for the user to look back on: prints started, paused, resumed,
    finished, cancelled, stopped, errors, Bed cleared, maintenance due. One file every OrcaSlicer window
    shares, newest last. Every window reads the printers, so an entry another window wrote in the last
    PAUSE_SAME_S seconds for the same printer, kind, file and reason is the same event and is not added again.
    Unlike the debug log it holds names and is never meant for posting; each entry it keeps is also
    written to the debug log, with names hidden, while that is on."""

    def __init__(self, path):
        self.path = path

    def _read(self):
        try:
            data = read_store(self.path)
        except StoreUnreadable:
            return None
        events = (data or {}).get("events") if isinstance(data, dict) else None
        return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []

    def entries(self):
        return self._read() or []

    def add(self, printer, kind, text, level="info", part="", filename="", reason="", progress=None, now=None):
        now = time.time() if now is None else now
        entry = {"at": now, "printer_id": (printer or {}).get("id", ""), "printer": (printer or {}).get("name", ""),
                 "kind": kind, "level": level, "part": part or "", "file": os.path.basename(filename or ""),
                 "reason": reason or "", "progress": progress, "text": text}
        lock = _FileLock(self.path + ".lock")
        if not lock.acquire(2):
            return False
        try:
            events = self._read()
            if events is None:
                return False        # never write over a history that could not be read
            for old in reversed(events):
                if now - float(old.get("at") or 0) > PAUSE_SAME_S:
                    break
                if all(old.get(k) == entry[k] for k in ("printer_id", "kind", "file", "reason")):
                    return False
            keep_after = now - EVENT_LOG_DAYS * 86400
            events = [e for e in events if float(e.get("at") or 0) >= keep_after] + [entry]
            replace_private(self.path, json.dumps({"version": 1, "events": events[-EVENT_LOG_LIMIT:]}, indent=0))
        except OSError:
            return False            # a history that cannot be written must never stop anything
        finally:
            lock.release()
        # The same event goes to the debug log (when it is on), so a trouble report shows it in order with
        # the printer traffic around it. Built from the fields, not the text: the text carries the part name,
        # while file="..." is turned into a code and the printer name into P1, P2... by DebugLog.redact.
        debug("event", '%s %s%s%s%s%s' % (
            entry["printer"] or entry["printer_id"] or "-", kind,
            (" level=%s" % level) if level and level != "info" else "",
            (' reason="%s"' % debug_printer_text(entry["reason"])) if entry["reason"] else "",
            (" progress=%d%%" % round(progress)) if isinstance(progress, (int, float)) else "",
            (' file="%s"' % entry["file"]) if entry["file"] else ""))
        return True


START_PENDING_S = 600      # a start sent to a printer blocks further starts there until it prints, or this long


class StartLog:
    """Starts Farm Send has sent and not yet seen printing, shared by every OrcaSlicer window.

    A start is written here, under an OS lock, before the start request goes out, so a second window
    (or a second click) cannot start another print on the same printer in the seconds before the printer
    reports printing. A start whose reply was lost stays here as "uncertain": the printer may be printing,
    so nothing else is started there until it reports printing or START_PENDING_S passes."""

    def __init__(self, path):
        self.path = path

    def _read(self, strict=False):
        """The noted starts. strict (before a write): a file that cannot be read raises FarmError instead of
        reading as empty, so no write replaces other windows' pending starts (0.6.12 and older did), and a
        damaged one (moved aside) refuses this once, since a pending start may have been in it."""
        try:
            data = read_store(self.path)
        except StoreUnreadable as error:
            if strict:
                raise FarmError("Not started: Farm Send's start record cannot be read (%s), so it cannot tell whether "
                                "another OrcaSlicer window is starting a print there." % error)
            data = None
        if strict and read_store.damaged:
            raise FarmError("Not started: Farm Send's start record was damaged and set aside as %s. Check that no other "
                            "OrcaSlicer window is starting a print on this printer, then send again." % read_store.damaged)
        return data if isinstance(data, dict) else {}

    @staticmethod
    def expired(entry, now=None):
        """Older than START_PENDING_S, or from the future (the clock was set back)."""
        age = (time.time() if now is None else now) - float(entry.get("at") or 0)
        return age > START_PENDING_S or age < 0

    def entry(self, printer_id):
        """The start noted for this printer, expired or not, or None."""
        entry = self._read().get(printer_id)
        return entry if isinstance(entry, dict) else None

    def pending(self, printer_id, now=None):
        entry = self.entry(printer_id)
        return None if entry is None or self.expired(entry, now) else entry

    def begin(self, printer_id, filename, now=None, ref=None, job=None, keep=False):
        """Claim the printer for one start, or raise FarmError when a start is already pending there.
        ref: the order plate reserved for it; job: the printer's newest job id before it. With them the status
        reads can settle the order plate even if this window closes before it does. keep: the printer is told to
        skip parts after the start, so only this window knows the count; the reads leave the plate to it."""
        lock = _FileLock(self.path + ".lock")
        if not lock.acquire(2):
            raise FarmError("Not started: another OrcaSlicer window is starting a print on this printer.")
        try:
            data = self._read(strict=True)
            now = time.time() if now is None else now
            entry = data.get(printer_id)
            if isinstance(entry, dict) and not self.expired(entry, now):
                when = time.strftime("%H:%M", time.localtime(float(entry.get("at") or now)))
                raise FarmError("Not started: a print was started on this printer at %s%s and it has not reported "
                                "printing yet. Check the printer; this clears when it prints, or after %d minutes." % (
                                    when, " (the reply was lost, so it may be printing)" if entry.get("uncertain") else "",
                                    START_PENDING_S // 60))
            data[printer_id] = {"at": now, "file": filename, "uncertain": False, "ref": ref, "job": job, "keep": bool(keep)}
            try:
                replace_private(self.path, json.dumps(data))
            except OSError as error:
                raise FarmError("Not started: the start could not be noted in the plugin's storage folder (%s)." % (
                    error.strerror or error))
        finally:
            lock.release()

    def _change(self, printer_id, entry, before=None):
        lock = _FileLock(self.path + ".lock")
        if not lock.acquire(2):
            debug("start", "start log busy: change for a printer not written")
            return
        try:
            data = self._read(strict=True)
            if entry is None:
                old = data.get(printer_id)
                if not isinstance(old, dict):
                    return
                if before is not None and float(old.get("at") or 0) >= before:
                    return          # a newer start (another window's) took its place meanwhile
                del data[printer_id]
            else:
                data[printer_id] = entry
            replace_private(self.path, json.dumps(data))
        except FarmError as error:
            debug("start", "start log not changed: %s" % error)
        except OSError:
            pass
        finally:
            lock.release()

    def uncertain(self, printer_id, filename, ref=None, job=None):
        """ref: the order plate reserved for this start; job: the printer's newest job id before it."""
        old = self.entry(printer_id) or {}
        self._change(printer_id, {"at": old.get("at") or time.time(), "file": filename, "uncertain": True,
                                  "ref": ref or old.get("ref"), "job": job or old.get("job")})

    def clear(self, printer_id, before=None):
        """Forget the start noted for this printer; with before, only one noted earlier than that time (a
        status read that began before another window's start must not clear that start)."""
        if self.entry(printer_id) is not None:
            self._change(printer_id, None, before)


class BedLog:
    """One small value per printer, kept in a file so it survives restarting OrcaSlicer and is the
    same in every OrcaSlicer window. Used for two things, each in its own file:

    beds: True = clear the bed first, False = the user said it is clear, absent = never seen.
    cleanups: the time old files were last removed automatically.
    bed jobs: the printer's own id of its newest job when its bed was last known clear (a string).

    A change is read, made and written under a thread lock and an OS file lock, from the file as it is
    then. Without them a status read and a send in one window, or two windows, each wrote back their
    older copy and lost the other's change: a "clear the bed first" flag could vanish (2026-12-14).

    fail_closed (the beds file): a file that cannot be read, or was damaged and moved aside, must not make a
    bed that held parts look never seen. While it cannot be read every printer reads "clear the bed first"
    and nothing is written over it; after damage, each printer reads so until it gets a value again
    (0.6.12 and older started from empty and wrote that over the file)."""

    DAMAGED = "_damaged"

    def __init__(self, path, fail_closed=False):
        self.path, self._stamp, self._beds = path, None, {}
        self.fail_closed, self.unreadable = fail_closed, False
        self._lock = threading.RLock()

    def _load(self):
        try:
            info = os.stat(self.path)
            stamp = (info.st_mtime_ns, info.st_size)
        except OSError:
            stamp = None
        if stamp == self._stamp and not self.unreadable:
            return
        if stamp is None:
            self._stamp, self._beds, self.unreadable = None, {}, False
            return
        try:
            data = read_store(self.path)
        except StoreUnreadable:
            self.unreadable = True          # keep what this window had; never save over the file
            return
        self.unreadable = False
        self._stamp, self._beds = stamp, {}
        if read_store.damaged:
            if self.fail_closed:
                self._beds = {self.DAMAGED: time.time()}
                self._write()
            return
        if isinstance(data, dict):
            self._beds = {str(key): value for key, value in data.items() if isinstance(value, (bool, int, float, str))}

    def get(self, printer_id):
        with self._lock:
            self._load()
            if self.fail_closed and (self.unreadable or (self.DAMAGED in self._beds and printer_id not in self._beds)):
                return True
            return self._beds.get(printer_id)

    def _change(self, change):
        """Run change(values) on the values as the file holds them now; it returns True to save."""
        with self._lock:
            lock = _FileLock(self.path + ".lock")
            locked = lock.acquire(2)        # a window that cannot get it in 2 s still saves its own change
            try:
                self._stamp = None          # read afresh: another window may have written since
                self._load()
                if self.unreadable:
                    return                  # writing now would replace a file that may hold other values
                if change(self._beds):
                    self._write()
            finally:
                if locked:
                    lock.release()

    def set(self, printer_id, needs_clearing):
        def change(values):
            if printer_id in values and values[printer_id] == needs_clearing:
                return False
            values[printer_id] = needs_clearing
            return True
        self._change(change)

    def forget(self, printer_id):
        self._change(lambda values: values.pop(printer_id, None) is not None)

    def _write(self):
        try:
            replace_private(self.path, json.dumps(self._beds))
        except OSError:
            pass   # still right in this window; only the sharing and the restart memory are lost
        self._stamp = None


def bed_needs_clearing(known, status):
    """New value for a printer's bed flag after a status read, or None to leave it as it is.

    known: True, False, or None when this printer was never seen. A print that is running leaves a
    part on the bed. A printer first seen idle that reports a completed or cancelled last print is
    assumed to still hold it; after the user says the bed is clear, only a new print sets it again."""
    state = status.get("state")
    if state in ("printing", "paused"):
        # A print that has not extruded anything yet (heating, leveling) has put nothing on the
        # bed, so cancelling it there leaves the bed as it was. Unknown counts as something.
        return None if status.get("extruded_mm") == 0 else True
    if state == "idle" and known is None:
        return bool(status.get("last_result"))
    return None


# --------------------------------------------------------------------------------------
# Maintenance: print hours per printer, and reminders by print hours and/or days
# --------------------------------------------------------------------------------------

MAINTENANCE_FILE = "farm_send_maintenance.json"
MAINT_SEEN_MAX = 400          # history ids remembered per printer; the CC2 keeps only its last 50
MAINT_SOON = 0.1              # "due soon" in the last tenth of an interval

# Maintenance catalogs, one per printer family we support, read 2026-12-03. Each row: (task, days or None,
# on by default). Rows on by default are a new printer's starting list (their ids t1, t2, ... are fixed, so
# printers of one model share ids); the rest are offered under Edit > Add task. Sources:
# - Snapmaker U1: wiki "U1 core components maintenance guide" (its table gives each interval); "Clean PEI
#   sheet" (deep clean every 5-10 prints), "Nozzle cold pull", "Extruder maintenance".
# - Elegoo Centauri Carbon 2: wiki "Printer Maintenance Guide" (tasks, no intervals; the Centauri Carbon page
#   says every 3 months); troubleshooting pages for the nozzle wiper/purge, clogged nozzle, extruder gear and
#   manual bed leveling.
# - Elegoo Centauri Carbon: wiki "Routine Maintenance" (every 3 months).
# - Other Klipper printers: a general list, not from any maker.
# No maker gives print-hour intervals, so those start empty for the user to set.
MAINT_CATALOG = {
    "u1": {"source": "Snapmaker U1 wiki", "tasks": [
        ("Clean and grease the linear shafts", 30, True),
        ("Clean the X carbon rod (no grease)", 30, True),
        ("Check the belt tension", 30, True),
        ("Grease the Z lead screws and nuts", 90, True),
        ("Grease the steel pins and balls", 90, True),
        ("Clean the pogo pins", 120, True),
        ("Deep clean the PEI sheet with dish soap (Snapmaker: every 5-10 prints)", None, False),
        ("Nozzle cold pull", None, False),
        ("Extruder maintenance: clean the gears", None, False)]},
    "cc2": {"source": "Elegoo Centauri Carbon 2 wiki", "tasks": [
        ("Clean the PEI plate", 90, True),
        ("Clean and grease the X/Y shafts", 90, True),
        ("Grease the Z shaft and lead screw", 90, True),
        ("Clean the extruder gear box", 90, True),
        ("Re-tension the X/Y belts", 90, True),
        ("Grease the auto-feeding gears", 90, True),
        ("Check the nozzle wiper and purge chute", None, False),
        ("Check the extruder gear for wear", None, False),
        ("Check the nozzle for clogs", None, False),
        ("Check the bed level", None, False)]},
    "cc1": {"source": "Elegoo Centauri Carbon wiki", "tasks": [
        ("Clean and grease the X shafts", 90, True),
        ("Clean and grease the Y shafts", 90, True),
        ("Clean and grease the Z shafts", 90, True),
        ("Clean and grease the Z lead screws", 90, True),
        ("Clean the Z linear bearing holes", 90, True)]},
    "klipper": {"source": "general list, not from the printer's maker", "tasks": [
        ("Clean and lubricate the rods or rails", 90, True),
        ("Check the belt tension", 30, True),
        ("Clean the nozzle and check for clogs", None, True),
        ("Clean the build plate with dish soap", None, False),
        ("Check frame and toolhead screws", 90, False),
        ("Dust the fans", 90, False)]},
}


def maint_family(kind, model=""):
    """Which maintenance catalog a printer uses."""
    if kind == KIND_CC2:
        return "cc2"
    if kind == KIND_CC1:
        return "cc1"
    if kind == KIND_MOONRAKER and (not model or "u1" in str(model).lower()):
        return "u1"
    return "klipper"


def maint_catalog(kind, model=""):
    """The common tasks offered for this printer: [{name, days, source}]."""
    family = MAINT_CATALOG[maint_family(kind, model)]
    return [{"name": name, "days": days, "source": family["source"]} for name, days, _ in family["tasks"]]


def default_tasks(kind, now=None, model=""):
    now = time.time() if now is None else now
    rows = [(name, days) for name, days, on in MAINT_CATALOG[maint_family(kind, model)]["tasks"] if on]
    return [{"id": "t%d" % index, "name": name, "interval_h": None, "interval_days": days, "done_s": None,
             "done_at": now, "notified": None, "off": False} for index, (name, days) in enumerate(rows, 1)]


def maint_entry(kind, now=None, model=""):
    """A printer's maintenance record before anything is known. A Moonraker printer (Snapmaker U1) reports its
    own print time; anything else is counted by Farm Send from a starting figure (0 until the user enters one)."""
    now = time.time() if now is None else now
    return {"mode": "printer" if kind == KIND_MOONRAKER else "counted", "base_s": 0.0, "base_at": now,
            "base_set": False, "counted_s": 0.0, "seen": [], "printer_s": None, "read_at": None,
            "tasks": default_tasks(kind, now, model)}


def maint_hours_s(entry):
    """The print seconds the reminders count from, or None when not known yet."""
    if entry.get("mode") == "printer":
        return entry.get("printer_s")
    return float(entry.get("base_s") or 0) + float(entry.get("counted_s") or 0)


def maint_count(entry, tasks):
    """Add the prints of a printer's history that ended after the starting figure was taken, each once.
    tasks: [{task_id, begin_time, end_time}] (a CC2's history, or Farm Send's own runs). A print running
    when the figure was taken adds only its time after that. Returns the seconds added."""
    base_at = float(entry.get("base_at") or 0)
    seen = list(entry.get("seen") or [])
    known = set(seen)
    added = 0.0
    for task in tasks:
        key, begin, end = str(task.get("task_id") or ""), task.get("begin_time"), task.get("end_time")
        if not key or key in known or not isinstance(end, (int, float)) or not isinstance(begin, (int, float)):
            continue
        if end <= begin or end <= base_at:
            continue            # not ended yet (end 0), or counted in the starting figure already
        added += end - max(begin, base_at)
        seen.append(key)
        known.add(key)
    entry["seen"] = seen[-MAINT_SEEN_MAX:]
    entry["counted_s"] = float(entry.get("counted_s") or 0) + added
    return added


def maint_task_state(task, hours_s, now=None):
    """{due, soon, left_h, left_days, text} for one task: due when either of its intervals has passed.
    A task switched off is never due."""
    if task.get("off"):
        return {"due": False, "soon": False, "left_h": None, "left_days": None, "text": "off"}
    now = time.time() if now is None else now
    left_h = left_days = None
    due = soon = False
    if task.get("interval_h") and hours_s is not None and task.get("done_s") is not None:
        left_h = float(task["interval_h"]) - (hours_s - float(task["done_s"])) / 3600.0
        due = due or left_h <= 0
        soon = soon or left_h <= float(task["interval_h"]) * MAINT_SOON
    if task.get("interval_days"):
        left_days = float(task["interval_days"]) - (now - float(task.get("done_at") or now)) / 86400.0
        due = due or left_days <= 0
        soon = soon or left_days <= float(task["interval_days"]) * MAINT_SOON
    parts = []
    if left_h is not None:
        parts.append("%s h" % _maint_num(abs(left_h)))
    if left_days is not None:
        parts.append("%s d" % _maint_num(abs(left_days)))
    if due:
        over = [p for p, v in zip(parts, [x for x in (left_h, left_days) if x is not None]) if v <= 0]
        text = "overdue by " + " / ".join(over) if over else "due"
    elif parts:
        text = "due in " + " / ".join(parts)
    else:
        text = "no interval set"
    return {"due": due, "soon": soon and not due, "left_h": left_h, "left_days": left_days, "text": text}


def _maint_num(value):
    return str(int(round(value))) if value >= 10 else ("%.1f" % value).rstrip("0").rstrip(".")


def clean_tasks(tasks, old_tasks, hours_s, now=None, trust_ids=False):
    """Tasks as the panel sent them, checked. A new task counts from now; a kept task keeps when it was
    last done. Names are cut at 120 characters; intervals must be positive numbers or empty.
    trust_ids: the tasks were already checked for another printer of the same model; keep their ids, so the
    same task has the same id on every printer of that model (each printer keeps its own done time)."""
    now = time.time() if now is None else now
    before = {t.get("id"): t for t in old_tasks or []}
    out, used = [], set()
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        name = str(task.get("name") or "").strip()[:120]
        if not name:
            continue

        def interval(key, top):
            try:
                value = float(task.get(key))
            except (TypeError, ValueError):
                return None
            return value if 0 < value <= top else None
        old = before.get(task.get("id"))
        key = task.get("id") if old or (trust_ids and re.match(r"^t[0-9a-f]{1,8}$", str(task.get("id") or ""))) else None
        if not key or key in used:
            key = "t" + uuid.uuid4().hex[:8]
        used.add(key)
        off = bool(task.get("off"))
        # A new task, or one switched back on, counts from now: the time it was off is not held against it.
        fresh = not old or (old.get("off") and not off)
        out.append({"id": key, "name": name, "interval_h": interval("interval_h", 100000),
                    "interval_days": interval("interval_days", 3650),
                    "done_s": hours_s if fresh else old.get("done_s"), "done_at": now if fresh else old.get("done_at"),
                    "notified": None if fresh else old.get("notified"), "off": off})
    return out[:30]


MAINT_HISTORY_MAX = 300       # maintenance done, kept per printer
MAINT_OUTCOMES_MAX = 1000     # print endings (from Bed cleared), kept per printer
STOP_REASONS = ("failed", "operator", "other")


def maint_log_done(entry, task, now=None):
    """Remember that a task was done: when, and at how many print hours."""
    now = time.time() if now is None else now
    hours = maint_hours_s(entry)
    entry["history"] = (list(entry.get("history") or []) + [
        {"task_id": task.get("id"), "name": task.get("name", ""), "at": now, "hours_s": hours}])[-MAINT_HISTORY_MAX:]


def outcome_reason(result, reason):
    """Why a print ended, as kept: a printer error is the printer's failure; a finished print has no reason; a
    stop or cancel is what the user said at Bed cleared (failed, operator, other), else unknown (None)."""
    if result == "finished":
        return None
    if result == "error":
        return reason if reason in ("operator", "other") else "failed"
    return reason if reason in STOP_REASONS else None


def maint_log_outcome(entry, result, reason=None, filename="", now=None):
    """Remember how the print taken off the bed ended. result: finished, cancelled, stopped, error or ""."""
    now = time.time() if now is None else now
    result = result if result in ("finished", "cancelled", "stopped", "error") else ""
    entry["outcomes"] = (list(entry.get("outcomes") or []) + [
        {"at": now, "result": result, "reason": outcome_reason(result, reason),
         "file": os.path.basename(str(filename or ""))[:120]}])[-MAINT_OUTCOMES_MAX:]


def outcome_stats(entry, now=None, days=30):
    """Print endings of the last `days` days: finished, failed (counts against the printer), operator (the user's
    mistake), other, unknown (stopped with no answer, or how it ended was not seen), and the failure rate:
    failed out of finished + failed, None while nothing counts."""
    now = time.time() if now is None else now
    out = {"days": days, "finished": 0, "failed": 0, "operator": 0, "other": 0, "unknown": 0}
    for row in entry.get("outcomes") or []:
        if not isinstance(row, dict) or now - float(row.get("at") or 0) > days * 86400:
            continue
        if row.get("result") == "finished":
            out["finished"] += 1
        elif row.get("reason") in STOP_REASONS:
            out[row["reason"]] += 1
        else:
            out["unknown"] += 1
    counted = out["finished"] + out["failed"]
    out["rate"] = (out["failed"] / float(counted)) if counted else None
    return out


class MaintenanceLog:
    """Print hours and maintenance tasks per printer, in one file every OrcaSlicer window shares. Each change
    re-reads the file under a lock and writes it back, so two windows never undo each other's changes."""

    def __init__(self, path):
        self.path, self.problem = path, ""
        self._stamp, self._data = None, {}
        self._lock = threading.RLock()      # status workers and panel messages change it from different threads

    def _read(self):
        try:
            data = read_store(self.path)
        except StoreUnreadable as error:
            self.problem = str(error)
            return None
        self.problem = ""
        printers = (data or {}).get("printers")
        return {str(k): v for k, v in printers.items() if isinstance(v, dict)} if isinstance(printers, dict) else {}

    def all(self):
        with self._lock:
            return self._all()

    def _all(self):
        stamp = file_stamp(self.path)
        if stamp != self._stamp:
            data = self._read()
            if data is not None:
                self._stamp, self._data = stamp, data
        return self._data

    def get(self, printer_id):
        entry = self.all().get(printer_id)
        return json.loads(json.dumps(entry)) if entry else None

    def change(self, printer_id, edit):
        """edit(entry or None) returns the new entry (None removes it). Returns the entry written, or None
        when the file could not be read or locked (nothing is written over it)."""
        with self._lock:
            return self._change(printer_id, edit)

    def _change(self, printer_id, edit):
        lock = _FileLock(self.path + ".lock")
        if not lock.acquire(2):
            return None
        try:
            data = self._read()
            if data is None:
                return None
            entry = edit(json.loads(json.dumps(data.get(printer_id))) if data.get(printer_id) else None)
            if entry is None:
                data.pop(printer_id, None)
            else:
                data[printer_id] = entry
            replace_private(self.path, json.dumps({"version": 1, "printers": data}, indent=1))
            self._stamp, self._data = file_stamp(self.path), data
            return entry
        except OSError:
            return None
        finally:
            lock.release()


STORE_FILE = "farm_send_printers.json"


VERSION_FILE = "farm_send_version.json"


def version_key(text):
    """(0, 3, 13) from "0.3.13"; () when it is not a version, so "dev" never counts as newer."""
    parts = str(text or "").strip().split(".")
    return tuple(int(part) for part in parts) if parts and all(part.isdigit() for part in parts) else ()


def newest_installed(storage_dir):
    """The newest Farm Send version recorded in the shared storage folder, or "". Every window
    records its own version there when it starts, and install.sh records the one it installs."""
    try:
        with open(os.path.join(storage_dir, VERSION_FILE), "r", encoding="utf-8") as handle:
            value = json.load(handle).get("version")
    except (OSError, ValueError, AttributeError):
        return ""
    return str(value) if version_key(value) else ""


def older_windows_running(storage_dir, version, now=None, recent=180):
    """True when another open OrcaSlicer window noted a Farm Send older than `version` in the last `recent`
    seconds (each open panel writes windows/<id>.json about once a minute)."""
    folder = os.path.join(storage_dir, "windows")
    now = time.time() if now is None else now
    try:
        names = os.listdir(folder)
    except OSError:
        return False
    for name in names:
        try:
            with open(os.path.join(folder, name), "r", encoding="utf-8") as handle:
                mark = json.load(handle)
        except (OSError, ValueError):
            continue
        if (isinstance(mark, dict) and now - float(mark.get("seen") or 0) < recent
                and version_key(str(mark.get("version") or "")) < version_key(version)):
            return True
    return False


def record_version(storage_dir, version):
    """Note this version in the storage folder unless a newer one is already there."""
    if not version_key(version) or version_key(newest_installed(storage_dir)) >= version_key(version):
        return
    try:
        replace_private(os.path.join(storage_dir, VERSION_FILE), json.dumps({"version": version}))
    except OSError:
        pass


def data_dir_of(path):
    """OrcaSlicer's data folder, found from any path inside its orca_plugins folder.

    A plugin installed from a file lives in <data>/orca_plugins/<folder>/ with its storage in
    <data>/orca_plugins/plugin_data/<key>/. One installed from the Plugin Hub sits two levels
    deeper, under _subscribed/<user id>/. Walking up to "orca_plugins" works for both."""
    path = os.path.abspath(path or "")
    while True:
        parent = os.path.dirname(path)
        if os.path.basename(path) == "orca_plugins":
            return parent
        if not parent or parent == path:
            return ""
        path = parent


def saved_store_files(data_dir, plugin_file=""):
    """The printer file(s) belonging to THIS copy of the plugin.

    A copy installed from the Plugin Hub keeps its data in plugin_data/_subscribed/<user id>/<key>/
    and its code in _subscribed/<user id>/<key>/, so its own data folder is known exactly. A copy
    installed from a file uses plugin_data/<key>/. The two never read each other's printers:
    otherwise each would ask for network access to the other's addresses."""
    if not data_dir:
        return []
    base = os.path.join(data_dir, "orca_plugins", "plugin_data")
    parts = os.path.abspath(plugin_file or "").split(os.sep)
    if "_subscribed" in parts:
        at = parts.index("_subscribed")
        if len(parts) < at + 3:
            return []
        path = os.path.join(base, "_subscribed", parts[at + 1], parts[at + 2], STORE_FILE)
        return [path] if os.path.isfile(path) else []
    found = []
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return found
    for name in names:
        path = os.path.join(base, name, STORE_FILE)
        if name != "_subscribed" and os.path.isfile(path):
            found.append(path)
    return found


def preset_to_printer(preset, fallback_name=""):
    """A printer entry from one OrcaSlicer printer preset (its settings as a dict), or None when
    the preset has no printer address or is not a printer type this plugin drives."""
    address = host_of(_first(preset.get("print_host")))
    if not address:
        return None
    inherits = _first(preset.get("inherits")) or ""
    label = _first(preset.get("name")) or fallback_name
    model = _first(preset.get("printer_model")) or re.sub(r"\s*\(?\d+(\.\d+)?\s*(mm)?\s*nozzle\)?.*$", "", inherits).strip()
    lowered = (model + " " + inherits + " " + label).lower()
    host_type = (_first(preset.get("host_type")) or "").lower()
    if "centauri carbon 2" in lowered:
        kind = KIND_CC2
    elif "centauri carbon" in lowered:
        kind = KIND_CC1
    elif "snapmaker" in lowered or host_type in ("moonraker", "klipper"):
        kind = KIND_MOONRAKER
    else:
        return None
    key = _first(preset.get("printhost_apikey")) or ""
    return {"name": short_printer_name(label, inherits, model), "kind": kind, "address": address, "model": model,
            "access_code": key if kind == KIND_CC2 else "", "api_key": key if kind == KIND_MOONRAKER else "",
            "nozzle": first_number(preset.get("nozzle_diameter"))}


def presets_to_printers(preset_dir):
    """Printer entries from the printer preset files in one folder. Used only when OrcaSlicer's own
    preset list is not available; inside OrcaSlicer the live list is used instead, because a
    signed-in user has a second preset folder and only one of the two is in use."""
    found = []
    try:
        names = sorted(os.listdir(preset_dir))
    except OSError:
        return found
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(preset_dir, name), "r", encoding="utf-8") as handle:
                preset = json.load(handle)
        except (OSError, ValueError):
            continue
        printer = preset_to_printer(preset, name[:-5]) if isinstance(preset, dict) else None
        if printer:
            found.append(printer)
    return found


def short_printer_name(label, inherits, model):
    """'Snapmaker U1 (0.4 nozzle) - #1' -> 'U1 #1', 'Elegoo Centauri Carbon 2 0.4 nozzle - CC1' -> 'CC1'.

    A user preset is normally named '<system preset> - <suffix>'; the suffix is the part that tells
    two printers apart, and it is what gets cut off in a narrow panel if the full name is kept."""
    suffix = ""
    if inherits and label.startswith(inherits):
        suffix = label[len(inherits):].strip(" -_:")
    if not suffix:
        return label
    if re.match(r"^[#\d]", suffix) and model:
        return "%s %s" % (model.split()[-1], suffix)
    return suffix


def _first(value):
    if isinstance(value, list):
        return value[0] if value else ""
    return value


def can_start(status):
    return status.get("state") == "idle"
