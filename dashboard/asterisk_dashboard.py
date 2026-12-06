#!/usr/bin/env python3
"""
Asterisk PBX status dashboard
-----------------------------
Leest de status van Asterisk via de Asterisk Manager Interface (AMI) en toont
die live in de browser: toestellen (chan_sip en/of PJSIP), actieve gesprekken,
trunk-registraties en recente gebeurtenissen.

Alleen de Python 3.8+ standaardbibliotheek is nodig.

    python3 asterisk_dashboard.py -c dashboard.ini
"""
import argparse
import asyncio
import base64
import configparser
import glob
import hmac
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
from collections import deque
from datetime import datetime, timedelta

log = logging.getLogger("asterisk-dashboard")


# --------------------------------------------------------------------------- #
# AMI client
# --------------------------------------------------------------------------- #

class AMIError(Exception):
    pass


class AMIClient:
    """Minimale asynchrone AMI-client met ondersteuning voor lijst-acties."""

    def __init__(self, host, port, username, secret, on_event=None, on_close=None, timeout=10):
        self.host, self.port = host, port
        self.username, self.secret = username, secret
        self.on_event, self.on_close = on_event, on_close
        self.timeout = timeout
        self.reader = self.writer = None
        self.banner = ""
        self.connected = False
        self._pending = {}
        self._seq = 0
        self._task = None

    async def connect(self):
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self.timeout)
        line = await asyncio.wait_for(self.reader.readline(), self.timeout)
        self.banner = line.decode(errors="replace").strip()
        if not self.banner.startswith("Asterisk Call Manager"):
            raise AMIError(f"Onverwachte banner: {self.banner!r}")
        self.connected = True
        self._task = asyncio.create_task(self._read_loop())
        await self.action("Login", Username=self.username, Secret=self.secret,
                          Events="system,call")

    async def close(self):
        self.connected = False
        if self.writer:
            try:
                self.writer.close()
            except Exception:
                pass
        if self._task:
            self._task.cancel()

    async def action(self, name, **fields):
        """Voert een actie uit; geeft (response, [events]) terug."""
        if not self.connected:
            raise AMIError("Niet verbonden")
        self._seq += 1
        aid = f"dash-{self._seq}"
        fut = asyncio.get_running_loop().create_future()
        self._pending[aid] = {"fut": fut, "resp": None, "events": []}
        lines = [f"Action: {name}", f"ActionID: {aid}"]
        lines += [f"{k}: {v}" for k, v in fields.items()]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        try:
            await self.writer.drain()
            return await asyncio.wait_for(fut, self.timeout)
        except asyncio.TimeoutError:
            raise AMIError(f"Time-out op actie {name}")
        finally:
            self._pending.pop(aid, None)

    async def _read_loop(self):
        try:
            msg = {}
            while True:
                raw = await self.reader.readline()
                if not raw:
                    raise ConnectionError("verbinding door Asterisk gesloten")
                line = raw.decode(errors="replace").rstrip("\r\n")
                if line == "":
                    if msg:
                        self._dispatch(msg)
                        msg = {}
                    continue
                key, sep, val = line.partition(":")
                if not sep:
                    continue
                key, val = key.strip(), val.strip()
                msg[key] = (msg[key] + "\n" + val) if key in msg else val
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("AMI leesfout: %s", e)
        finally:
            self.connected = False
            for p in list(self._pending.values()):
                if not p["fut"].done():
                    p["fut"].set_exception(AMIError("Verbinding verbroken"))
            if self.on_close:
                self.on_close()

    def _dispatch(self, msg):
        aid = msg.get("ActionID")
        p = self._pending.get(aid) if aid else None
        if p is not None:
            fut = p["fut"]
            if fut.done():
                return
            if "Response" in msg:
                if msg["Response"].lower() == "error":
                    fut.set_exception(AMIError(msg.get("Message", "Onbekende fout")))
                elif (msg.get("EventList", "").lower() == "start"
                      or "follow" in msg.get("Message", "").lower()):
                    p["resp"] = msg
                else:
                    fut.set_result((msg, []))
            elif "Event" in msg:
                if (msg.get("EventList", "").lower() == "complete"
                        or msg["Event"].endswith("Complete")):
                    fut.set_result((p["resp"] or {}, p["events"]))
                else:
                    p["events"].append(msg)
            return
        if "Event" in msg and self.on_event:
            try:
                self.on_event(msg)
            except Exception:
                log.exception("Fout bij verwerken event")


# --------------------------------------------------------------------------- #
# Dashboard-logica
# --------------------------------------------------------------------------- #

CHAN_RE = re.compile(r"^(?P<tech>[A-Za-z0-9_]+)/(?P<res>.+?)(?:-[0-9a-fA-F]{8}(?:;\d)?)?$")
IVR_APPS = {"Background", "Playback", "WaitExten", "Read", "BackGround"}
BAD_IPS = {"", "-none-", "(null)", "(Unspecified)"}


def parse_duration(v):
    if not v:
        return 0
    if v.isdigit():
        return int(v)
    try:
        h, m, s = (int(x) for x in v.split(":"))
        return h * 3600 + m * 60 + s
    except ValueError:
        return 0


def to_epoch(d, t):
    try:
        return datetime.strptime(f"{d} {t}", "%Y-%m-%d %H:%M:%S").timestamp()
    except (ValueError, TypeError):
        return None


# --------------------------------------------------------------------------- #
# Toestelherkenning op basis van de User-Agent
# --------------------------------------------------------------------------- #

SOFTPHONES = ("zoiper", "linphone", "groundwire", "acrobits", "microsip", "bria", "x-lite",
              "sipnetic", "csipsimple", "3cx", "telephone", "blink", "jitsi", "baresip", "sipdroid")


def classify_device(ua):
    """Geeft (leesbare modelnaam, icoontype) voor een User-Agent of modelnaam.
    Icoontypes: video, desk, dect, handset, soft, ata."""
    raw = (ua or "").strip()
    if not raw:
        return "", "desk"
    low = raw.lower()

    def first(rx):
        m = re.search(rx, raw, re.I)
        return m.group(1) if m else ""

    # Cisco: "Cisco-CP8865/14.2.1", "Cisco-CP-7841-3PCC/11.3", "Cisco/SPA504G-7.6.2"
    if low.startswith("cisco") or "cisco" in low:
        mdl = (first(r"CP-?(\d{4}[A-Z]*)") or first(r"Cisco[ -]?(\d{4}[A-Z]*)")
               or first(r"(SPA\d+[A-Z]*)") or first(r"(ATA\d+)"))
        if mdl.upper().startswith("ATA") or re.match(r"SPA(1|2)\d\d", mdl, re.I):
            return f"Cisco {mdl.upper()}", "ata"
        if mdl.startswith(("8845", "8865", "8875", "9861", "9871")):
            return f"Cisco {mdl}", "video"
        if mdl.startswith(("6825", "6823")):
            return f"Cisco {mdl}", "dect"
        return (f"Cisco {mdl}" if mdl else "Cisco"), "desk"
    # Yealink: "Yealink SIP-T48S 66.86.0.15", "Yealink SIP-W60B 77.85.0.20", "Yealink VP59 91.x"
    if "yealink" in low:
        mdl = first(r"(?:SIP-)?((?:T|W|VP|CP|MP|W)\d+[A-Z]*)")
        if re.match(r"W\d", mdl, re.I):
            kind = "dect"
        elif re.match(r"VP|T58|MP58", mdl, re.I):
            kind = "video"
        else:
            kind = "desk"
        return (f"Yealink {mdl.upper()}" if mdl else "Yealink"), kind
    # Gigaset: "Gigaset N510 IP PRO/42.250", "N510 IP PRO/42.250" (zonder merknaam),
    # "Gigaset N870 IP PRO/...", "C530 IP/...". Allemaal DECT; alleen Maxwell is een bureautoestel.
    gig = re.match(r"^(?:gigaset[\s-]*)?((?:N|C|A|S|E|SL|CL|R)\d{3}[A-Z]*(?:\s+IP)?(?:\s+PRO)?)\b", raw, re.I)
    if "gigaset" in low or (gig and re.search(r"\bIP\b", raw, re.I)):
        if "maxwell" in low:
            return "Gigaset Maxwell", "desk"
        mdl = gig.group(1).upper() if gig else ""
        if re.match(r"(?:S|SL|R|C|CL|E|A)\d{3}H\b", mdl):   # S650H PRO, R700H PRO, SL800H PRO …
            return f"Gigaset {mdl}", "handset"
        return (f"Gigaset {mdl}" if mdl else "Gigaset"), "dect"
    # Snom: "snom D785/10.1.x", "snom M300/..."
    if low.startswith("snom"):
        mdl = first(r"snom\s*([A-Z]?\d+[A-Z]*)")
        return (f"Snom {mdl}" if mdl else "Snom"), ("dect" if mdl.upper().startswith("M") else "desk")
    # Grandstream: "Grandstream GXP2170 1.0.x", "Grandstream DP750", "Grandstream HT802"
    if "grandstream" in low:
        mdl = first(r"Grandstream\s+([A-Z]+\d+[A-Z]*)")
        kind = "dect" if mdl.upper().startswith(("DP", "WP")) else "ata" if mdl.upper().startswith(("HT", "GXW")) \
            else "video" if mdl.upper().startswith(("GXV", "GVC")) else "desk"
        return (f"Grandstream {mdl.upper()}" if mdl else "Grandstream"), kind
    # Polycom: "PolycomVVX-VVX_450-UA/6.x"
    if "polycom" in low or "poly/" in low:
        mdl = first(r"VVX_(\d+)") or first(r"(CCX\s?\d+)")
        return (f"Polycom VVX {mdl}" if mdl.isdigit() else f"Polycom {mdl}" if mdl else "Polycom"), "desk"
    # Fanvil: "Fanvil X6U 2.x"
    if "fanvil" in low:
        mdl = first(r"Fanvil\s+([A-Z]+\d+[A-Z]*)")
        return (f"Fanvil {mdl}" if mdl else "Fanvil"), ("video" if mdl.upper().startswith("I") else "desk")
    # AVM Fritz!Box (als SIP-client/ATA)
    if "fritz" in low or low.startswith("avm"):
        return "FRITZ!Box", "ata"
    # Softphones ("Z 5.6.1 v2.10..." is Zoiper 5)
    if re.match(r"Z \d", raw):
        return "Zoiper", "soft"
    for sp in SOFTPHONES:
        if sp in low:
            name = re.split(r"[/ ]", raw)[0]
            return name, "soft"
    # Onbekend: neem het deel vóór het versienummer
    name = re.split(r"/|\s+v?\d", raw)[0].strip() or raw
    return name[:40], "desk"


# --------------------------------------------------------------------------- #
# GotoIfTime-tijdspecificaties (tijd,weekdagen,dagen,maanden) evalueren
# --------------------------------------------------------------------------- #

_DOW = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_MON = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_DAG_NL = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]


FW_RE = re.compile(r"(?:^|[/\s(_])v?(\d+(?:\.\d+){1,5}(?:[-_]?(?:rc|beta|b|p)\d+)?)\b", re.I)
MAC_RE = re.compile(r"\b([0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}|[0-9a-f]{12})\b", re.I)


def ua_details(ua):
    """Haalt firmwareversie en MAC-adres uit een User-Agent.

    'Yealink SIP-T48S 66.86.0.15 00:15:65:aa:bb:cc' -> ('66.86.0.15', '00:15:65:AA:BB:CC')
    'N510 IP PRO/42.250.00.000.000'                -> ('42.250.00.000.000', '')
    'Cisco-CP8865/14.2.1'                          -> ('14.2.1', '')
    """
    if not ua:
        return "", ""
    mac = ""
    m = MAC_RE.search(ua)
    if m and not re.fullmatch(r"\d{12}", m.group(1)):   # geen telefoonnummer
        h = re.sub(r"[^0-9a-f]", "", m.group(1).lower())
        mac = ":".join(h[i:i + 2] for i in range(0, 12, 2)).upper()
        ua = ua.replace(m.group(1), " ")
    f = FW_RE.search(ua)
    return (f.group(1) if f else ""), mac


def _contact_endpoint(c):
    """Endpointnaam van een PJSIP-contact ('Endpoint', anders het AOR-deel van ObjectName)."""
    return c.get("Endpoint") or c.get("EndpointName") or _contact_aor(c)


def _contact_aor(c):
    """AOR van een contact. ObjectName is 'aor;@hash' (aangemeld) of 'aor@@hash' (vast contact)."""
    return c.get("Aor") or re.split(r";@|@@", c.get("ObjectName") or "", maxsplit=1)[0]


def _rtt_ms(c):
    v = c.get("RoundtripUsec", "")
    return max(1, round(int(v) / 1000)) if v.isdigit() and int(v) > 0 else None


def _contact_info(uri):
    """'sip:101@192.168.1.21:5060;transport=TCP;ob' -> ('192.168.1.21:5060', 'TCP')"""
    if not uri:
        return "", ""
    uri = uri.strip("<>")
    t = re.search(r";transport=([a-z]+)", uri, re.I)
    transport = t.group(1).upper() if t else ("TLS" if uri.lower().startswith("sips:") else "UDP")
    h = re.match(r"sips?:(?:[^@;]*@)?([^;>?]+)", uri, re.I)
    return (h.group(1) if h else ""), transport


def _in_range(val, spec, names=None, lo=None, hi=None):
    spec = (spec or "*").strip().lower()
    if spec == "*":
        return True

    def conv(x):
        x = x.strip()
        if names:
            return names.index(x[:3])
        return int(x)

    for part in spec.split("&"):
        if "-" in part:
            a, b = (conv(x) for x in part.split("-", 1))
            if (a <= b and a <= val <= b) or (a > b and (val >= a or val <= b)):
                return True
        elif conv(part) == val:
            return True
    return False


def _in_timerange(minute, spec):
    spec = (spec or "*").strip()
    if spec == "*":
        return True
    a, _, b = spec.partition("-")
    def mins(x):
        h, _, m = x.strip().partition(":")
        return int(h) * 60 + int(m or 0)
    s, e = mins(a), mins(b or a)
    return s <= minute <= e if s <= e else (minute >= s or minute <= e)


def timespec_match(spec, dt):
    """True als datetime dt valt binnen een Asterisk-tijdspecificatie."""
    f = [x.strip() for x in (spec or "").split(",")] + ["*"] * 4
    try:
        return (_in_timerange(dt.hour * 60 + dt.minute, f[0])
                and _in_range(dt.weekday(), f[1], _DOW)
                and _in_range(dt.day, f[2])
                and _in_range(dt.month - 1, f[3], _MON))
    except (ValueError, IndexError):
        return False


def any_match(specs, dt):
    return any(timespec_match(s, dt) for s in specs if s)


def next_change(specs, now, limit_days=8):
    """Eerstvolgende minuut waarop any_match(specs) omslaat, of None."""
    from datetime import timedelta
    cur = any_match(specs, now)
    t = now.replace(second=0, microsecond=0)
    for _ in range(limit_days * 24 * 60):
        t += timedelta(minutes=1)
        if any_match(specs, t) != cur:
            return t
    return None


def fmt_moment(t, now):
    if t is None:
        return ""
    d = (t.date() - now.date()).days
    hm = t.strftime("%H:%M")
    if d == 0:
        return hm
    if d == 1:
        return f"morgen {hm}"
    return f"{_DAG_NL[t.weekday()]} {hm}"


# --------------------------------------------------------------------------- #
# Voicemail afspelen
# --------------------------------------------------------------------------- #

VM_FOLDERS = ("INBOX", "Urgent", "Old")
VM_FOLDER_NL = {"INBOX": "nieuw", "Urgent": "urgent", "Old": "beluisterd"}
VM_AUDIO_EXTS = ("wav", "wav16", "WAV", "gsm", "ulaw", "alaw", "g722")
MSG_RE = re.compile(r"^msg\d{4}$")
MBX_RE = re.compile(r"^[a-z0-9_.+-]+@[a-z0-9_.-]+$")
CID_RE = re.compile(r'^\s*"?([^"<]*?)"?\s*<([^>]*)>\s*$')


# --------------------------------------------------------------------------- #
# Belgeschiedenis uit CDR (MariaDB/MySQL via cdr_odbc / cdr_adaptive_odbc)
# --------------------------------------------------------------------------- #

CDR_FIELDS = ("accountcode", "src", "dst", "dcontext", "clid", "channel", "dstchannel", "lastapp",
              "lastdata", "start", "answer", "end", "duration", "billsec", "disposition", "amaflags")
CDR_DISPOSITIONS = {"0": "NO ANSWER", "1": "NO ANSWER", "2": "FAILED", "4": "BUSY", "8": "ANSWERED",
                    "16": "CONGESTION"}   # cdr_odbc zonder dispositionstring=yes schrijft getallen
IDENT_RE = re.compile(r"^[A-Za-z0-9_]+$")
RAPPORT_RE = re.compile(r"^telefoonoverzicht-(\d{4})-(\d{2})\.pdf$")


def cdr_db_row(d):
    """Normaliseer een rij uit de CDR-tabel."""
    r = {k: ("" if d.get(k) is None else str(d.get(k))) for k in CDR_FIELDS}
    start = d.get("start") or d.get("calldate")
    if isinstance(start, datetime):
        t = start.timestamp()
    else:
        try:
            t = datetime.strptime(str(start)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except (TypeError, ValueError):
            return None
    r["start"], r["t"] = str(start)[:19], t
    r["disposition"] = CDR_DISPOSITIONS.get(r["disposition"], r["disposition"].upper())
    try:
        r["billsec"] = int(float(d.get("billsec") or 0))
    except (TypeError, ValueError):
        r["billsec"] = 0
    r["uniqueid"] = str(d.get("uniqueid") or "")
    r["linkedid"] = str(d.get("linkedid") or "")
    return r


def parse_mysql_batch(text):
    """Parse uitvoer van `mariadb --batch` (tab-gescheiden, eerste regel kolomnamen)."""
    def unesc(v):
        if v == "NULL":
            return None
        return re.sub(r"\\(.)", lambda m: {"t": "\t", "n": "\n", "0": "\0", "\\": "\\"}.get(m.group(1), m.group(1)), v)
    lines = text.split("\n")
    if not lines or not lines[0]:
        return []
    cols = lines[0].split("\t")
    return [dict(zip(cols, (unesc(v) for v in ln.split("\t")))) for ln in lines[1:] if ln]


class CDRError(Exception):
    pass


class AudioError(Exception):
    pass


def fix_wav_sizes(b):
    """ffmpeg schrijft via een pipe onbekende lengtes in de WAV-header; corrigeer die (voor Safari)."""
    if len(b) < 44 or b[:4] != b"RIFF":
        return b
    b = bytearray(b)
    b[4:8] = (len(b) - 8).to_bytes(4, "little")
    i = b.find(b"data", 12)
    if i > 0:
        b[i + 4:i + 8] = (len(b) - i - 8).to_bytes(4, "little")
    return bytes(b)


# --------------------------------------------------------------------------- #
# Home Assistant via MQTT (met automatische ontdekking)
# --------------------------------------------------------------------------- #

def _mqtt_str(t):
    b = t.encode("utf-8") if isinstance(t, str) else t
    return len(b).to_bytes(2, "big") + b


def _mqtt_len(n):
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _slug(t):
    return re.sub(r"[^a-z0-9_]+", "_", (t or "").lower()).strip("_") or "x"


class MQTTClient:
    """Minimale MQTT 3.1.1-client (alleen publiceren, QoS 0) met last will. Geen extra pakketten nodig."""

    def __init__(self, host, port, username, password, client_id, will_topic, will_payload):
        self.host, self.port = host, port
        self.username, self.password = username, password
        self.client_id, self.will_topic, self.will_payload = client_id, will_topic, will_payload
        self.reader = self.writer = None
        self.connected = False

    async def connect(self):
        self.reader, self.writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 10)
        flags = 0x02 | 0x04 | 0x20          # clean session, will, will retain
        payload = _mqtt_str(self.client_id) + _mqtt_str(self.will_topic) + _mqtt_str(self.will_payload)
        if self.username:
            flags |= 0x80
            payload += _mqtt_str(self.username)
            if self.password:
                flags |= 0x40
                payload += _mqtt_str(self.password)
        var = _mqtt_str("MQTT") + bytes([4, flags]) + (60).to_bytes(2, "big")
        body = var + payload
        self.writer.write(bytes([0x10]) + _mqtt_len(len(body)) + body)
        await self.writer.drain()
        ack = await asyncio.wait_for(self.reader.readexactly(4), 10)
        if ack[0] != 0x20:
            raise ConnectionError("Onverwacht antwoord van de MQTT-broker")
        rc = ack[3]
        if rc:
            raise ConnectionError({1: "protocolversie geweigerd", 2: "client-id geweigerd",
                                   3: "broker niet beschikbaar", 4: "gebruikersnaam of wachtwoord onjuist",
                                   5: "geen toegang"}.get(rc, f"geweigerd (code {rc})"))
        self.connected = True

    async def publish(self, topic, payload, retain=False):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False)
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        body = _mqtt_str(topic) + data
        self.writer.write(bytes([0x30 | (0x01 if retain else 0)]) + _mqtt_len(len(body)) + body)
        await self.writer.drain()

    async def ping(self):
        self.writer.write(b"\xc0\x00")
        await self.writer.drain()

    async def drain_incoming(self):
        """Leest antwoorden (PINGRESP) weg; eindigt als de verbinding wegvalt."""
        while True:
            hdr = await self.reader.read(1)
            if not hdr:
                raise ConnectionError("verbinding door de MQTT-broker gesloten")
            n, mult = 0, 1
            while True:
                b = (await self.reader.readexactly(1))[0]
                n += (b & 0x7F) * mult
                mult *= 128
                if not b & 0x80:
                    break
            if n:
                await self.reader.readexactly(n)

    def close(self):
        self.connected = False
        if self.writer:
            try:
                self.writer.close()
            except Exception:
                pass


class HomeAssistantMQTT:
    """Publiceert de status van de centrale naar Home Assistant (MQTT discovery)."""

    def __init__(self, dash, cfg):
        g = lambda k, d="": cfg.get("mqtt", k, fallback=d).strip()  # noqa: E731
        self.dash = dash
        self.host, self.port = g("host"), int(g("port", "1883"))
        self.username = g("username")
        self.password = os.environ.get("MQTT_PASSWORD") or g("password")
        self.prefix = g("discovery_prefix", "homeassistant")
        self.node = _slug(g("node_id", "telefooncentrale"))
        self.base = g("base_topic", "telefooncentrale").rstrip("/")
        self.name = g("name", "Telefooncentrale")
        self.url = g("dashboard_url")
        self.avail = f"{self.base}/beschikbaar"
        self.client = None
        self.announced = set()      # wat al via discovery is aangemeld
        self.last = {}               # topic -> laatst verstuurde payload
        self.last_full = 0
        self.wake = asyncio.Event()
        self.error = None

    # ---------- discovery ----------
    def _device(self):
        v = (self.dash.snapshot or {}).get("system", {}).get("version", "")
        d = {"identifiers": [self.node], "name": self.name, "manufacturer": "Asterisk",
             "model": "Telefooncentrale", "sw_version": v or None}
        if self.url:
            d["configuration_url"] = self.url
        return {k: v for k, v in d.items() if v}

    def _phone_device(self, p):
        d = {"identifiers": [f"{self.node}_toestel_{_slug(p['name'])}"], "name": p["label"],
             "manufacturer": (p.get("model") or "").split(" ")[0] or None, "model": p.get("model") or None,
             "sw_version": p.get("firmware") or None, "via_device": self.node}
        if self.url:
            d["configuration_url"] = self.url
        return {k: v for k, v in d.items() if v}

    def _cfg(self, comp, oid, name, state_topic, key, device, **extra):
        # default_entity_id (sinds HA 2025.10) vervangt het verouderde object_id
        c = {"name": name, "unique_id": f"{self.node}_{oid}", "default_entity_id": f"{comp}.{self.node}_{oid}",
             "state_topic": state_topic, "value_template": "{{ value_json." + key + " }}",
             "availability_topic": self.avail, "device": device}
        c.update(extra)
        return f"{self.prefix}/{comp}/{self.node}/{oid}/config", c

    def _discovery(self, snap):
        st = f"{self.base}/status"
        dev = self._device()
        out = [
            self._cfg("binary_sensor", "verbonden", "Asterisk verbonden", st, "verbonden", dev,
                      device_class="connectivity", payload_on="ON", payload_off="OFF", entity_category="diagnostic"),
            self._cfg("binary_sensor", "gaat_over", "Vaste lijn gaat over", st, "gaat_over", dev,
                      payload_on="ON", payload_off="OFF", icon="mdi:phone-ring",
                      json_attributes_topic=f"{self.base}/beller"),
            self._cfg("sensor", "actieve_gesprekken", "Actieve gesprekken", st, "actief", dev,
                      icon="mdi:phone-in-talk", state_class="measurement"),
            self._cfg("sensor", "gesprekken_vandaag", "Gesprekken vandaag", st, "gesprekken_vandaag", dev,
                      icon="mdi:phone-log", state_class="total"),
            self._cfg("sensor", "belminuten_vandaag", "Belminuten vandaag", st, "belminuten_vandaag", dev,
                      icon="mdi:timer-outline", unit_of_measurement="min", state_class="total"),
            self._cfg("sensor", "gemist_vandaag", "Gemist vandaag", st, "gemist_vandaag", dev,
                      icon="mdi:phone-missed", state_class="total"),
            # Tijdstip als waarde (verandert ook als dezelfde beller nog eens mist); beller als attribuut
            self._cfg("sensor", "laatste_gemiste_oproep", "Laatste gemiste oproep", st, "laatste_gemist", dev,
                      device_class="timestamp", icon="mdi:phone-missed-outline",
                      json_attributes_topic=f"{self.base}/laatste_gemist"),
            self._cfg("sensor", "uptime", "Asterisk actief sinds", st, "gestart", dev,
                      device_class="timestamp", entity_category="diagnostic"),
        ]
        for t in self.dash.trunk_state.values():
            k = _slug(t["name"])
            out.append(self._cfg("binary_sensor", f"trunk_{k}", f"Trunk {t['label']}", st, f"trunk_{k}", dev,
                                 device_class="connectivity", payload_on="ON", payload_off="OFF"))
            out.append(self._cfg("sensor", f"trunk_{k}_latency", f"Trunk {t['label']} latency", st,
                                 f"trunk_{k}_ms", dev, unit_of_measurement="ms", state_class="measurement",
                                 icon="mdi:timer-sand", suggested_display_precision=0))
        for p in snap.get("peers", []):
            k = _slug(p["name"])
            pdev = self._phone_device(p)
            pst = f"{self.base}/toestel/{k}"
            out += [
                self._cfg("binary_sensor", f"toestel_{k}_online", "Online", pst, "online", pdev,
                          device_class="connectivity", payload_on="ON", payload_off="OFF"),
                self._cfg("binary_sensor", f"toestel_{k}_in_gesprek", "In gesprek", pst, "in_gesprek", pdev,
                          payload_on="ON", payload_off="OFF", icon="mdi:phone-in-talk"),
                self._cfg("sensor", f"toestel_{k}_gesprekken_vandaag", "Gesprekken vandaag", pst,
                          "gesprekken_vandaag", pdev, icon="mdi:phone-log", state_class="total"),
                self._cfg("sensor", f"toestel_{k}_belminuten_vandaag", "Belminuten vandaag", pst,
                          "belminuten_vandaag", pdev, unit_of_measurement="min", icon="mdi:timer-outline",
                          state_class="total"),
                self._cfg("sensor", f"toestel_{k}_gemist_vandaag", "Gemist vandaag", pst, "gemist_vandaag",
                          pdev, icon="mdi:phone-missed", state_class="total"),
                self._cfg("sensor", f"toestel_{k}_latency", "Latency", pst, "latency", pdev,
                          unit_of_measurement="ms", state_class="measurement", entity_category="diagnostic",
                          icon="mdi:timer-sand"),
            ]
            if p.get("vm") is not None:
                out.append(self._cfg("sensor", f"toestel_{k}_voicemail", "Nieuwe voicemail", pst, "voicemail",
                                     pdev, icon="mdi:voicemail", state_class="measurement"))
        return out

    # ---------- status ----------
    def _states(self, snap):
        onoff = lambda b: "ON" if b else "OFF"  # noqa: E731
        h = snap.get("history") or {}
        daily = (h.get("daily") or [{}])[-1] if h.get("daily") else {}
        calls_today = sum(daily.get(k, 0) for k in ("answered", "missed", "out")) if daily else None
        talk_today = None
        if h.get("calls") is not None:
            day0 = datetime.combine(datetime.now().date(), datetime.min.time()).timestamp()
            talk_today = round(sum(c.get("talk", 0) for c in h["calls"] if c["t"] >= day0) / 60)
        missed = next((c for c in h.get("calls", []) if c.get("kind") in ("bad", "vm") and c.get("dir") != "out"),
                      None)
        # Gaat de vaste lijn over: een gesprek dat overgaat met een trunk erin
        ringing = beller = None
        for c in snap.get("calls", []):
            if c.get("kind") == "warn":
                for party in c.get("parties", []):
                    m = CHAN_RE.match(party.get("channel", ""))
                    if m and m.group("res") in self.dash.trunks:
                        ringing, beller = c, party.get("label")
                        break
            if ringing:
                break
        started = (snap.get("system") or {}).get("startup")
        main = {
            "verbonden": onoff(snap.get("connected")),
            "actief": len(snap.get("calls", [])),
            "gesprekken_vandaag": calls_today,
            "belminuten_vandaag": talk_today,
            "gemist_vandaag": h.get("missed_today"),
            "laatste_gemist": datetime.fromtimestamp(missed["t"]).astimezone().isoformat() if missed else None,
            "gaat_over": onoff(ringing),
            "gestart": datetime.fromtimestamp(started).astimezone().isoformat() if started else None,
        }
        for t in self.dash.trunk_state.values():
            k = _slug(t["name"])
            main[f"trunk_{k}"] = onoff(t["state"] in ("ok", "warn"))
            main[f"trunk_{k}_ms"] = t["latency"]
        out = {f"{self.base}/status": main}
        out[f"{self.base}/beller"] = {"beller": beller}
        out[f"{self.base}/laatste_gemist"] = (
            {"beller": missed.get("from"), "nummer": missed.get("number") or None, "status": missed.get("status"),
             "voor": missed.get("to")} if missed else {})
        cdr_aan = bool(h) and not h.get("error")
        for p in snap.get("peers", []):
            cd = (p.get("cdr") or {}).get("today") or {}
            nul = 0 if cdr_aan else None   # zonder gesprekken vandaag: 0, zonder CDR: onbekend
            out[f"{self.base}/toestel/{_slug(p['name'])}"] = {
                "online": onoff(p["state"] in ("ok", "warn")),
                "in_gesprek": onoff(p.get("in_call")),
                "gesprekken_vandaag": cd.get("calls", nul),
                "belminuten_vandaag": round(cd["talk"] / 60) if "talk" in cd else nul,
                "gemist_vandaag": cd.get("missed", nul),
                "latency": p.get("latency"),
                "voicemail": (p.get("vm") or {}).get("new") if p.get("vm") is not None else None,
            }
        return out

    def update(self):
        self.wake.set()

    async def _send_all(self, force=False):
        snap = self.dash.snapshot
        if not snap or not self.client or not self.client.connected:
            return
        for topic, cfg in self._discovery(snap):
            payload = json.dumps(cfg, ensure_ascii=False)
            if force or self.last.get(topic) != payload:
                await self.client.publish(topic, payload, retain=True)
                self.last[topic] = payload
        for topic, state in self._states(snap).items():
            payload = json.dumps(state, ensure_ascii=False)
            if force or self.last.get(topic) != payload:
                await self.client.publish(topic, payload, retain=True)
                self.last[topic] = payload

    async def run(self):
        backoff = 2
        while True:
            self.client = MQTTClient(self.host, self.port, self.username, self.password,
                                     f"{self.node}-{os.getpid()}", self.avail, "offline")
            reader = None
            try:
                await self.client.connect()
                log.info("MQTT: verbonden met %s:%s", self.host, self.port)
                self.error, backoff = None, 2
                self.last.clear()
                await self.client.publish(self.avail, "online", retain=True)
                await self._send_all(force=True)
                reader = asyncio.create_task(self.client.drain_incoming())
                last_ping = time.time()
                while not reader.done():
                    self.wake.clear()
                    try:
                        await asyncio.wait_for(self.wake.wait(), 20)
                    except asyncio.TimeoutError:
                        pass
                    if reader.done():
                        break
                    full = time.time() - self.last_full > 300
                    await self._send_all(force=full)
                    if full:
                        self.last_full = time.time()
                    if time.time() - last_ping > 30:
                        await self.client.ping()
                        last_ping = time.time()
                if reader.exception():
                    raise reader.exception()
            except Exception as e:
                self.error = str(e) or e.__class__.__name__
                log.warning("MQTT (%s:%s): %s", self.host, self.port, self.error)
            finally:
                if reader and not reader.done():
                    reader.cancel()
                self.client.close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


class Dashboard:
    def __init__(self, cfg):
        self.cfg = cfg
        self.names = dict(cfg["names"]) if cfg.has_section("names") else {}
        self.order = {k: i for i, k in enumerate(self.names)}
        self.trunks = {x.strip() for x in cfg.get("web", "trunks", fallback="").split(",") if x.strip()}
        self.hidden = {x.strip() for x in cfg.get("web", "hide", fallback="").split(",") if x.strip()}
        self.title = cfg.get("web", "title", fallback="Telefooncentrale")
        self.poll = cfg.getfloat("web", "poll_interval", fallback=5)
        user = cfg.get("web", "username", fallback="")
        pw = os.environ.get("DASHBOARD_PASSWORD") or cfg.get("web", "password", fallback="")
        self.auth = ("Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()) if pw else None
        # Voicemail: mailbox per toestel = <peer>@<context>, tenzij anders in [mailboxes]
        self.vm_enabled = cfg.getboolean("voicemail", "enabled", fallback=True)
        self.vm_context = cfg.get("voicemail", "context", fallback="default")
        self.cdr_enabled = cfg.getboolean("cdr", "enabled", fallback=True)
        self.cdr_db = {k: cfg.get("cdr", k, fallback=d) for k, d in (
            ("host", "localhost"), ("port", "3306"), ("socket", ""), ("database", "asteriskcdrdb"),
            ("table", "cdr"), ("username", ""), ("password", ""))}
        self.cdr_db["password"] = os.environ.get("CDR_DB_PASSWORD") or self.cdr_db["password"]
        self.cdr_days = cfg.getint("cdr", "days", fallback=31)
        self._cdr_cols = None
        self._cdr_at = 0
        self.cdr_limit = cfg.getint("cdr", "limit", fallback=30)
        self._cdr_key, self._cdr = None, None
        # Latency-geschiedenis van trunks: per minuut [tijd, gemiddeld, max, onbereikbaar]
        self.state_dir = cfg.get("web", "state_dir", fallback="/var/lib/asterisk-dashboard")
        self.rapport_dir = cfg.get("rapport", "map", fallback=os.path.join(self.state_dir, "rapporten"))
        self.config_path = getattr(cfg, "path", None)
        self._rapport_bezig = False
        self.lat = {}            # trunk -> deque van minuutpunten (24 uur)
        self._lat_cur = {}       # trunk -> [minuut, som, n, max, down, samples]
        self._lat_saved = 0
        self._lat_save_warned = False
        self._load_latency()
        self.vm_playback = cfg.getboolean("voicemail", "playback", fallback=True)
        self.vm_spool = cfg.get("voicemail", "spool", fallback="/var/spool/asterisk/voicemail")
        self._audio_cache = {}   # (pad, mtime) -> wav-bytes
        self.mailboxes = {k: v.strip() for k, v in cfg["mailboxes"].items()} if cfg.has_section("mailboxes") else {}
        self.vm_new = {}
        # Toestelmodel: handmatig via [models], anders automatisch uit de User-Agent
        self.models = {k: v.strip() for k, v in cfg["models"].items()} if cfg.has_section("models") else {}
        self.ua_cache = {}   # peer -> (useragent, tijdstip)
        # DECT: handsets melden zich aan met de User-Agent van het basisstation (bijv. N510 IP PRO)
        self.dect_handset = cfg.get("dect", "handset", fallback="DECT-handset").strip()
        # IVR-status: tijden komen uit de [globals] van de dialplan
        self.ivr_enabled = cfg.getboolean("ivr", "enabled", fallback=True)
        self.ivr_vars = {
            "avond": [x.strip() for x in cfg.get("ivr", "avond", fallback="AVOND_1, AVOND_2").split(",") if x.strip()],
            "kantoor": [x.strip() for x in cfg.get("ivr", "kantoor_open", fallback="KANTOOR_OPEN_1, KANTOOR_OPEN_2").split(",") if x.strip()],
        }
        self.ivr_globals = {}
        # Wekoproepen (*77): call files van wakeup.py in de outgoing-spool
        self.wakeup_enabled = cfg.getboolean("wakeup", "enabled", fallback=True)
        self.wakeup_spool = cfg.get("wakeup", "spool", fallback="/var/spool/asterisk/outgoing")
        self.ivr_globals_at = 0
        self.ua_ttl = 900
        self.peer_info = {}    # peer -> details uit SIPshowpeer / PJSIPShowContacts
        self.trunk_state = {}  # trunk -> status/latency (voor MQTT)
        self.mqtt = HomeAssistantMQTT(self, cfg) if cfg.get("mqtt", "host", fallback="").strip() else None
        self._pj_contacts = None
        self.descriptions = {}
        self.events = deque(maxlen=60)
        self.snapshot = None
        self.clients = set()
        self.kick = asyncio.Event()
        self.was_connected = False

    # ---------- labels ----------
    def label(self, peer):
        return self.names.get(peer) or self.descriptions.get(peer) or peer

    def mailbox_for(self, peer):
        mb = self.mailboxes.get(peer) or f"{peer}@{self.vm_context}"
        return (mb if "@" in mb else f"{mb}@default").lower()

    def peer_for_mailbox(self, mailbox):
        mb = mailbox.lower() if "@" in mailbox else f"{mailbox}@default".lower()
        for peer in list(self.names) + list(self.mailboxes):
            if self.mailbox_for(peer) == mb:
                return peer
        return mb.split("@", 1)[0]

    def chan_label(self, channel, cid_name=None, cid_num=None):
        m = CHAN_RE.match(channel or "")
        peer = m.group("res") if m else ""
        num = cid_num if cid_num and cid_num not in ("<unknown>", "") else ""
        name = cid_name if cid_name and cid_name not in ("<unknown>", "") else ""
        # Bij trunks is het externe nummer interessanter dan de trunknaam
        if peer in self.names and not (peer in self.trunks and (num or name)):
            return self.names[peer]
        if name and num and name != num:
            return f"{name} ({num})"
        return name or num or self.label(peer) or channel

    def add_event(self, kind, text):
        self.events.appendleft({"t": time.time(), "kind": kind, "text": text})

    # ---------- AMI events ----------
    def on_ami_event(self, msg):
        ev = msg.get("Event", "")
        if ev == "PeerStatus":
            peer = msg.get("Peer", "").split("/", 1)[-1]
            st = msg.get("PeerStatus", "")
            nl = {"Registered": "aangemeld", "Unregistered": "afgemeld", "Reachable": "bereikbaar",
                  "Unreachable": "onbereikbaar", "Lagged": "vertraagd", "Rejected": "geweigerd"}.get(st, st)
            kind = "ok" if st in ("Registered", "Reachable") else "warn" if st == "Lagged" else "bad"
            if st in ("Registered", "Unregistered"):
                self.ua_cache.pop(peer, None)
            self.add_event(kind, f"{self.label(peer)} {nl}")
        elif ev == "ContactStatus":
            st = msg.get("ContactStatus", "")
            nl = {"Created": "aangemeld", "Removed": "afgemeld", "Reachable": "bereikbaar",
                  "Unreachable": "onbereikbaar"}.get(st)
            if nl:
                peer = msg.get("EndpointName") or msg.get("AOR", "")
                self.add_event("ok" if st in ("Created", "Reachable") else "bad", f"{self.label(peer)} {nl}")
        elif ev == "DialBegin":
            src = self.chan_label(msg.get("Channel", ""), msg.get("CallerIDName"), msg.get("CallerIDNum"))
            dst = self.chan_label(msg.get("DestChannel", ""), msg.get("DestCallerIDName"),
                                  msg.get("DestCallerIDNum")) or msg.get("DialString", "")
            self.add_event("call", f"{src} belt {dst}")
        elif ev == "DialEnd":
            dst = self.chan_label(msg.get("DestChannel", ""), None, None)
            st = msg.get("DialStatus", "")
            txt = {"ANSWER": "neemt op", "BUSY": "is in gesprek", "NOANSWER": "neemt niet op",
                   "CANCEL": "– beller hing op", "CONGESTION": "niet bereikbaar",
                   "CHANUNAVAIL": "niet bereikbaar"}.get(st, st.lower())
            self.add_event("ok" if st == "ANSWER" else "warn", f"{dst} {txt}")
        elif ev == "Hangup":
            ch = msg.get("Channel", "")
            if not ch.startswith("Local/"):
                who = self.chan_label(ch, msg.get("CallerIDName"), msg.get("CallerIDNum"))
                cause = msg.get("Cause-txt", "")
                self.add_event("info", f"{who} opgehangen" + (f" ({cause})" if cause else ""))
        elif ev == "MessageWaiting" and self.vm_enabled:
            mb = msg.get("Mailbox", "").lower()
            try:
                new = int(msg.get("New", "0") or 0)
            except ValueError:
                new = 0
            prev = self.vm_new.get(mb)
            self.vm_new[mb] = new
            if prev is not None and new > prev:
                who = self.label(self.peer_for_mailbox(mb))
                self.add_event("vm", f"Nieuw voicemailbericht voor {who} ({new} nieuw)")
        elif ev == "Reload":
            self.ivr_globals_at = 0   # tijden opnieuw inlezen
            self.add_event("info", f"Configuratie herladen {msg.get('Module', '')}".strip())
        else:
            return
        self.kick.set()

    # ---------- snapshot ----------
    def _sip_peer(self, e, busy):
        name = e.get("ObjectName", "")
        raw = e.get("Status", "")
        ip = e.get("IPaddress", "")
        ip = "" if ip in BAD_IPS else ip
        up = raw.upper()
        lat = None
        m = re.search(r"(\d+)\s*ms", raw)
        if up.startswith("OK"):
            state, lat = "ok", int(m.group(1)) if m else None
        elif up.startswith("LAGGED"):
            state, lat = "warn", int(m.group(1)) if m else None
        elif up.startswith("UNREACHABLE"):
            state = "down"
        elif up.startswith("UNMONITORED"):
            state = "ok" if ip else "offline"
        else:
            state = "offline"
        if e.get("Description"):
            self.descriptions[name] = e["Description"]
        return {"tech": "SIP", "name": name, "label": self.label(name), "model": "", "icon": "desk", "state": state,
                "status": raw, "latency": lat, "ip": ip, "in_call": ("SIP", name) in busy}

    def _pjsip_ep(self, e, busy):
        name = e.get("ObjectName", "")
        ds = e.get("DeviceState", "")
        state = "offline" if ds in ("Unavailable", "Invalid", "") else "ok"
        in_call = ("PJSIP", name) in busy or ds in ("In use", "Busy", "Ringing", "Ring+Inuse", "On Hold")
        aors = [a.strip() for a in (e.get("Aor") or "").split(",") if a.strip()]
        return {"tech": "PJSIP", "name": name, "label": self.label(name), "model": "", "icon": "desk", "state": state,
                "status": ds, "latency": None, "ip": "", "in_call": in_call, "aors": aors}

    def _apply_pjsip_contacts(self, pj_peers, contacts):
        """Status, latency en adres van PJSIP-endpoints uit hun contacten (qualify_frequency op de AOR)."""
        # Vaste contacten van trunks (contact= op de AOR) hebben geen endpoint en een
        # ObjectName als 'aor@@hash'; koppel daarom zowel op endpoint als op AOR.
        by_ep, by_aor = {}, {}
        for c in contacts:
            if c.get("Endpoint"):
                by_ep.setdefault(c["Endpoint"], []).append(c)
            by_aor.setdefault(_contact_aor(c), []).append(c)
        for p in pj_peers:
            cs, seen = [], set()
            for c in by_ep.get(p["name"], []) + [c for a in (p.get("aors") or []) + [p["name"]] for c in by_aor.get(a, [])]:
                if id(c) not in seen:
                    seen.add(id(c)); cs.append(c)
            if not cs:
                continue
            ok = [c for c in cs if c.get("Status", "") in ("Reachable", "Avail")]
            best = min(ok, key=lambda c: _rtt_ms(c) if _rtt_ms(c) is not None else 1e9) if ok else cs[0]
            st = best.get("Status", "")
            if st in ("Reachable", "Avail"):
                p["state"] = "ok"
                p["latency"] = _rtt_ms(best)
            elif st in ("Unreachable", "Unavail"):
                p["state"], p["latency"] = "down", None
            elif p["state"] == "offline" and st in ("NonQualified", "Unknown", "Created"):
                p["state"] = "ok"   # contact bekend maar zonder qualify: geen latency
            p["status"] = st or p["status"]
            via = best.get("ViaAddress", "")
            p["ip"] = via.rsplit(":", 1)[0] if via.count(":") == 1 else (via or _contact_info(best.get("Uri", ""))[0])

    async def update_models(self, ami, peers):
        """Vult per toestel 'model' en 'icon' in. User-Agents worden gecachet."""
        now = time.time()
        if any(p["tech"] == "PJSIP" for p in peers):
            try:
                ents = self._pj_contacts if self._pj_contacts is not None else \
                    (await ami.action("PJSIPShowContacts"))[1]
                for e in ents:
                    ep, ua = _contact_endpoint(e), e.get("UserAgent") or ""
                    if ep and ua:
                        self.ua_cache[ep] = (ua, now)
                    if ep:
                        contact, transport = _contact_info(e.get("Uri", ""))
                        try:
                            exp = int(e.get("RegExpire") or 0) or None
                        except ValueError:
                            exp = None
                        rtt = e.get("RoundtripUsec", "")
                        self.peer_info[ep] = {
                            "fetched": now, "contact": contact, "transport": transport,
                            "reg_expires": exp, "via_addr": e.get("ViaAddress", ""),
                            "roundtrip": f"{int(rtt) / 1000:.1f} ms" if rtt.isdigit() and int(rtt) else "",
                        }
            except AMIError:
                pass
        for p in peers:
            name = p["name"]
            if p["tech"] != "SIP" or name in self.trunks:
                continue
            if p["state"] not in ("ok", "warn"):
                continue
            cached = self.ua_cache.get(name)
            if cached and now - cached[1] < self.ua_ttl:
                continue
            try:
                info, _ = await ami.action("SIPshowpeer", Peer=name)
                self.ua_cache[name] = (info.get("SIP-Useragent", "") or "", now)
                self.peer_info[name] = self._sip_details(info, now)
            except AMIError:
                self.ua_cache[name] = ("", now)
        for p in peers:
            ua = self.ua_cache.get(p["name"], ("", 0))[0]
            ua_model, ua_icon = classify_device(ua)
            # Gigaset N-serie (N510/N670/N720/N870 IP PRO) is een basisstation, geen toestel
            base = ua_model if re.match(r"Gigaset N\d{3}", ua_model) else ""
            if p["name"] in self.models:
                model = self.models[p["name"]]
                icon = classify_device(model)[1]
            elif base:
                model = self.dect_handset
                icon = classify_device(model)[1]
            else:
                model, icon = ua_model, ua_icon
            if base and icon in ("dect", "desk"):
                icon = "handset"
            p["model"], p["icon"], p["useragent"], p["via"] = model, icon, ua, base
            fw, mac = ua_details(ua)
            p["firmware"], p["mac"] = fw, mac
            det = dict(self.peer_info.get(p["name"], {}))
            if det:
                det["age"] = int(now - det.pop("fetched", now))
            p["details"] = det

    @staticmethod
    def _sip_details(info, now):
        """Relevante velden uit een chan_sip SIPshowpeer-antwoord."""
        contact, transport = _contact_info(info.get("Reg-Contact", ""))
        m = re.match(r"(\d+)", info.get("RegExpire", ""))
        codecs = info.get("Codecs", "").strip("()").replace("|", ", ")
        yn = lambda k: {"Y": "ja", "N": "nee", "YES": "ja", "NO": "nee"}.get(info.get(k, "").upper(), info.get(k, ""))
        addr = info.get("Address-IP", "")
        if addr and addr not in BAD_IPS and info.get("Address-Port") not in (None, "", "0"):
            addr = f"{addr}:{info['Address-Port']}"
        return {
            "fetched": now,
            "contact": contact, "transport": transport,
            "address": "" if addr in BAD_IPS else addr,
            "reg_expires": now + int(m.group(1)) if m and int(m.group(1)) > 0 else None,
            "callerid": info.get("Callerid", ""),
            "context": info.get("Context", ""),
            "codecs": codecs,
            "dtmf": info.get("SIP-DTMFmode", ""),
            "encryption": yn("SIP-Encryption"),
            "video": yn("SIP-VideoSupport"),
            "nat": ", ".join(k for k, f in (("force_rport", "SIP-Forcerport"), ("comedia", "SIP-Comedia"))
                             if info.get(f, "").upper() in ("Y", "YES")) or "nee",
            "directmedia": yn("SIP-DirectMedia") or yn("SIP-CanReinvite"),
            "call_limit": info.get("Call-limit", ""),
            "qualify": f"elke {int(info['QualifyFreq'].split()[0]) // 1000} s"
                       if info.get("QualifyFreq", "").split() and info["QualifyFreq"].split()[0].isdigit()
                       and int(info["QualifyFreq"].split()[0]) >= 1000 else "",
            "mailbox": info.get("VoiceMailbox", ""),
            "language": info.get("Language", ""),
        }

    async def ivr_status(self, ami, calls):
        if not self.ivr_enabled:
            return None
        now_ts = time.time()
        if now_ts - self.ivr_globals_at > 60:
            vals = {}
            for name in self.ivr_vars["avond"] + self.ivr_vars["kantoor"]:
                try:
                    resp, _ = await ami.action("Getvar", Variable=name)
                    vals[name] = (resp.get("Value") or "").split(";")[0].strip()
                except AMIError:
                    vals[name] = ""
            self.ivr_globals, self.ivr_globals_at = vals, now_ts
        avond = [self.ivr_globals.get(n, "") for n in self.ivr_vars["avond"]]
        kantoor = [self.ivr_globals.get(n, "") for n in self.ivr_vars["kantoor"]]
        if not any(avond) and not any(kantoor):
            return {"found": False}
        now = datetime.now()
        is_avond = any_match(avond, now)
        is_open = any_match(kantoor, now)
        return {
            "found": True,
            "mode": "avond" if is_avond else "dag",
            "mode_until": fmt_moment(next_change(avond, now), now) if any(avond) else "",
            "kantoor_open": is_open,
            "kantoor_until": fmt_moment(next_change(kantoor, now), now) if any(kantoor) else "",
            "in_menu": sum(1 for c in calls if c["status"].startswith("In keuzemenu")),
        }

    def wakeups(self):
        """Geplande wekoproepen uit de spool: [{peer, label, t, when, snoozes, active}]."""
        if not self.wakeup_enabled:
            return None
        if not os.access(self.wakeup_spool, os.R_OK | os.X_OK):
            return {"error": f"Geen leestoegang tot {self.wakeup_spool}", "items": []}
        now = datetime.now()
        items = []
        for path in glob.glob(os.path.join(self.wakeup_spool, "wakeup-*.call")):
            base = os.path.basename(path)[len("wakeup-"):-len(".call")]
            parts = base.rsplit("-", 2)
            if len(parts) != 3:
                continue
            chan = parts[0].replace("_", "/", 1)
            peer = chan.split("/", 1)[-1]
            try:
                ts = os.stat(path).st_mtime
                with open(path, errors="replace") as f:
                    body = f.read()
            except OSError:
                continue
            m = re.search(r"WAKEUP_SNOOZES=(\d+)", body)
            snoozes = int(m.group(1)) if m else 0
            t = datetime.fromtimestamp(ts)
            dd = (t.date() - now.date()).days
            day = "vandaag" if dd <= 0 else "morgen" if dd == 1 else _DAG_NL[t.weekday()]
            items.append({"peer": peer, "label": self.label(peer), "t": ts,
                          "when": f"{day} {t.strftime('%H:%M')}", "day": day,
                          "time": t.strftime("%H:%M"), "snoozes": snoozes, "active": t <= now})
        items.sort(key=lambda x: x["t"])
        return {"error": None, "items": items}

    async def build_snapshot(self, ami):
        settings, _ = await ami.action("CoreSettings")
        status, _ = await ami.action("CoreStatus")
        _, chans = await ami.action("CoreShowChannels")
        chans = [c for c in chans if c.get("Event") == "CoreShowChannel"]

        busy = set()
        for c in chans:
            m = CHAN_RE.match(c.get("Channel", ""))
            if m:
                busy.add((m.group("tech").upper(), m.group("res")))

        peers, regs = [], []
        try:
            _, ents = await ami.action("SIPpeers")
            peers += [self._sip_peer(e, busy) for e in ents if e.get("Event") == "PeerEntry"]
        except AMIError:
            pass  # chan_sip niet geladen
        self._pj_contacts = None
        try:
            _, ents = await ami.action("PJSIPShowEndpoints")
            pj = [self._pjsip_ep(e, busy) for e in ents if e.get("Event") == "EndpointList"]
            if pj:
                # Contacten (één keer per verversing) voor bereikbaarheid en latency (qualify)
                try:
                    _, cts = await ami.action("PJSIPShowContacts")
                    self._pj_contacts = [c for c in cts if c.get("Event") == "ContactList"]
                except AMIError:
                    self._pj_contacts = []
                self._apply_pjsip_contacts(pj, self._pj_contacts)
                # Vaste contacten (contact= op de AOR, typisch trunks) staan niet in
                # PJSIPShowContacts. Haal die per trunk op via PJSIPShowEndpoint.
                for p in pj:
                    if p["name"] not in self.trunks or p["latency"] is not None:
                        continue
                    try:
                        _, det = await ami.action("PJSIPShowEndpoint", Endpoint=p["name"])
                    except AMIError:
                        continue
                    extra = [{"Endpoint": p["name"], "Status": d.get("Status", ""),
                              "RoundtripUsec": d.get("RoundtripUsec", ""), "Uri": d.get("URI", ""),
                              "ObjectName": (d.get("AOR") or p["name"]) + "@@"}
                             for d in det if d.get("Event") == "ContactStatusDetail"]
                    if extra:
                        self._apply_pjsip_contacts([p], extra)
            peers += pj
        except AMIError:
            pass  # PJSIP niet geladen
        peers = [p for p in peers if p["name"] not in self.hidden]
        await self.update_models(ami, peers)
        trunk_peers = [p for p in peers if p["name"] in self.trunks]
        peers = [p for p in peers if p["name"] not in self.trunks]
        peers.sort(key=lambda p: (self.order.get(p["name"], 10_000), p["label"].lower()))

        if self.vm_enabled:
            boxes = {}
            try:
                _, ents = await ami.action("VoicemailUsersList")
                for e in ents:
                    if e.get("Event") != "VoicemailUserEntry":
                        continue
                    key = f"{e.get('VoiceMailbox', '')}@{e.get('VMContext', 'default')}".lower()
                    try:
                        boxes[key] = {"new": int(e.get("NewMessageCount", "0") or 0),
                                      "old": int(e.get("OldMessageCount", "0") or 0)}
                    except ValueError:
                        pass
            except AMIError:
                pass  # app_voicemail niet geladen
            if boxes:
                for p in peers:
                    p["vm"] = boxes.get(self.mailbox_for(p["name"]))
                    if p["vm"] is not None:
                        p["mailbox"] = self.mailbox_for(p["name"])
                        p["vm"]["play"] = self.vm_playback
                for k, v in boxes.items():
                    self.vm_new.setdefault(k, v["new"])

        try:
            _, ents = await ami.action("SIPshowregistry")
            for e in ents:
                if e.get("Event") != "RegistryEntry":
                    continue
                st = e.get("State", "")
                regs.append({"name": f"{e.get('Username', '')}@{e.get('Host', '')}", "tech": "SIP",
                             "state": "ok" if st == "Registered" else "down", "status": {"Registered": "Geregistreerd", "Unregistered": "Niet geregistreerd", "Rejected": "Geweigerd", "Request Sent": "Bezig…", "Auth. Sent": "Bezig…", "No Authentication": "Geen authenticatie", "Failed": "Mislukt", "Timeout": "Time-out"}.get(st, st)})
        except AMIError:
            pass
        try:
            _, ents = await ami.action("PJSIPShowRegistrationsOutbound")
            for e in ents:
                if e.get("Event") != "OutboundRegistrationDetail":
                    continue
                st = e.get("Status", "")
                regs.append({"name": e.get("ObjectName") or e.get("ServerUri", ""), "tech": "PJSIP",
                             "state": "ok" if st == "Registered" else "down", "status": {"Registered": "Geregistreerd", "Unregistered": "Niet geregistreerd", "Rejected": "Geweigerd", "Request Sent": "Bezig…", "Auth. Sent": "Bezig…", "No Authentication": "Geen authenticatie", "Failed": "Mislukt", "Timeout": "Time-out"}.get(st, st)})
        except AMIError:
            pass

        self.record_latency(trunk_peers)
        self.trunk_state = {p["name"]: {"name": p["name"], "label": p["label"], "state": p["state"],
                                        "latency": p["latency"]} for p in trunk_peers}
        for p in trunk_peers:
            st = {"ok": "ok", "warn": "warn"}.get(p["state"], "down")
            txt = {"ok": "Bereikbaar", "warn": "Vertraagd", "down": "Onbereikbaar"}.get(p["state"], "Niet aangemeld")
            regs.insert(0, {"name": p["label"], "tech": p["tech"], "state": st,
                            "status": txt + (f" · {p['latency']} ms" if p["latency"] is not None else "")})

        # Wekoproepen per toestel
        wk = self.wakeups()
        if wk:
            first = {}
            for w in wk["items"]:
                first.setdefault(w["peer"], w)
            for p in peers:
                w = first.get(p["name"])
                p["wakeup"] = {"time": w["time"], "when": w["when"]} if w else None

        # Kanalen groeperen tot gesprekken (Local-kanalen overslaan)
        groups = {}
        for c in chans:
            ch = c.get("Channel", "")
            if ch.startswith("Local/"):
                continue
            groups.setdefault(c.get("Linkedid") or c.get("Uniqueid") or ch, []).append(c)
        calls = []
        for gid, cs in groups.items():
            parties = [{"label": self.chan_label(c.get("Channel"), c.get("CallerIDName"), c.get("CallerIDNum")),
                        "channel": c.get("Channel", ""), "state": c.get("ChannelStateDesc", ""),
                        "app": c.get("Application", "")} for c in cs]
            states = {p["state"] for p in parties}
            apps = {p["app"] for p in parties}
            bridged = any(c.get("BridgeId") for c in cs)
            if "Up" in states and len(parties) >= 2 and bridged:
                st, kind = "Verbonden", "ok"
            elif states & {"Ringing", "Ring"} or "Dial" in apps:
                st, kind = "Gaat over", "warn"
            elif apps & IVR_APPS:
                st, kind = f"In keuzemenu ({cs[0].get('Context', '')})", "call"
            elif "Queue" in apps:
                st, kind = "In wachtrij", "call"
            elif apps & {"VoiceMail", "VoiceMailMain"}:
                st, kind = "Voicemail", "call"
            else:
                st, kind = "Actief", "call"
            detail = ", ".join(sorted(a for a in apps if a and a != "AppDial"))
            calls.append({"id": gid, "parties": parties, "status": st, "kind": kind, "detail": detail,
                          "duration": max(parse_duration(c.get("Duration")) for c in cs)})
        calls.sort(key=lambda c: -c["duration"])

        return {
            "connected": True, "error": None, "title": self.title, "server_time": time.time(),
            "system": {
                "name": settings.get("SystemName", ""),
                "version": settings.get("AsteriskVersion", ""),
                "startup": to_epoch(status.get("CoreStartupDate"), status.get("CoreStartupTime")),
                "reload": to_epoch(status.get("CoreReloadDate"), status.get("CoreReloadTime")),
                "current_calls": int(status.get("CoreCurrentCalls", "0") or 0),
                "channels": len(chans),
            },
            "ivr": await self.ivr_status(ami, calls),
            "wakeups": wk,
            "peers": peers, "registrations": regs, "calls": calls, "events": list(self.events),
            "history": await self._history_for(peers),
        }

    async def _history_for(self, peers):
        try:
            h = await self.cdr_summary()
        except Exception as e:   # belgeschiedenis mag het dashboard nooit laten vastlopen
            log.exception("CDR lezen mislukt")
            h = {"error": f"CDR lezen mislukt: {e}", "calls": [], "stats": {}}
        if h is None:
            return None
        for p in peers:
            p["cdr"] = h.get("stats", {}).get(p["name"])
        return {k: v for k, v in h.items() if k != "stats"}

    # ---------- maandoverzichten ----------
    def rapporten(self):
        try:
            namen = sorted((n for n in os.listdir(self.rapport_dir) if RAPPORT_RE.match(n)), reverse=True)
        except OSError:
            return []
        out = []
        for n in namen[:24]:
            m = RAPPORT_RE.match(n)
            out.append({"file": n, "year": int(m.group(1)), "month": int(m.group(2))})
        return out

    async def maak_rapport(self, maand):
        """Maakt op verzoek het maandoverzicht (zonder mailen) met maandrapport.py."""
        m = re.match(r"^(\d{4})-(\d{2})$", maand or "")
        if not m or not 1 <= int(m.group(2)) <= 12:
            return 400, {"error": "Ongeldige maand"}
        if not self.config_path:
            return 500, {"error": "Configuratiepad onbekend"}
        if self._rapport_bezig:
            return 409, {"error": "Er wordt al een overzicht gemaakt"}
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "maandrapport.py")
        self._rapport_bezig = True
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, script, "-c", self.config_path, "-m", maand, "--geen-mail",
                "--map", self.rapport_dir, "--geen-persoonlijk", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                _, err = await asyncio.wait_for(proc.communicate(), 180)
            except asyncio.TimeoutError:
                proc.kill()
                return 500, {"error": "Maken duurde te lang"}
        finally:
            self._rapport_bezig = False
        if proc.returncode:
            regels = [l for l in err.decode(errors="replace").strip().splitlines() if l.strip()]
            msg = regels[-1] if regels else "onbekende fout"
            if "No module named 'reportlab'" in msg:
                msg = "python3-reportlab is niet geïnstalleerd (apt install python3-reportlab)"
            msg = re.sub(r"^\S+ \S+ (ERROR|INFO|WARNING) ", "", msg)
            return 500, {"error": msg}
        naam = f"telefoonoverzicht-{maand}.pdf"
        return 200, {"file": naam}

    # ---------- latency-geschiedenis trunks ----------
    def _lat_file(self):
        return os.path.join(self.state_dir, "latency.json")

    def _load_latency(self):
        try:
            with open(self._lat_file(), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        cutoff = time.time() - 86400
        for name, pts in (data.get("trunks") or {}).items():
            self.lat[name] = deque((p for p in pts if p and p[0] >= cutoff), maxlen=1440)

    def _save_latency(self, now):
        if now - self._lat_saved < 300:
            return
        self._lat_saved = now
        path = self._lat_file()
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"trunks": {k: list(v) for k, v in self.lat.items()}}, f)
            os.replace(tmp, path)
        except OSError as e:
            if not self._lat_save_warned:
                log.warning("Latency-geschiedenis niet opgeslagen in %s (%s); blijft alleen in geheugen",
                            self.state_dir, e.strerror)
                self._lat_save_warned = True

    def _flush_minute(self, name, cur):
        minute, total, n, mx, down, samples = cur
        avg = round(total / n, 1) if n else None
        # Een minuut telt als onbereikbaar als de helft of meer van de metingen 'down' was
        self.lat.setdefault(name, deque(maxlen=1440)).append(
            [minute, avg, mx if n else None, 1 if samples and down * 2 >= samples else 0])

    def record_latency(self, trunk_peers):
        now = time.time()
        minute = int(now // 60) * 60
        for p in trunk_peers:
            name = p["name"]
            cur = self._lat_cur.get(name)
            if cur and cur[0] != minute:
                self._flush_minute(name, cur)
                cur = None
            if not cur:
                cur = self._lat_cur[name] = [minute, 0.0, 0, 0, 0, 0]
            cur[5] += 1
            if p["state"] in ("down", "offline"):
                cur[4] += 1
            elif p["latency"] is not None:
                cur[1] += p["latency"]
                cur[2] += 1
                cur[3] = max(cur[3], p["latency"])
        self._save_latency(now)

    def latency_history(self):
        out = []
        cutoff = time.time() - 86400
        names = [n for n in self.trunks if n in self.lat or n in self._lat_cur]
        for name in names:
            pts = [p for p in self.lat.get(name, ()) if p[0] >= cutoff]
            cur = self._lat_cur.get(name)
            if cur and cur[5]:
                avg = round(cur[1] / cur[2], 1) if cur[2] else None
                pts.append([cur[0], avg, cur[3] if cur[2] else None, 1 if cur[4] * 2 >= cur[5] else 0])
            out.append({"name": name, "label": self.label(name), "points": pts})
        return {"now": time.time(), "trunks": out}

    def publish(self, snap):
        self.snapshot = snap
        if self.mqtt:
            self.mqtt.update()
        data = json.dumps(snap, ensure_ascii=False)
        for q in list(self.clients):
            if q.full():
                q.get_nowait()
            q.put_nowait(data)

    async def run_ami(self):
        c = self.cfg
        backoff = 2
        while True:
            ami = AMIClient(c.get("ami", "host", fallback="127.0.0.1"),
                            c.getint("ami", "port", fallback=5038),
                            c.get("ami", "username"),
                            os.environ.get("AMI_SECRET") or c.get("ami", "secret"),
                            on_event=self.on_ami_event, on_close=self.kick.set)
            try:
                await ami.connect()
                log.info("Verbonden met %s:%s (%s)", ami.host, ami.port, ami.banner)
                self.add_event("ok", "Verbonden met Asterisk")
                self.was_connected, backoff = True, 2
                while ami.connected:
                    self.kick.clear()
                    self.publish(await self.build_snapshot(ami))
                    try:
                        await asyncio.wait_for(self.kick.wait(), self.poll)
                        await asyncio.sleep(0.4)  # bundel snel opeenvolgende events
                    except asyncio.TimeoutError:
                        pass
                raise AMIError("Verbinding verbroken")
            except Exception as e:
                err = str(e) or e.__class__.__name__
                log.warning("AMI: %s", err)
                if self.was_connected:
                    self.add_event("bad", "Verbinding met Asterisk verbroken"
                                   + ("" if err == "Verbinding verbroken" else f": {err}"))
                    self.was_connected = False
                snap = dict(self.snapshot or {"title": self.title, "system": {}, "peers": [],
                                              "registrations": [], "calls": []})
                snap.update(connected=False, error=err, server_time=time.time(), events=list(self.events))
                self.publish(snap)
            finally:
                await ami.close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    # ---------- belgeschiedenis ----------
    def _peer_of(self, channel):
        m = CHAN_RE.match(channel or "")
        if not m or m.group("tech").upper() == "LOCAL":
            return None
        return m.group("res")

    def _summarize_call(self, rows):
        rows.sort(key=lambda r: r["t"])
        real = [r for r in rows if self._peer_of(r["channel"])] or rows
        first = real[0]
        a_peer = self._peer_of(first["channel"])
        m = CID_RE.match(first.get("clid", ""))
        cid_name, cid_num = (m.group(1).strip(), m.group(2).strip()) if m else ("", first.get("src", ""))
        cid_num = cid_num or first.get("src", "")
        dst_peers = [self._peer_of(r["dstchannel"]) for r in rows]
        if a_peer in self.trunks:
            direction = "in"
            caller = cid_name if cid_name and cid_name != cid_num else ""
            caller = f"{caller} ({cid_num})" if caller and cid_num else (caller or cid_num or "Onbekend nummer")
        else:
            direction = "out" if any(d in self.trunks for d in dst_peers if d) else "intern"
            caller = self.label(a_peer) if a_peer else (cid_name or cid_num or "?")
        targets = []
        for d in dst_peers:
            if d and d not in self.trunks and d != a_peer and d not in targets:
                targets.append(d)
        answered = [r for r in rows if r["disposition"] == "ANSWERED" and self._peer_of(r["dstchannel"])
                    and self._peer_of(r["dstchannel"]) != a_peer]
        talk = max((r["billsec"] for r in answered), default=0)
        vm = any(r["lastapp"].lower() == "voicemail" for r in rows)
        if direction == "out":
            callee = next((r["dst"] for r in rows if self._peer_of(r["dstchannel"]) in self.trunks), first["dst"])
            to = callee
            if answered:
                status, kind = "gesprek", "ok"
            else:
                disp = next((r["disposition"] for r in reversed(rows) if self._peer_of(r["dstchannel"]) in self.trunks),
                            rows[-1]["disposition"])
                status, kind = {"BUSY": ("bezet", "warn"), "NO ANSWER": ("niet opgenomen", "warn")}.get(
                    disp, ("mislukt", "bad"))
        else:
            who = [self._peer_of(r["dstchannel"]) for r in answered]
            if answered:
                to = self.label(who[0])
                status, kind = "beantwoord", "ok"
            else:
                to = ", ".join(self.label(t) for t in targets) or ("voicemail" if vm else "keuzemenu")
                if vm:
                    status, kind = "voicemail", "vm"
                elif targets:
                    status, kind = "gemist", "bad"
                else:
                    status, kind = "opgehangen in menu", "info"
        return {"t": first["t"], "dir": direction, "from": caller, "number": cid_num if direction == "in" else "",
                "to": to, "status": status, "kind": kind, "talk": talk, "a_peer": a_peer,
                "answered_by": [self._peer_of(r["dstchannel"]) for r in answered], "targets": targets}

    async def cdr_summary(self):
        if not self.cdr_enabled:
            return None
        return await self._cdr_from_db()

    # --- MariaDB/MySQL (cdr_odbc / cdr_adaptive_odbc) ---
    def _db_query_pymysql(self, sql, args):
        import pymysql   # apt install python3-pymysql
        db = self.cdr_db
        kw = dict(user=db["username"], password=db["password"], database=db["database"],
                  connect_timeout=5, read_timeout=15, cursorclass=pymysql.cursors.DictCursor, charset="utf8mb4")
        if db["socket"]:
            kw["unix_socket"] = db["socket"]
        else:
            kw.update(host=db["host"], port=int(db["port"]))
        conn = pymysql.connect(**kw)
        try:
            with conn.cursor() as cur:
                cur.execute(sql, args)
                return list(cur.fetchall())
        finally:
            conn.close()

    async def _db_query_cli(self, sql):
        exe = shutil.which("mariadb") or shutil.which("mysql")
        if not exe:
            raise CDRError("python3-pymysql of de mariadb-client is niet geïnstalleerd")
        db = self.cdr_db
        lines = ["[client]", f"user={db['username']}", f"password={db['password']}"]
        lines += [f"socket={db['socket']}"] if db["socket"] else [f"host={db['host']}", f"port={db['port']}"]
        # Wachtwoord via een tijdelijk bestand (0600), niet op de opdrachtregel
        fd, path = tempfile.mkstemp(prefix="dash-cdr-", suffix=".cnf")
        try:
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(lines) + "\n")
            proc = await asyncio.create_subprocess_exec(
                exe, f"--defaults-extra-file={path}", "--batch", "--connect-timeout=5",
                "--default-character-set=utf8mb4", "-e", sql, db["database"],
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(proc.communicate(), 20)
        finally:
            os.unlink(path)
        if proc.returncode:
            raise CDRError(err.decode(errors="replace").strip().splitlines()[-1] if err.strip() else "query mislukt")
        return parse_mysql_batch(out.decode("utf-8", "replace"))

    async def _db_query(self, sql, args=()):
        try:
            import pymysql  # noqa: F401
        except ImportError:
            # Geen pymysql: argumenten zijn bij ons altijd getallen, dus veilig in te vullen
            return await self._db_query_cli(sql % tuple(int(a) for a in args))
        return await asyncio.to_thread(self._db_query_pymysql, sql, args)

    async def _cdr_from_db(self):
        now = time.time()
        today = datetime.now().date()
        if self._cdr is not None and now - self._cdr_at < 10 and self._cdr_key == today:
            return self._cdr
        day0 = datetime.combine(today, datetime.min.time()).timestamp()
        since = min(day0 - today.weekday() * 86400, now - self.cdr_days * 86400)
        try:
            rows = await self.cdr_rows_between(since, None, limit=20000)
        except CDRError as e:
            return {"error": str(e), "calls": [], "stats": {}}
        self._cdr = self._summarize_cdr(rows, today)
        self._cdr_at, self._cdr_key = now, today
        return self._cdr

    async def cdr_rows_between(self, t0, t1=None, limit=200000):
        """CDR-rijen met begintijd in [t0, t1). Gooit CDRError met een leesbare melding."""
        db = self.cdr_db
        if not (IDENT_RE.match(db["table"]) and IDENT_RE.match(db["database"])):
            raise CDRError("Ongeldige tabel- of databasenaam in [cdr]")
        try:
            if self._cdr_cols is None:
                cols = await self._db_query(f"SHOW COLUMNS FROM `{db['table']}`")
                self._cdr_cols = {(c.get("Field") or "").lower() for c in cols}
            tcol = "start" if "start" in self._cdr_cols else "calldate"
            if tcol not in self._cdr_cols:
                raise CDRError(f"Tabel {db['table']} heeft geen kolom 'calldate' of 'start'")
            want = [c for c in CDR_FIELDS + ("calldate", "uniqueid", "linkedid") if c in self._cdr_cols]
            where = f"`{tcol}` >= FROM_UNIXTIME(%s)"
            args = [int(t0)]
            if t1 is not None:
                where += f" AND `{tcol}` < FROM_UNIXTIME(%s)"
                args.append(int(t1))
            sql = (f"SELECT {', '.join(f'`{c}`' for c in want)} FROM `{db['table']}` "
                   f"WHERE {where} ORDER BY `{tcol}` LIMIT {int(limit)}")
            raw = await self._db_query(sql, tuple(args))
        except CDRError:
            self._cdr_cols = None
            raise
        except Exception as e:
            self._cdr_cols = None
            msg = str(e.args[1]) if isinstance(e.args, tuple) and len(e.args) > 1 else str(e)
            raise CDRError(f"CDR-database niet bereikbaar: {msg}")
        return [r for r in (cdr_db_row(d) for d in raw) if r]

    def group_calls(self, rows):
        """Groepeert CDR-rijen tot gesprekken (zie _summarize_call), oplopend in tijd."""
        groups, order = {}, []
        for r in rows:
            gid = r["linkedid"] or r["uniqueid"] or f"{r['channel']}|{r['start']}"
            if not r["linkedid"] and not self._peer_of(r["channel"]) and order:
                for g in reversed(order[-10:]):
                    g0 = groups[g][0]
                    if g0["src"] == r["src"] and -2 <= r["t"] - g0["t"] <= 120:
                        gid = g
                        break
            if gid not in groups:
                groups[gid] = []
                order.append(gid)
            groups[gid].append(r)
        calls = [self._summarize_call(groups[g]) for g in order]
        calls.sort(key=lambda c: c["t"])
        return calls

    def _summarize_cdr(self, rows, today):
        # Rijen groeperen tot gesprekken: op linkedid, anders op uniqueid;
        # Local-kanalen zonder linkedid worden bij het gesprek van dezelfde beller gezet.
        calls = self.group_calls(rows)

        day0 = datetime.combine(today, datetime.min.time()).timestamp()
        week0 = day0 - today.weekday() * 86400
        stats = {}
        def bump(peer, c, missed=False):
            if not peer:
                return
            s_ = stats.setdefault(peer, {"today": {"calls": 0, "talk": 0, "missed": 0},
                                         "week": {"calls": 0, "talk": 0, "missed": 0}})
            for span, t0 in (("today", day0), ("week", week0)):
                if c["t"] >= t0:
                    if missed:
                        s_[span]["missed"] += 1
                    else:
                        s_[span]["calls"] += 1
                        s_[span]["talk"] += c["talk"]
        missed_today = 0
        for c in calls:
            if c["t"] < week0:
                continue
            if c["dir"] != "in":
                bump(c["a_peer"], c)
            for p_ in c["answered_by"]:
                if p_ != c["a_peer"]:
                    bump(p_, c)
            if c["kind"] in ("bad", "vm") and c["dir"] != "out":
                for p_ in c["targets"]:
                    bump(p_, c, missed=True)
                if c["t"] >= day0:
                    missed_today += 1
        recent = [{k: v for k, v in c.items() if k not in ("a_peer", "answered_by", "targets")}
                  for c in reversed(calls[-self.cdr_limit:])]
        # Gesprekken per dag (laatste 14 dagen) voor de grafiek
        days = [today - timedelta(days=i) for i in range(13, -1, -1)]
        daily = {d: {"date": d.isoformat(), "answered": 0, "missed": 0, "out": 0} for d in days}
        for c in calls:
            d = datetime.fromtimestamp(c["t"]).date()
            if d not in daily:
                continue
            if c["dir"] == "out":
                daily[d]["out"] += 1
            elif c["kind"] == "ok":
                daily[d]["answered"] += 1
            elif c["kind"] in ("bad", "vm"):
                daily[d]["missed"] += 1
        return {"error": None, "calls": recent, "stats": stats, "missed_today": missed_today,
                "daily": [daily[d] for d in days]}

    # ---------- voicemail ----------
    def vm_allowed(self, mb):
        if not (self.vm_enabled and self.vm_playback) or not MBX_RE.match(mb or ""):
            return False
        return mb in {p.get("mailbox") for p in (self.snapshot or {}).get("peers", [])}

    def _ci_join(self, base, name):
        """Pad binnen base, ongevoelig voor hoofdletters (mailbox 'Kantoor' vs 'kantoor')."""
        path = os.path.join(base, name)
        if os.path.isdir(path):
            return path
        try:
            for entry in os.listdir(base):
                if entry.lower() == name.lower() and os.path.isdir(os.path.join(base, entry)):
                    return os.path.join(base, entry)
        except OSError:
            pass
        return None

    def vm_dir(self, mb):
        box, ctx = mb.split("@", 1)
        d = self._ci_join(self.vm_spool, ctx)
        d = d and self._ci_join(d, box)
        if not d:
            return None
        root = os.path.realpath(self.vm_spool) + os.sep
        return d if os.path.realpath(d).startswith(root) else None

    def vm_messages(self, mb):
        d = self.vm_dir(mb)
        if not d:
            if not os.access(self.vm_spool, os.R_OK | os.X_OK):
                return {"error": f"Geen leestoegang tot {self.vm_spool}", "messages": []}
            return {"error": None, "messages": []}
        if not os.access(d, os.R_OK | os.X_OK):
            return {"error": f"Geen leestoegang tot {d}", "messages": []}
        msgs = []
        for folder in VM_FOLDERS:
            for txt in sorted(glob.glob(os.path.join(d, folder, "msg[0-9][0-9][0-9][0-9].txt"))):
                cp = configparser.ConfigParser(interpolation=None, strict=False)
                try:
                    with open(txt, encoding="utf-8", errors="replace") as f:
                        cp.read_string(f.read())
                    info = cp["message"]
                except (OSError, configparser.Error, KeyError):
                    continue
                cid = info.get("callerid", "")
                m = CID_RE.match(cid)
                name, num = (m.group(1).strip(), m.group(2).strip()) if m else (cid.strip(), "")
                name, num = ("" if x.lower() in ("unknown", "<unknown>") else x for x in (name, num))
                if num in self.names:
                    who = self.names[num]
                elif name and num and name != num:
                    who = f"{name} ({num})"
                else:
                    who = name or num or "Onbekend nummer"
                stem = txt[:-4]
                audio = next((e for e in VM_AUDIO_EXTS if os.path.exists(f"{stem}.{e}")), None)
                try:
                    t = int(info.get("origtime", "0"))
                except ValueError:
                    t = int(os.path.getmtime(txt))
                try:
                    dur = int(info.get("duration", "0"))
                except ValueError:
                    dur = 0
                msgs.append({"folder": folder, "status": VM_FOLDER_NL[folder], "msg": os.path.basename(stem),
                             "who": who, "number": num, "t": t, "duration": dur, "audio": audio is not None,
                             "urgent": folder == "Urgent" or "urgent" in info.get("flag", "").lower()})
        msgs.sort(key=lambda x: -x["t"])
        return {"error": None, "messages": msgs}

    async def vm_wav(self, src):
        """Geeft afspeelbare WAV-bytes; zet GSM/ulaw/alaw/wav49 om met ffmpeg of sox."""
        key = (src, os.path.getmtime(src))
        if key in self._audio_cache:
            return self._audio_cache[key]
        ext = src.rsplit(".", 1)[-1]
        if ext in ("wav", "wav16"):
            with open(src, "rb") as f:
                data = f.read()
        else:
            ff, sx = shutil.which("ffmpeg"), shutil.which("sox")
            inflags = {"gsm": ["-f", "gsm", "-ar", "8000"], "ulaw": ["-f", "mulaw", "-ar", "8000", "-ac", "1"],
                       "alaw": ["-f", "alaw", "-ar", "8000", "-ac", "1"], "WAV": [], "g722": ["-f", "g722"]}
            if ff:
                cmd = [ff, "-nostdin", "-loglevel", "error", *inflags[ext], "-i", src,
                       "-f", "wav", "-acodec", "pcm_s16le", "-ac", "1", "-"]
            elif sx and ext in ("gsm", "WAV"):
                cmd = [sx, src, "-t", "wav", "-e", "signed-integer", "-b", "16", "-"]
            else:
                raise AudioError(f"Bericht staat als .{ext} opgeslagen; installeer ffmpeg (of sox) om het "
                                 f"af te spelen, of zet format=wav in voicemail.conf")
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), 30)
            except asyncio.TimeoutError:
                proc.kill()
                raise AudioError("Omzetten duurde te lang")
            i = out.find(b"data", 12)
            if proc.returncode or i < 0 or len(out) - i - 8 < 160:   # minder dan ~10 ms audio
                if not proc.returncode:
                    raise AudioError("Audiobestand is leeg of beschadigd")
                raise AudioError("Omzetten mislukt: " + (err.decode(errors="replace").strip()[:200] or "onbekend"))
            data = fix_wav_sizes(out)
        if len(self._audio_cache) > 30:
            self._audio_cache.clear()
        self._audio_cache[key] = data
        return data

    async def _vm_audio(self, w, q, headers):
        mb, folder, msg = q.get("mb", "").lower(), q.get("f", ""), q.get("m", "")
        if not self.vm_allowed(mb) or folder not in VM_FOLDERS or not MSG_RE.match(msg):
            return await self._send(w, 404, b"Niet gevonden", "text/plain; charset=utf-8")
        d = self.vm_dir(mb)
        stem = os.path.join(d, folder, msg) if d else ""
        src = next((f"{stem}.{e}" for e in VM_AUDIO_EXTS if stem and os.path.exists(f"{stem}.{e}")), None)
        if not src:
            return await self._send(w, 404, "Bericht niet (meer) gevonden".encode(), "text/plain; charset=utf-8")
        try:
            data = await self.vm_wav(src)
        except (AudioError, OSError) as e:
            return await self._send(w, 415, str(e).encode(), "text/plain; charset=utf-8")
        box = mb.split("@", 1)[0]
        disp = "attachment" if q.get("dl") else "inline"
        extra = {"Accept-Ranges": "bytes",
                 "Content-Disposition": f'{disp}; filename="voicemail-{box}-{folder.lower()}-{msg}.wav"'}
        rng = re.match(r"bytes=(\d*)-(\d*)$", headers.get("range", ""))
        if rng and (rng.group(1) or rng.group(2)):
            size = len(data)
            if rng.group(1):
                start = int(rng.group(1))
                end = min(int(rng.group(2)), size - 1) if rng.group(2) else size - 1
            else:
                start, end = max(0, size - int(rng.group(2))), size - 1
            if start >= size or start > end:
                return await self._send(w, 416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
            return await self._send(w, 206, data[start:end + 1], "audio/wav", extra)
        await self._send(w, 200, data, "audio/wav", extra)

    # ---------- HTTP ----------
    async def _send(self, w, code, body, ctype, extra=None):
        reason = {200: "OK", 206: "Partial Content", 400: "Bad Request", 403: "Forbidden", 409: "Conflict",
                  500: "Internal Server Error", 401: "Unauthorized", 404: "Not Found",
                  405: "Method Not Allowed", 415: "Unsupported Media Type",
                  416: "Range Not Satisfiable"}.get(code, "OK")
        hdr = [f"HTTP/1.1 {code} {reason}", f"Content-Type: {ctype}", f"Content-Length: {len(body)}",
               "Cache-Control: no-store", "X-Content-Type-Options: nosniff", "Connection: close"]
        hdr += [f"{k}: {v}" for k, v in (extra or {}).items()]
        w.write(("\r\n".join(hdr) + "\r\n\r\n").encode() + body)
        await w.drain()

    async def _sse(self, w):
        w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                b"Connection: keep-alive\r\nX-Accel-Buffering: no\r\n\r\nretry: 3000\n\n")
        q = asyncio.Queue(maxsize=3)
        self.clients.add(q)
        try:
            if self.snapshot:
                w.write(f"data: {json.dumps(self.snapshot, ensure_ascii=False)}\n\n".encode())
            await w.drain()
            while True:
                try:
                    data = await asyncio.wait_for(q.get(), 15)
                    w.write(f"data: {data}\n\n".encode())
                except asyncio.TimeoutError:
                    w.write(b": ping\n\n")
                await w.drain()
        finally:
            self.clients.discard(q)

    async def handle_http(self, reader, writer):
        try:
            req = await asyncio.wait_for(reader.readline(), 10)
            parts = req.decode(errors="replace").split()
            if len(parts) < 2:
                return
            method = parts[0]
            path, _, query = parts[1].partition("?")
            q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
            headers = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), 10)
                if line in (b"\r\n", b"\n", b""):
                    break
                k, _, v = line.decode(errors="replace").partition(":")
                headers[k.strip().lower()] = v.strip()
            if self.auth and not hmac.compare_digest(headers.get("authorization", ""), self.auth):
                await self._send(writer, 401, b"Inloggen vereist", "text/plain; charset=utf-8",
                                 {"WWW-Authenticate": 'Basic realm="Asterisk dashboard", charset="UTF-8"'})
                return
            if method == "POST" and path == "/api/rapporten/maak":
                # Alleen vanuit het dashboard zelf (eigen header), niet via een formulier van een andere site
                if headers.get("x-dashboard") != "1":
                    await self._send(writer, 403, b"Niet toegestaan", "text/plain")
                else:
                    code, res = await self.maak_rapport(q.get("maand", ""))
                    await self._send(writer, code, json.dumps(res, ensure_ascii=False).encode(),
                                     "application/json; charset=utf-8")
            elif method != "GET":
                await self._send(writer, 405, b"", "text/plain")
            elif path in ("/", "/index.html"):
                await self._send(writer, 200, INDEX_HTML.encode(), "text/html; charset=utf-8")
            elif path == "/api/status":
                await self._send(writer, 200, json.dumps(self.snapshot or {}, ensure_ascii=False).encode(),
                                 "application/json; charset=utf-8")
            elif path == "/api/stream":
                await self._sse(writer)
            elif path == "/api/rapporten":
                await self._send(writer, 200, json.dumps(self.rapporten()).encode(),
                                 "application/json; charset=utf-8")
            elif path.startswith("/rapporten/"):
                naam = path.rsplit("/", 1)[-1]
                f = os.path.join(self.rapport_dir, naam)
                if RAPPORT_RE.match(naam) and os.path.isfile(f):
                    with open(f, "rb") as fh:
                        body = fh.read()
                    disp = "attachment" if q.get("dl") else "inline"
                    await self._send(writer, 200, body, "application/pdf",
                                     {"Content-Disposition": f'{disp}; filename="{naam}"'})
                else:
                    await self._send(writer, 404, b"Niet gevonden", "text/plain; charset=utf-8")
            elif path == "/api/latency":
                await self._send(writer, 200, json.dumps(self.latency_history()).encode(),
                                 "application/json; charset=utf-8")
            elif path == "/api/voicemail":
                mb = q.get("mb", "").lower()
                if not self.vm_allowed(mb):
                    await self._send(writer, 404, b'{"error": "Onbekende mailbox", "messages": []}',
                                     "application/json; charset=utf-8")
                else:
                    await self._send(writer, 200, json.dumps(self.vm_messages(mb), ensure_ascii=False).encode(),
                                     "application/json; charset=utf-8")
            elif path == "/api/voicemail/audio":
                await self._vm_audio(writer, q, headers)
            elif path == "/healthz":
                ok = bool(self.snapshot and self.snapshot.get("connected"))
                await self._send(writer, 200, b"ok" if ok else b"asterisk-offline", "text/plain")
            else:
                await self._send(writer, 404, b"Niet gevonden", "text/plain; charset=utf-8")
        except (asyncio.TimeoutError, ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# Webpagina
# --------------------------------------------------------------------------- #

INDEX_HTML = r"""<!doctype html>
<html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telefooncentrale</title>
<style>
:root{--bg:#0f1115;--panel:#171a21;--line:#262b36;--text:#e6e8ee;--mute:#8b93a7;
--ok:#3ecf8e;--warn:#f5b546;--bad:#f26d6d;--off:#5b6273;--call:#6aa8ff;
--s1:#338ced;--s2:#e76624;--s3:#00a888}
@media (prefers-color-scheme:light){:root{--bg:#f4f5f8;--panel:#fff;--line:#e3e6ec;--text:#1b1f29;
--mute:#667085;--ok:#12a36a;--warn:#c98400;--bad:#d64545;--off:#a0a7b6;--call:#2f6fdb;
--s1:#257de0;--s2:#f47230;--s3:#00b894}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{display:flex;flex-wrap:wrap;align-items:center;gap:12px;padding:16px 20px;border-bottom:1px solid var(--line)}
h1{font-size:19px;margin:0;font-weight:650}
.sub{color:var(--mute);font-size:13px}
.pill{margin-left:auto;display:inline-flex;align-items:center;gap:8px;padding:5px 12px;border-radius:999px;border:1px solid var(--line);font-size:13px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--off);flex:none}
.dot.ok{background:var(--ok)}.dot.warn{background:var(--warn)}.dot.bad{background:var(--bad)}.dot.call{background:var(--call)}
.dot.info{background:var(--mute)}.dot.vm{background:var(--warn)}
.pulse{animation:p 2s infinite}@keyframes p{50%{opacity:.35}}
main{padding:20px;display:grid;gap:18px;max-width:1200px;margin:0 auto}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.stat,section{background:var(--panel);border:1px solid var(--line);border-radius:12px}
.stat{padding:14px 16px}
.stat b{display:block;font-size:24px;font-weight:650;font-variant-numeric:tabular-nums}
.stat span{color:var(--mute);font-size:13px}
section{padding:16px}
h2{font-size:12.5px;text-transform:uppercase;letter-spacing:.07em;color:var(--mute);margin:0 0 12px;font-weight:600}
.cols{display:grid;grid-template-columns:2fr 1fr;gap:18px;align-items:start}
.stack{display:grid;gap:18px}
@media(max-width:860px){.cols{grid-template-columns:1fr}}
main>*,.cols>*,.stack>*,.stats>*{min-width:0}
@media(max-width:420px){main{padding:12px;gap:12px}header{padding:12px}.stats{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.stat{padding:12px}.stat b{font-size:22px}section{padding:14px}.peers{grid-template-columns:1fr}#calls .grow>div:first-child{white-space:normal}}
.peers{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px}
.peer{border:1px solid var(--line);border-radius:10px;padding:10px 12px;display:grid;gap:2px}
.peer.incall{border-color:var(--call)}
.peer{grid-template-columns:44px 1fr;column-gap:10px;align-items:start}
.peer>.info{display:grid;gap:2px;min-width:0}
.dev{width:44px;height:44px;color:var(--mute)}
.peer.ok .dev{color:var(--ok)}.peer.warn .dev{color:var(--warn)}.peer.down .dev{color:var(--bad)}.peer.incall .dev{color:var(--call)}
.model{font-size:12px;color:var(--mute);overflow-wrap:anywhere}
.peer.offline,.peer.down{opacity:.75}
.top{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;font-weight:600;min-width:0}
.top span:nth-child(2){overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{color:var(--mute);font-size:12.5px;font-variant-numeric:tabular-nums}
.badge{font-size:11px;padding:1px 7px;border-radius:999px;background:color-mix(in srgb,var(--call) 18%,transparent);color:var(--call);margin-left:auto;font-weight:600;white-space:nowrap}
.badge.vm{background:color-mix(in srgb,var(--warn) 22%,transparent);color:var(--warn)}
.badge+.badge{margin-left:4px}
.wkline{font-size:12.5px;color:var(--ok)}
.wkt{font-variant-numeric:tabular-nums;font-weight:600}
.vmline{font-size:12.5px;color:var(--mute)}.vmline b{color:var(--warn)}
button.vmline{all:unset;font-size:12.5px;color:var(--mute);cursor:pointer;text-decoration:underline;text-decoration-color:var(--line);text-underline-offset:3px}
button.vmline:hover,button.vmline:focus-visible{color:var(--text);text-decoration-color:currentColor}
.sheet{position:fixed;inset:0;background:rgba(0,0,0,.45);display:flex;align-items:flex-end;justify-content:center;z-index:20}
.sheet[hidden]{display:none}
.sheet-box{background:var(--panel);color:var(--text);width:min(580px,100%);max-height:86vh;overflow:auto;border-radius:16px 16px 0 0;padding:16px 18px 22px;border:1px solid var(--line)}
@media(min-width:700px){.sheet{align-items:center}.sheet-box{border-radius:16px}}
.sheet-head{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.sheet-head h3{margin:0;font-size:17px;flex:1}
.sheet-head button{all:unset;cursor:pointer;font-size:20px;line-height:1;padding:4px 8px;border-radius:8px;color:var(--mute)}
.sheet-head button:hover{background:var(--line);color:var(--text)}
.vmmsg{padding:12px 0;border-top:1px solid var(--line);display:grid;gap:6px}
.vmmsg:first-child{border-top:0}
.vmmsg .who{display:flex;align-items:center;gap:8px;font-weight:600}
.vmmsg audio{width:100%;height:36px}
.vmmsg .acts{display:flex;justify-content:space-between;gap:10px;font-size:12.5px;color:var(--mute)}
.vmmsg .acts a{color:var(--mute)}
.vmnote{font-size:12px;color:var(--mute);margin-top:10px}
.peer[data-peer]{cursor:pointer}.peer[data-peer]:hover{border-color:color-mix(in srgb,var(--text) 30%,var(--line))}
.peer[data-peer]:focus-visible{outline:2px solid var(--call);outline-offset:2px}
.hhead{display:flex;align-items:center;gap:10px;margin-bottom:8px}.hhead h2{margin:0;flex:1}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
.seg button{all:unset;cursor:pointer;font-size:12.5px;padding:3px 10px;color:var(--mute)}
.seg button.on{background:var(--line);color:var(--text)}
.hrow{display:flex;gap:10px;align-items:flex-start;padding:8px 0;border-top:1px solid var(--line);font-size:13.5px}
.hrow:first-child{border-top:0}
.hdir{flex:none;width:18px;text-align:center;color:var(--mute);font-weight:700}
.hrow.bad .hdir,.hrow.bad .hst{color:var(--bad)}.hrow.vm .hdir,.hrow.vm .hst{color:var(--warn)}
.hrow .grow>div:first-child{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hrow a{color:inherit}
.htime{flex:none;color:var(--mute);font-variant-numeric:tabular-nums;font-size:12.5px;text-align:right}
#hist{max-height:520px;overflow:auto}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12.5px;color:var(--mute);margin:0 0 8px}
.legend span{display:inline-flex;align-items:center;gap:6px}
.legend i{width:10px;height:10px;border-radius:3px;display:inline-block}
#chart,.lchart{position:relative}
.lchart svg{display:block;width:100%;overflow:visible}
.lchart .grid{stroke:var(--line);stroke-width:1}
.lchart .axis{fill:var(--mute);font-size:11px;font-variant-numeric:tabular-nums}
.lchart .xh{stroke:var(--mute);stroke-width:1;stroke-dasharray:3 3}
.lchart .downband{fill:var(--bad);opacity:.16}
#chart svg{display:block;width:100%;overflow:visible}
#chart .grid{stroke:var(--line);stroke-width:1}
#chart .axis{fill:var(--mute);font-size:11px;font-variant-numeric:tabular-nums}
#chart .hit{fill:transparent;cursor:default}
#chart .col.dim{opacity:.35}
.tip{position:absolute;pointer-events:none;background:var(--panel);border:1px solid var(--line);border-radius:8px;
  padding:7px 10px;font-size:12.5px;box-shadow:0 4px 14px rgba(0,0,0,.18);white-space:nowrap;z-index:5}
.tip b{display:block;margin-bottom:3px}
.tip div{display:flex;align-items:center;gap:6px}.tip i{width:8px;height:8px;border-radius:2px;display:inline-block}
.tip .n{margin-left:auto;padding-left:14px;font-variant-numeric:tabular-nums}
table.ct{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
table.ct th,table.ct td{padding:4px 6px;text-align:right;border-top:1px solid var(--line)}
table.ct th:first-child,table.ct td:first-child{text-align:left}
table.ct thead th{color:var(--mute);font-weight:600;border-top:0}
.rap{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;margin-top:12px;padding-top:10px;border-top:1px solid var(--line);font-size:12.5px;color:var(--mute)}
.rap a{color:var(--text)}
.rapmaak{display:inline-flex;gap:6px;align-items:center;margin-left:auto}
.rapmaak select,.rapmaak button{font:inherit;font-size:12.5px;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:3px 8px}
.rapmaak button{cursor:pointer;background:var(--line)}.rapmaak button:disabled{opacity:.6;cursor:progress}
#rapstatus{flex-basis:100%}#rapstatus.err{color:var(--bad)}
.kvh{font-size:11.5px;text-transform:uppercase;letter-spacing:.07em;color:var(--mute);margin:14px 0 4px;font-weight:600}
.kv{display:grid;grid-template-columns:minmax(110px,38%) 1fr;gap:5px 12px;font-size:13.5px}
.kv dt{color:var(--mute)}.kv dd{margin:0;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.kv code{font-size:12.5px}
.row{display:flex;gap:12px;align-items:center;padding:10px 0;border-top:1px solid var(--line)}
.row:first-child{border-top:0;padding-top:2px}
.grow{flex:1;min-width:0}.grow>div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dur{font-variant-numeric:tabular-nums;font-weight:600}
.empty{color:var(--mute);font-size:14px}
.log{list-style:none;margin:0;padding:0;max-height:560px;overflow:auto;font-size:13.5px}
.log li{display:flex;gap:10px;align-items:baseline;padding:6px 0;border-top:1px solid var(--line)}
.log li:first-child{border-top:0}
.log .dot{transform:translateY(-1px)}
.log time{color:var(--mute);font-variant-numeric:tabular-nums;flex:none}
.banner{display:none;border:1px solid var(--bad);background:color-mix(in srgb,var(--bad) 14%,transparent);padding:10px 14px;border-radius:10px}
</style></head><body>
<header>
  <div><h1 id="title">Telefooncentrale</h1><div class="sub" id="sysinfo">—</div></div>
  <div class="pill"><span class="dot pulse" id="cdot"></span><span id="ctext">Verbinden…</span></div>
</header>
<main>
  <div class="banner" id="banner"></div>
  <div class="stats">
    <div class="stat"><b id="s-online">–</b><span>Toestellen online</span></div>
    <div class="stat"><b id="s-calls">–</b><span>Actieve gesprekken</span></div>
    <div class="stat"><b id="s-trunks">–</b><span>Trunks in orde</span></div>
    <div class="stat" id="s-missed-tile" style="display:none"><b id="s-missed">–</b><span>Gemist vandaag</span></div>
    <div class="stat"><b id="s-uptime">–</b><span>Uptime</span></div>
  </div>
  <div class="cols">
    <div class="stack">
      <section id="ivrsec" style="display:none"><h2>Keuzemenu (IVR)</h2><div id="ivr"></div></section>
      <section id="wksec" style="display:none"><h2>Wekoproepen</h2><div id="wk"></div></section>
      <section><h2>Gesprekken</h2><div id="calls"></div></section>
      <section><h2>Toestellen</h2><div class="peers" id="peers"></div></section>
      <section id="regsec"><h2>Trunks / registraties</h2><div id="regs"></div></section>
      <section id="latsec" style="display:none"><div class="hhead"><h2>Latency trunks (ms)</h2>
        <div class="seg" id="latrange"><button data-h="1">1 uur</button><button data-h="6">6 uur</button><button data-h="24" class="on">24 uur</button></div></div>
        <div class="legend" id="latlegend"></div><div id="latchart" class="lchart"></div><div class="vmnote" id="latsum"></div></section>
    </div>
    <div class="stack">
      <section id="chartsec" style="display:none"><div class="hhead"><h2>Gesprekken per dag</h2>
        <div class="seg" id="chartview"><button data-v="chart" class="on">Grafiek</button><button data-v="table">Tabel</button></div></div>
        <div class="legend" id="legend"></div><div id="chart"></div></section>
      <section id="histsec" style="display:none"><div class="hhead"><h2>Belgeschiedenis</h2>
        <div class="seg" id="histfilter"><button data-f="all" class="on">Alle</button><button data-f="missed">Gemist</button></div></div>
        <div id="hist"></div>
        <div class="rap"><span id="rapporten"></span>
          <span class="rapmaak"><select id="rapmaand" aria-label="Maand"></select><button id="rapknop">Overzicht maken</button></span>
          <span id="rapstatus"></span></div></section>
      <section><h2>Gebeurtenissen</h2><ul class="log" id="log"></ul></section>
    </div>
  </div>
</main>
<div class="sheet" id="infodlg" hidden><div class="sheet-box" role="dialog" aria-modal="true" aria-labelledby="infotitle">
  <div class="sheet-head"><h3 id="infotitle">Toestel</h3><button id="infoclose" aria-label="Sluiten">✕</button></div>
  <div id="infobody"></div>
</div></div>
<div class="sheet" id="vmdlg" hidden><div class="sheet-box" role="dialog" aria-modal="true" aria-labelledby="vmtitle">
  <div class="sheet-head"><h3 id="vmtitle">Voicemail</h3><button id="vmclose" aria-label="Sluiten">✕</button></div>
  <div id="vmlist"></div>
  <div class="vmnote">Beluisteren via het dashboard verandert de status niet: berichten blijven ‘nieuw’ tot je ze op het toestel afluistert.</div>
</div></div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pad=n=>String(n).padStart(2,'0');
const fmtDur=s=>{s=Math.max(0,Math.floor(s));const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return(h?h+':'+pad(m):m)+':'+pad(s%60)};
const fmtUp=s=>{if(s==null||isNaN(s))return'–';s=Math.floor(s);const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return d?`${d}d ${h}u`:h?`${h}u ${m}m`:`${m}m`};
const fmtTime=t=>new Date(t*1000).toLocaleTimeString('nl-NL',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
const SVG=b=>`<svg class="dev" viewBox="0 0 44 44" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">${b}</svg>`;
const KEYS='<path d="M20 32h1.5M24 32h1.5M28 32h1.5M32 32h1.5" stroke-width="2.4"/>';
const ICONS={
  video:SVG('<rect x="4" y="13" width="8" height="25" rx="3.5"/><path d="M15 38h25l-2-24H17z"/><rect x="19" y="16.5" width="17" height="11" rx="1.5" fill="currentColor" fill-opacity=".15"/><rect x="24.5" y="7" width="6" height="5" rx="1.5"/><circle cx="27.5" cy="9.5" r=".8" fill="currentColor"/>'+KEYS),
  desk:SVG('<rect x="4" y="11" width="8" height="27" rx="3.5"/><path d="M15 38h25l-2-27H17z"/><rect x="19" y="14.5" width="17" height="10" rx="1.5" fill="currentColor" fill-opacity=".15"/>'+KEYS),
  dect:SVG('<rect x="9" y="4" width="13" height="30" rx="3"/><rect x="11.5" y="8" width="8" height="7" rx="1" fill="currentColor" fill-opacity=".15"/><path d="M12.5 20h1.5M17 20h1.5M12.5 24h1.5M17 24h1.5M12.5 28h1.5M17 28h1.5" stroke-width="2.2"/><path d="M5 40h22l-2-7H7z"/><path d="M30 26c2.5 1.5 2.5 6 0 7.5M34 23c4.5 3 4.5 10.5 0 13.5"/>'),
  handset:SVG('<rect x="13" y="3" width="18" height="38" rx="5"/><path d="M19.5 6.8h5"/><rect x="16" y="10" width="12" height="10" rx="1.2" fill="currentColor" fill-opacity=".15"/><circle cx="22" cy="24.6" r="2"/><path d="M17.3 30h1.2M21.4 30h1.2M25.5 30h1.2M17.3 33.6h1.2M21.4 33.6h1.2M25.5 33.6h1.2M17.3 37.2h1.2M21.4 37.2h1.2M25.5 37.2h1.2" stroke-width="2.2"/>'),
  soft:SVG('<rect x="12" y="4" width="20" height="36" rx="4"/><path d="M19.5 8h5"/><path d="M17.5 23.5c0-3 2-4 2.6-4l1.4 3-1.6 1c.7 1.6 1.7 2.6 3.2 3.2l1-1.6 3 1.4c0 .6-1 2.6-4 2.6-3.6 0-5.6-2-5.6-5.6z" fill="currentColor" fill-opacity=".15"/>'),
  ata:SVG('<rect x="4" y="15" width="36" height="16" rx="3"/><circle cx="10" cy="23" r="1.4" fill="currentColor"/><circle cx="15" cy="23" r="1.4" fill="currentColor"/><rect x="24" y="20" width="5" height="6" rx="1"/><rect x="32" y="20" width="5" height="6" rx="1"/><path d="M26.5 31v4c0 2-1 3-3 3h-6"/>'),
};
const STATE={ok:['ok','Online'],warn:['warn','Vertraagd'],down:['bad','Onbereikbaar'],offline:['','Niet aangemeld']};
let snap=null,recv=0,offset=0,linkUp=false;

function pill(cls,txt,pulse){$('cdot').className='dot '+cls+(pulse?' pulse':'');$('ctext').textContent=txt}

function render(){
  const s=snap,sys=s.system||{};
  $('title').textContent=s.title||'Telefooncentrale';
  document.title=(s.title||'Telefooncentrale')+(sys.name?' · '+sys.name:'');
  $('sysinfo').textContent=[sys.name,sys.version&&'Asterisk '+sys.version].filter(Boolean).join(' · ')||'—';
  if(s.connected){pill('ok','Live',false);$('banner').style.display='none'}
  else{pill('bad','Asterisk offline',true);$('banner').style.display='block';
    $('banner').textContent='Geen verbinding met Asterisk: '+(s.error||'onbekend')+'. Onderstaande gegevens kunnen verouderd zijn.'}

  const peers=s.peers||[],on=peers.filter(p=>p.state==='ok'||p.state==='warn').length;
  $('s-online').textContent=peers.length?`${on}/${peers.length}`:'–';
  $('peers').innerHTML=peers.length?peers.map(p=>{const[d,t]=STATE[p.state]||['',p.status];
    return `<div class="peer ${p.state}${p.in_call?' incall':''}" data-peer="${esc(p.name)}" tabindex="0" title="Details tonen">${ICONS[p.icon]||ICONS.desk}<div class="info">
      <div class="top"><span class="dot ${d}"></span><span>${esc(p.label)}</span>${p.in_call?'<span class="badge">in gesprek</span>':''}${p.vm&&p.vm.new?`<span class="badge vm">✉ ${p.vm.new}</span>`:''}</div>
      <div class="meta">${esc(p.tech)}/${esc(p.name)} · ${esc(t)}${p.latency!=null?' · '+p.latency+' ms':''}</div>
      ${p.ip?`<div class="meta">${esc(p.ip)}</div>`:''}
      ${p.vm?(()=>{const t=`Voicemail: ${p.vm.new?`<b>${p.vm.new} nieuw</b>`:'geen nieuwe'}${p.vm.old?` · ${p.vm.old} oud`:''}`;
        return p.vm.play&&p.mailbox&&(p.vm.new||p.vm.old)?`<button class="vmline" data-mb="${esc(p.mailbox)}" data-label="${esc(p.label)}">${t} ›</button>`:`<div class="vmline">${t}</div>`})():''}${p.wakeup?`<div class="wkline">⏰ Wekker ${esc(p.wakeup.when)}</div>`:''}${p.model?`<div class="model">${esc(p.model)}</div>`:''}${p.via?`<div class="model">via ${esc(p.via.replace(/^Gigaset /,''))}</div>`:''}${p.firmware?`<div class="model">fw ${esc(p.firmware.replace(/(\.0+)+$/,''))}</div>`:''}</div></div>`}).join(''):'<div class="empty">Geen toestellen gevonden</div>';

  const calls=s.calls||[];
  $('s-calls').textContent=calls.length;
  $('calls').innerHTML=calls.length?calls.map(c=>`<div class="row"><span class="dot ${c.kind}"></span>
      <div class="grow"><div><b>${c.parties.map(p=>esc(p.label)).join(' ↔ ')}</b></div>
      <div class="meta">${esc(c.status)}${c.detail?' · '+esc(c.detail):''}</div></div>
      <span class="dur" data-base="${c.duration}">${fmtDur(c.duration)}</span></div>`).join('')
    :'<div class="empty">Geen actieve gesprekken</div>';

  const iv=s.ivr;
  if(iv&&iv.found){$('ivrsec').style.display='';
    const avond=iv.mode==='avond';
    $('ivr').innerHTML=`<div class="row"><span class="dot ${avond?'warn':'ok'}"></span>
        <div class="grow"><div><b>${avond?'Avondmodus':'Volledig menu'}</b></div>
        <div class="meta">${avond?'Alle bellers gaan direct naar de huiskamer':'Bellers kiezen zelf wie ze willen spreken'}${iv.mode_until?` · tot ${esc(iv.mode_until)}`:''}</div></div></div>
      <div class="row"><span class="dot ${iv.kantoor_open?'ok':'bad'}"></span>
        <div class="grow"><div><b>Kantoor ${iv.kantoor_open?'open':'gesloten'}</b></div>
        <div class="meta">${iv.kantoor_open?'Keuze 6 gaat over':'Keuze 6 gaat naar de voicemail'}${iv.kantoor_until?` · ${iv.kantoor_open?'tot':'opent'} ${esc(iv.kantoor_until)}`:''}</div></div></div>
      <div class="row"><span class="dot ${iv.in_menu?'call':'info'}"></span>
        <div class="grow"><div><b>${iv.in_menu?iv.in_menu+(iv.in_menu===1?' beller':' bellers')+' in het menu':'Niemand in het menu'}</b></div></div></div>`;
  }else{$('ivrsec').style.display='none'}

  const wk=s.wakeups;
  if(wk){$('wksec').style.display='';
    $('wk').innerHTML=wk.error?`<div class="empty">${esc(wk.error)}</div>`
      :wk.items.length?wk.items.map(w=>`<div class="row"><span class="dot ${w.active?'call':'ok'}"></span>
        <div class="grow"><div><b>${esc(w.label)}</b></div>
        <div class="meta">${w.active?'Wordt nu gebeld':esc(w.day)}${w.snoozes?` · na snooze ${w.snoozes}`:''}</div></div>
        <span class="wkt">${esc(w.time)}</span></div>`).join('')
      :'<div class="empty">Geen wekoproepen gepland</div>';
  }else{$('wksec').style.display='none'}

  const regs=s.registrations||[];
  $('regsec').style.display=regs.length?'':'none';
  $('s-trunks').textContent=regs.length?`${regs.filter(r=>r.state!=='down').length}/${regs.length}`:'–';
  $('regs').innerHTML=regs.map(r=>`<div class="row"><span class="dot ${r.state==='ok'?'ok':r.state==='warn'?'warn':'bad'}"></span>
      <div class="grow"><div>${esc(r.name)}</div></div><span class="meta">${esc(r.tech)} · ${esc(r.status)}</span></div>`).join('');

  const ev=s.events||[];
  $('log').innerHTML=ev.length?ev.map(e=>`<li><span class="dot ${e.kind}"></span><time>${fmtTime(e.t)}</time><span>${esc(e.text)}</span></li>`).join('')
    :'<li class="empty">Nog geen gebeurtenissen</li>';
  renderChart();renderHist();renderInfo();tick();
}

function tick(){
  if(!snap)return;
  const now=Date.now()/1000,live=snap.connected&&linkUp,el=live?now-recv:0;
  document.querySelectorAll('.dur').forEach(x=>x.textContent=fmtDur(+x.dataset.base+el));
  const st=snap.system&&snap.system.startup;
  $('s-uptime').textContent=st?fmtUp((live?now-offset:snap.server_time)-st):'–';
}

function connect(){
  const es=new EventSource('api/stream');
  es.onopen=()=>{linkUp=true};
  es.onmessage=e=>{snap=JSON.parse(e.data);recv=Date.now()/1000;offset=recv-snap.server_time;linkUp=true;render()};
  es.onerror=()=>{linkUp=false;pill('bad','Dashboard niet bereikbaar',true)};
}
// ---------- voicemail ----------
let vmOpen=null,vmSig='';
const fmtWhen=t=>new Date(t*1000).toLocaleString('nl-NL',{weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
function vmSignature(mb){const p=(snap&&snap.peers||[]).find(x=>x.mailbox===mb);return p&&p.vm?`${p.vm.new}/${p.vm.old}`:''}
async function loadVm(){
  if(!vmOpen)return;
  const mb=vmOpen,list=$('vmlist');
  if([...list.querySelectorAll('audio')].some(a=>!a.paused))return;   // niet verversen tijdens afspelen
  vmSig=vmSignature(mb);
  try{
    const r=await fetch('api/voicemail?mb='+encodeURIComponent(mb),{cache:'no-store'});
    const d=await r.json();
    if(vmOpen!==mb)return;
    if(d.error){list.innerHTML=`<div class="empty">${esc(d.error)}</div>`;return}
    const ms=d.messages||[];
    list.innerHTML=ms.length?ms.map(m=>{
      const src=`api/voicemail/audio?mb=${encodeURIComponent(mb)}&f=${encodeURIComponent(m.folder)}&m=${encodeURIComponent(m.msg)}&v=${m.t}`;
      return `<div class="vmmsg"><div class="who"><span class="dot ${m.folder==='Old'?'info':m.urgent?'bad':'vm'}"></span>${esc(m.who)}</div>
        <div class="meta">${esc(fmtWhen(m.t))} · ${fmtDur(m.duration)} · ${esc(m.urgent&&m.folder!=='Urgent'?'urgent':m.status)}</div>
        ${m.audio?`<audio controls preload="none" src="${src}"></audio><div class="acts"><span></span><a href="${src}&dl=1">Downloaden</a></div>`:'<div class="meta">Geen audiobestand gevonden</div>'}</div>`}).join('')
      :'<div class="empty">Geen berichten</div>';
    list.querySelectorAll('audio').forEach(a=>{
      a.addEventListener('play',()=>list.querySelectorAll('audio').forEach(o=>{if(o!==a)o.pause()}));
      a.addEventListener('error',async()=>{let t='Afspelen mislukt';try{const r=await fetch(a.src);if(!r.ok)t=await r.text()}catch(e){}
        const n=document.createElement('div');n.className='meta';n.style.color='var(--bad)';n.textContent=t;a.replaceWith(n)});
    });
  }catch(e){if(vmOpen===mb)list.innerHTML='<div class="empty">Kon berichten niet laden</div>'}
}
function openVm(mb,label){vmOpen=mb;$('vmtitle').textContent='Voicemail · '+label;$('vmlist').innerHTML='<div class="empty">Laden…</div>';$('vmdlg').hidden=false;loadVm();$('vmclose').focus()}
function closeVm(){vmOpen=null;$('vmdlg').hidden=true;$('vmlist').querySelectorAll('audio').forEach(a=>a.pause());$('vmlist').innerHTML=''}
// ---------- belgeschiedenis ----------
let histFilter='all';
const DIR={in:['↙','Inkomend'],out:['↗','Uitgaand'],intern:['↔','Intern']};
function fmtCallTime(t){const d=new Date(t*1000),n=new Date();
  const sameDay=d.toDateString()===n.toDateString(),y=new Date(n);y.setDate(n.getDate()-1);
  const hm=d.toLocaleTimeString('nl-NL',{hour:'2-digit',minute:'2-digit'});
  return sameDay?hm:d.toDateString()===y.toDateString()?'gisteren '+hm:d.toLocaleDateString('nl-NL',{weekday:'short',day:'numeric',month:'short'})+' '+hm}
// ---------- grafiek: gesprekken per dag ----------
const SERIES=[['answered','Beantwoord','--s1'],['missed','Gemist','--s2'],['out','Uitgaand','--s3']];
let chartView='chart',chartKey='';
const dayLabel=(iso,long)=>{const d=new Date(iso+'T12:00');return d.toLocaleDateString('nl-NL',long?{weekday:'long',day:'numeric',month:'long'}:{weekday:'short',day:'numeric'})};
function renderChart(force){
  const h=snap.history,el=$('chart');
  const daily=h&&!h.error&&h.daily;
  $('chartsec').style.display=daily?'':'none';
  if(!daily)return;
  const key=JSON.stringify(daily)+chartView+el.clientWidth;
  if(key===chartKey&&!force)return;   // niet onnodig opnieuw tekenen (tooltip blijft staan)
  chartKey=key;
  $('legend').innerHTML=SERIES.map(([,n,c])=>`<span><i style="background:var(${c})"></i>${n}</span>`).join('');
  if(chartView==='table'){
    el.innerHTML=`<table class="ct"><thead><tr><th>Dag</th>${SERIES.map(s=>`<th>${s[1]}</th>`).join('')}<th>Totaal</th></tr></thead><tbody>${
      daily.slice().reverse().map(d=>`<tr><td>${esc(dayLabel(d.date))}</td>${SERIES.map(([k])=>`<td>${d[k]}</td>`).join('')}<td>${d.answered+d.missed+d.out}</td></tr>`).join('')}</tbody></table>`;
    return;
  }
  const W=Math.max(260,el.clientWidth),H=170,ml=26,mr=4,mt=8,mb=22,iw=W-ml-mr,ih=H-mt-mb;
  const tot=daily.map(d=>d.answered+d.missed+d.out),max=Math.max(1,...tot);
  const step=max<=4?1:max<=8?2:max<=20?5:max<=40?10:Math.ceil(max/4/10)*10,top=Math.ceil(max/step)*step;
  const y=v=>mt+ih-v/top*ih,bw=iw/daily.length,barW=Math.max(6,Math.min(22,bw*0.62));
  let g='';
  for(let v=0;v<=top;v+=step)g+=`<line class="grid" x1="${ml}" x2="${W-mr}" y1="${y(v)}" y2="${y(v)}"/><text class="axis" x="${ml-6}" y="${y(v)+3.5}" text-anchor="end">${v}</text>`;
  daily.forEach((d,i)=>{
    const cx=ml+bw*i+bw/2,x=cx-barW/2;let acc=0,segs=[];
    SERIES.forEach(([k,,c])=>{if(d[k])segs.push([acc,acc+d[k],c]);acc+=d[k]});
    let col='';
    segs.forEach(([a,b,c],j)=>{
      // 2px oppervlakte-spleet tussen segmenten; alleen het bovenste segment krijgt afgeronde hoeken
      const yb=y(a)-(j>0?2:0),yt=y(b),last=j===segs.length-1;
      if(yb-yt<=0.5)return;
      const r=Math.min(4,(yb-yt),barW/2);
      col+=last?`<path d="M${x},${yb}V${yt+r}Q${x},${yt} ${x+r},${yt}H${x+barW-r}Q${x+barW},${yt} ${x+barW},${yt+r}V${yb}Z" fill="var(${c})"/>`
               :`<rect x="${x}" y="${yt}" width="${barW}" height="${yb-yt}" fill="var(${c})"/>`;
    });
    g+=`<g class="col" data-i="${i}">${col}</g>`;
    if(i%2===(daily.length-1)%2)g+=`<text class="axis" x="${cx}" y="${H-6}" text-anchor="middle">${esc(dayLabel(d.date).replace('.',''))}</text>`;
    g+=`<rect class="hit" data-i="${i}" x="${ml+bw*i}" y="${mt}" width="${bw}" height="${ih}"/>`;
  });
  el.innerHTML=`<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="Gesprekken per dag, laatste 14 dagen">${g}</svg><div class="tip" hidden></div>`;
  const tip=el.querySelector('.tip'),cols=el.querySelectorAll('.col');
  el.querySelectorAll('.hit').forEach(r=>{
    const show=()=>{const i=+r.dataset.i,d=daily[i];cols.forEach(c=>c.classList.toggle('dim',+c.dataset.i!==i));
      tip.innerHTML=`<b>${esc(dayLabel(d.date,true))}</b>${SERIES.map(([k,n,c])=>`<div><i style="background:var(${c})"></i>${n}<span class="n">${d[k]}</span></div>`).join('')}<div style="border-top:1px solid var(--line);margin-top:3px;padding-top:3px">Totaal<span class="n">${tot[i]}</span></div>`;
      tip.hidden=false;const bx=ml+bw*i+bw/2,tw=tip.offsetWidth;
      tip.style.left=Math.min(Math.max(0,bx-tw/2),W-tw)+'px';tip.style.top=Math.max(0,y(tot[i])-tip.offsetHeight-8)+'px'};
    const hide=()=>{tip.hidden=true;cols.forEach(c=>c.classList.remove('dim'))};
    r.addEventListener('mouseenter',show);r.addEventListener('mouseleave',hide);
    r.addEventListener('touchstart',show,{passive:true});
  });
}
$('chartview').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;chartView=b.dataset.v;
  $('chartview').querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b));renderChart(true)});
window.addEventListener('resize',()=>{if(snap)renderChart()});

// ---------- grafiek: latency trunks ----------
let latData=null,latHours=24,latKey='';
async function loadLatency(){
  try{const r=await fetch('api/latency',{cache:'no-store'});latData=await r.json();latKey='';renderLatency()}catch(e){}
}
function renderLatency(){
  const sec=$('latsec'),el=$('latchart');
  const trunks=(latData&&latData.trunks||[]).filter(t=>t.points.length);
  sec.style.display=trunks.length?'':'none';
  if(!trunks.length)return;
  const key=latHours+'|'+el.clientWidth+'|'+(latData.now|0);
  if(key===latKey)return;latKey=key;
  const W=Math.max(260,el.clientWidth),H=180,ml=40,mr=6,mt=10,mb=22,iw=W-ml-mr,ih=H-mt-mb;
  const t1=latData.now,t0=t1-latHours*3600,x=t=>ml+(t-t0)/(t1-t0)*iw;
  // terugbrengen naar ongeveer 1 punt per 2 pixels: gemiddelde en max per bucket, onbereikbaar als een minuut down was
  const bucket=Math.max(60,Math.ceil((t1-t0)/(iw/2)/60)*60);
  const series=trunks.map((tr,si)=>{const m=new Map();
    tr.points.forEach(([t,avg,mx,down])=>{if(t<t0-60)return;const b=Math.floor(t/bucket)*bucket;
      const e=m.get(b)||{t:b,sum:0,n:0,max:null,down:0};if(avg!=null){e.sum+=avg;e.n++;e.max=Math.max(e.max??0,mx??avg)}if(down)e.down=1;m.set(b,e)});
    const pts=[...m.values()].sort((a,b)=>a.t-b.t).map(e=>({t:e.t,v:e.n?e.sum/e.n:null,max:e.max,down:e.down}));
    return {label:tr.label,color:`var(--s${si%3+1})`,pts}});
  const all=series.flatMap(s=>s.pts.map(p=>p.v).filter(v=>v!=null));
  const vmax=Math.max(10,...all);
  const step=[5,10,20,25,50,100,200,250,500,1000].find(s=>vmax/s<=4)||Math.ceil(vmax/4/1000)*1000,top=Math.ceil(vmax/step)*step;
  const y=v=>mt+ih-v/top*ih;
  let g='';
  for(let v=0;v<=top;v+=step)g+=`<line class="grid" x1="${ml}" x2="${W-mr}" y1="${y(v)}" y2="${y(v)}"/><text class="axis" x="${ml-6}" y="${y(v)+3.5}" text-anchor="end">${v}</text>`;
  // tijdas
  const tickH=latHours<=1?0.25:latHours<=6?1:4;
  const first=Math.ceil(t0/(tickH*3600))*tickH*3600;
  for(let t=first;t<=t1;t+=tickH*3600){const d=new Date(t*1000);
    g+=`<text class="axis" x="${x(t)}" y="${H-6}" text-anchor="middle">${d.toLocaleTimeString('nl-NL',{hour:'2-digit',minute:'2-digit'})}</text>`}
  // onbereikbaar-banden (per trunk samengevoegd)
  let anyDown=false;
  series.forEach(s=>s.pts.forEach(p=>{if(p.down){anyDown=true;g+=`<rect class="downband" x="${x(p.t)}" y="${mt}" width="${Math.max(1.5,x(p.t+bucket)-x(p.t))}" height="${ih}"/>`}}));
  // lijnen, met onderbrekingen bij ontbrekende metingen
  series.forEach(s=>{let d='',prev=null;
    s.pts.forEach(p=>{if(p.v==null||p.down){prev=null;return}
      const gap=prev&&p.t-prev.t>bucket*2.5;d+=`${!prev||gap?'M':'L'}${x(p.t+bucket/2).toFixed(1)},${y(p.v).toFixed(1)}`;prev=p});
    g+=`<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`});
  g+=`<line class="xh" id="latxh" y1="${mt}" y2="${mt+ih}" visibility="hidden"/>`;
  g+=`<rect id="lathit" x="${ml}" y="${mt}" width="${iw}" height="${ih}" fill="transparent"/>`;
  el.innerHTML=`<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="Latency van de trunks, laatste ${latHours} uur">${g}</svg><div class="tip" hidden></div>`;
  $('latlegend').innerHTML=(series.length>1?series.map(s=>`<span><i style="background:${s.color}"></i>${esc(s.label)}</span>`).join(''):'')+
    (anyDown?`<span><i style="background:var(--bad);opacity:.45"></i>Onbereikbaar</span>`:'');
  // samenvatting per trunk
  $('latsum').innerHTML=series.map(s=>{const vs=s.pts.filter(p=>p.v!=null&&!p.down&&p.t>=t0);
    const avg=vs.length?vs.reduce((a,p)=>a+p.v,0)/vs.length:null,mx=vs.length?Math.max(...vs.map(p=>p.max??p.v)):null;
    const downMin=trunks.find(t=>t.label===s.label).points.filter(p=>p[0]>=t0&&p[3]).length;
    return `${series.length>1?esc(s.label)+': ':''}gemiddeld ${avg!=null?Math.round(avg)+' ms':'–'} · hoogste ${mx!=null?Math.round(mx)+' ms':'–'} · ${downMin?`<b style="color:var(--bad)">${downMin} min onbereikbaar</b>`:'altijd bereikbaar'}`}).join('<br>');
  // crosshair + tooltip
  const tip=el.querySelector('.tip'),xh=el.querySelector('#latxh'),hit=el.querySelector('#lathit'),svg=el.querySelector('svg');
  const move=ev=>{const r=svg.getBoundingClientRect(),cx=((ev.touches?ev.touches[0].clientX:ev.clientX)-r.left)*W/r.width;
    const t=t0+(cx-ml)/iw*(t1-t0),b=Math.floor(t/bucket)*bucket;
    xh.setAttribute('x1',x(b+bucket/2));xh.setAttribute('x2',x(b+bucket/2));xh.setAttribute('visibility','visible');
    const rows=series.map(s=>{const p=s.pts.find(q=>q.t===b);
      const v=!p?'geen meting':p.down?'onbereikbaar':p.v==null?'geen meting':`${Math.round(p.v)} ms${p.max!=null&&p.max>p.v+1?` (max ${Math.round(p.max)})`:''}`;
      return `<div><i style="background:${s.color}"></i>${esc(s.label)}<span class="n">${v}</span></div>`}).join('');
    const d=new Date(b*1000),d2=new Date((b+bucket)*1000),f=o=>o.toLocaleTimeString('nl-NL',{hour:'2-digit',minute:'2-digit'});
    tip.innerHTML=`<b>${bucket>60?f(d)+'–'+f(d2):f(d)}</b>${rows}`;tip.hidden=false;
    const tw=tip.offsetWidth;tip.style.left=Math.min(Math.max(0,x(b)+12),W-tw)+'px';tip.style.top='4px'};
  const leave=()=>{tip.hidden=true;xh.setAttribute('visibility','hidden')};
  hit.addEventListener('mousemove',move);hit.addEventListener('mouseleave',leave);
  hit.addEventListener('touchstart',move,{passive:true});hit.addEventListener('touchmove',move,{passive:true});
}
$('latrange').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;latHours=+b.dataset.h;
  $('latrange').querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b));latKey='';renderLatency()});
window.addEventListener('resize',()=>{latKey='';renderLatency()});
loadLatency();setInterval(loadLatency,60000);
const MAANDEN=['januari','februari','maart','april','mei','juni','juli','augustus','september','oktober','november','december'];
async function loadRapporten(){
  try{const r=await fetch('api/rapporten',{cache:'no-store'});const l=await r.json();
    $('rapporten').innerHTML=l.length?'Maandoverzicht (PDF): '+l.slice(0,6).map(x=>`<a href="rapporten/${encodeURIComponent(x.file)}" target="_blank" rel="noopener">${MAANDEN[x.month-1]} ${x.year}</a>`).join(' · '):'Nog geen maandoverzichten'}catch(e){}
}
(function(){const sel=$('rapmaand'),n=new Date();
  for(let i=0;i<13;i++){const d=new Date(n.getFullYear(),n.getMonth()-i,1),v=`${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}`;
    sel.add(new Option(`${MAANDEN[d.getMonth()]} ${d.getFullYear()}${i===0?' (tot nu)':''}`,v))}
  sel.selectedIndex=1;   // standaard de vorige maand
})();
$('rapknop').addEventListener('click',async()=>{
  const b=$('rapknop'),st=$('rapstatus'),m=$('rapmaand').value,label=$('rapmaand').selectedOptions[0].text;
  b.disabled=true;st.className='';st.textContent=`Overzicht van ${label} wordt gemaakt…`;
  try{const r=await fetch('api/rapporten/maak?maand='+m,{method:'POST',headers:{'X-Dashboard':'1'}});
    const d=await r.json();
    if(!r.ok)throw new Error(d.error||r.statusText);
    st.innerHTML=`Klaar: <a href="rapporten/${encodeURIComponent(d.file)}?v=${Date.now()}" target="_blank" rel="noopener">overzicht ${esc(label)} openen</a>`;
    loadRapporten();
  }catch(e){st.className='err';st.textContent='Maken mislukt: '+e.message}
  finally{b.disabled=false}
});
loadRapporten();setInterval(loadRapporten,3600000);

function renderHist(){
  const h=snap.history;
  $('histsec').style.display=h?'':'none';
  $('s-missed-tile').style.display=h&&!h.error?'':'none';
  if(!h)return;
  $('s-missed').textContent=h.missed_today??0;
  if(h.error){$('hist').innerHTML=`<div class="empty">${esc(h.error)}</div>`;return}
  let cs=h.calls||[];
  if(histFilter==='missed')cs=cs.filter(c=>c.kind==='bad'||c.kind==='vm');
  $('hist').innerHTML=cs.length?cs.map(c=>{const[ic,dt]=DIR[c.dir]||DIR.intern;
    const from=c.number?`<a href="tel:${esc(c.number)}" title="Terugbellen met je mobiel">${esc(c.from)}</a>`:esc(c.from);
    return `<div class="hrow ${c.kind}"><span class="hdir" title="${dt}">${ic}</span><div class="grow">
      <div><b>${from}</b> → ${esc(c.to)}</div>
      <div class="meta"><span class="hst">${esc(c.status)}</span>${c.talk?' · '+fmtDur(c.talk):''}</div></div>
      <span class="htime">${esc(fmtCallTime(c.t))}</span></div>`}).join('')
    :`<div class="empty">${histFilter==='missed'?'Geen gemiste oproepen':'Nog geen gesprekken'}</div>`;
}
$('histfilter').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;histFilter=b.dataset.f;
  $('histfilter').querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b));renderHist()});

// ---------- toesteldetails ----------
let infoOpen=null;
const fmtRel=t=>{if(!t)return'';const d=Math.round(t-Date.now()/1000+offset);const a=Math.abs(d),u=a<90?`${a} s`:a<5400?`${Math.round(a/60)} min`:`${Math.round(a/3600)} u`;return d>=0?`over ${u}`:`${u} geleden`};
const fmtStat=s=>{const t=s.talk>=3600?`${Math.floor(s.talk/3600)}u ${Math.floor(s.talk%3600/60)}m`:fmtDur(s.talk);
  return [`${s.calls} ${s.calls===1?'gesprek':'gesprekken'}`+(s.calls?` · ${t}`:''),s.missed?`${s.missed} gemist`:''].filter(Boolean).join(' · ')};
function kvBlock(title,rows){rows=rows.filter(r=>r[1]!==undefined&&r[1]!==null&&r[1]!=='');
  return rows.length?`<div class="kvh">${title}</div><dl class="kv">${rows.map(([k,v,raw])=>`<dt>${esc(k)}</dt><dd>${raw?v:esc(v)}</dd>`).join('')}</dl>`:''}
function renderInfo(){
  if(!infoOpen||!snap)return;
  const p=(snap.peers||[]).find(x=>x.name===infoOpen);
  if(!p){$('infobody').innerHTML='<div class="empty">Toestel niet meer gevonden</div>';return}
  const d=p.details||{},[,st]=STATE[p.state]||['',p.status];
  $('infotitle').textContent=`${p.label} · ${p.tech}/${p.name}`;
  $('infobody').innerHTML=
    kvBlock('Toestel',[['Model',p.model],['Basisstation',p.via],[p.via?'Firmware basisstation':'Firmware',p.firmware],
      ['MAC-adres',p.mac],['User-Agent',p.useragent?`<code>${esc(p.useragent)}</code>`:'',true]])+
    (p.cdr?kvBlock('Gesprekken',[['Vandaag',fmtStat(p.cdr.today)],['Deze week',fmtStat(p.cdr.week)]]):'')+
    kvBlock('Verbinding',[['Status',st+(p.in_call?' · in gesprek':'')],['Latency',p.latency!=null?p.latency+' ms':d.roundtrip],
      ['Adres',d.address||p.ip],['Contact',d.contact&&d.contact!==(d.address||p.ip)?d.contact:''],['Transport',d.transport],
      ['Registratie verloopt',d.reg_expires?fmtRel(d.reg_expires):''],['Bereikbaarheidscheck',d.qualify],['NAT',d.nat]])+
    kvBlock('Instellingen in Asterisk',[['Caller-ID',d.callerid],['Context',d.context],['Codecs',d.codecs],['DTMF',d.dtmf],
      ['Video',d.video],['Versleuteling (SRTP)',d.encryption],['Direct media',d.directmedia],['Call-limit',d.call_limit],
      ['Voicemailbox',d.mailbox],['Taal',d.language]])+
    (p.details&&p.details.age!=null?`<div class="vmnote">Toestelgegevens ${p.details.age<60?'zojuist':fmtRel(Date.now()/1000-offset-p.details.age)} opgehaald (elke 15 minuten ververst).</div>`
      :'<div class="vmnote">Nog geen toestelgegevens: die worden opgehaald zodra het toestel online is.</div>');
}
function openInfo(name){infoOpen=name;$('infodlg').hidden=false;renderInfo();$('infoclose').focus()}
function closeInfo(){infoOpen=null;$('infodlg').hidden=true}
$('infoclose').addEventListener('click',closeInfo);
$('infodlg').addEventListener('click',e=>{if(e.target.id==='infodlg')closeInfo()});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&infoOpen)closeInfo()});
$('peers').addEventListener('click',e=>{const b=e.target.closest('button.vmline');if(b){openVm(b.dataset.mb,b.dataset.label);return}
  const c=e.target.closest('.peer[data-peer]');if(c)openInfo(c.dataset.peer)});
$('peers').addEventListener('keydown',e=>{if((e.key==='Enter'||e.key===' ')&&e.target.matches('.peer[data-peer]')){e.preventDefault();openInfo(e.target.dataset.peer)}});
$('vmclose').addEventListener('click',closeVm);
$('vmdlg').addEventListener('click',e=>{if(e.target.id==='vmdlg')closeVm()});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&vmOpen)closeVm()});
setInterval(()=>{if(vmOpen&&vmSignature(vmOpen)!==vmSig)loadVm()},2000);

connect();setInterval(tick,1000);
</script></body></html>
"""


# --------------------------------------------------------------------------- #

def load_config(path):
    cfg = configparser.ConfigParser(interpolation=None, strict=False)  # dubbele regels: laatste telt
    cfg.optionxform = str  # toestelnamen hoofdlettergevoelig houden
    cfg.path = os.path.abspath(path)
    if not cfg.read(path, encoding="utf-8"):
        raise SystemExit(f"Configuratiebestand niet gevonden: {path}")
    for sec, key in (("ami", "username"),):
        if not cfg.get(sec, key, fallback=""):
            raise SystemExit(f"[{sec}] {key} ontbreekt in {path}")
    if not (os.environ.get("AMI_SECRET") or cfg.get("ami", "secret", fallback="")):
        raise SystemExit(f"[ami] secret ontbreekt in {path} (of zet AMI_SECRET)")
    return cfg


async def amain(cfg):
    dash = Dashboard(cfg)
    host = cfg.get("web", "listen", fallback="127.0.0.1")
    port = cfg.getint("web", "port", fallback=8099)
    server = await asyncio.start_server(dash.handle_http, host, port)
    log.info("Dashboard op http://%s:%s/%s", host, port, "" if dash.auth else "  (zonder wachtwoord!)")
    async with server:
        tasks = [server.serve_forever(), dash.run_ami()]
        if dash.mqtt:
            tasks.append(dash.mqtt.run())
        await asyncio.gather(*tasks)


def main():
    ap = argparse.ArgumentParser(description="Asterisk PBX status dashboard")
    ap.add_argument("-c", "--config", default="dashboard.ini")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(amain(load_config(args.config)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
