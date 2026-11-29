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
import hmac
import json
import logging
import os
import re
import time
from collections import deque
from datetime import datetime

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
        self.mailboxes = {k: v.strip() for k, v in cfg["mailboxes"].items()} if cfg.has_section("mailboxes") else {}
        self.vm_new = {}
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
        return {"tech": "SIP", "name": name, "label": self.label(name), "state": state,
                "status": raw, "latency": lat, "ip": ip, "in_call": ("SIP", name) in busy}

    def _pjsip_ep(self, e, busy):
        name = e.get("ObjectName", "")
        ds = e.get("DeviceState", "")
        state = "offline" if ds in ("Unavailable", "Invalid", "") else "ok"
        in_call = ("PJSIP", name) in busy or ds in ("In use", "Busy", "Ringing", "Ring+Inuse", "On Hold")
        return {"tech": "PJSIP", "name": name, "label": self.label(name), "state": state,
                "status": ds, "latency": None, "ip": "", "in_call": in_call}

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
        try:
            _, ents = await ami.action("PJSIPShowEndpoints")
            peers += [self._pjsip_ep(e, busy) for e in ents if e.get("Event") == "EndpointList"]
        except AMIError:
            pass  # PJSIP niet geladen
        peers = [p for p in peers if p["name"] not in self.hidden]
        trunk_peers = [p for p in peers if p["name"] in self.trunks]
        peers = [p for p in peers if p["name"] not in self.trunks]
        peers.sort(key=lambda p: (self.order.get(p["name"], 10_000), p["label"].lower()))

        vm_total = None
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
                vm_total = 0
                for p in peers:
                    vm = boxes.get(self.mailbox_for(p["name"]))
                    p["vm"] = vm
                    if vm:
                        vm_total += vm["new"]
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

        for p in trunk_peers:
            st = {"ok": "ok", "warn": "warn"}.get(p["state"], "down")
            txt = {"ok": "Bereikbaar", "warn": "Vertraagd", "down": "Onbereikbaar"}.get(p["state"], "Niet aangemeld")
            regs.insert(0, {"name": p["label"], "tech": p["tech"], "state": st,
                            "status": txt + (f" · {p['latency']} ms" if p["latency"] is not None else "")})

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
            "vm_total": vm_total,
            "peers": peers, "registrations": regs, "calls": calls, "events": list(self.events),
        }

    def publish(self, snap):
        self.snapshot = snap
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

    # ---------- HTTP ----------
    async def _send(self, w, code, body, ctype, extra=None):
        reason = {200: "OK", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed"}[code]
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
            method, path = parts[0], parts[1].split("?", 1)[0]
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
            if method != "GET":
                await self._send(writer, 405, b"", "text/plain")
            elif path in ("/", "/index.html"):
                await self._send(writer, 200, INDEX_HTML.encode(), "text/html; charset=utf-8")
            elif path == "/api/status":
                await self._send(writer, 200, json.dumps(self.snapshot or {}, ensure_ascii=False).encode(),
                                 "application/json; charset=utf-8")
            elif path == "/api/stream":
                await self._sse(writer)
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
--ok:#3ecf8e;--warn:#f5b546;--bad:#f26d6d;--off:#5b6273;--call:#6aa8ff}
@media (prefers-color-scheme:light){:root{--bg:#f4f5f8;--panel:#fff;--line:#e3e6ec;--text:#1b1f29;
--mute:#667085;--ok:#12a36a;--warn:#c98400;--bad:#d64545;--off:#a0a7b6;--call:#2f6fdb}}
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
.peers{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px}
.peer{border:1px solid var(--line);border-radius:10px;padding:10px 12px;display:grid;gap:2px}
.peer.incall{border-color:var(--call)}
.peer.offline,.peer.down{opacity:.75}
.top{display:flex;align-items:center;gap:8px;font-weight:600;min-width:0}
.top span:nth-child(2){overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{color:var(--mute);font-size:12.5px;font-variant-numeric:tabular-nums}
.badge{font-size:11px;padding:1px 7px;border-radius:999px;background:color-mix(in srgb,var(--call) 18%,transparent);color:var(--call);margin-left:auto;font-weight:600;white-space:nowrap}
.badge.vm{background:color-mix(in srgb,var(--warn) 22%,transparent);color:var(--warn)}
.badge+.badge{margin-left:4px}
.vmline{font-size:12.5px;color:var(--mute)}.vmline b{color:var(--warn)}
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
    <div class="stat" id="t-vm" style="display:none"><b id="s-vm">–</b><span>Nieuwe voicemail</span></div>
    <div class="stat"><b id="s-uptime">–</b><span>Uptime</span></div>
  </div>
  <div class="cols">
    <div class="stack">
      <section><h2>Gesprekken</h2><div id="calls"></div></section>
      <section><h2>Toestellen</h2><div class="peers" id="peers"></div></section>
      <section id="regsec"><h2>Trunks / registraties</h2><div id="regs"></div></section>
    </div>
    <section><h2>Gebeurtenissen</h2><ul class="log" id="log"></ul></section>
  </div>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pad=n=>String(n).padStart(2,'0');
const fmtDur=s=>{s=Math.max(0,Math.floor(s));const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return(h?h+':'+pad(m):m)+':'+pad(s%60)};
const fmtUp=s=>{if(s==null||isNaN(s))return'–';s=Math.floor(s);const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return d?`${d}d ${h}u`:h?`${h}u ${m}m`:`${m}m`};
const fmtTime=t=>new Date(t*1000).toLocaleTimeString('nl-NL',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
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
    return `<div class="peer ${p.state}${p.in_call?' incall':''}" title="${esc(p.status)}">
      <div class="top"><span class="dot ${d}"></span><span>${esc(p.label)}</span>${p.in_call?'<span class="badge">in gesprek</span>':''}${p.vm&&p.vm.new?`<span class="badge vm">✉ ${p.vm.new}</span>`:''}</div>
      <div class="meta">${esc(p.tech)}/${esc(p.name)} · ${esc(t)}${p.latency!=null?' · '+p.latency+' ms':''}</div>
      ${p.ip?`<div class="meta">${esc(p.ip)}</div>`:''}
      ${p.vm?`<div class="vmline">Voicemail: ${p.vm.new?`<b>${p.vm.new} nieuw</b>`:'geen nieuwe'}${p.vm.old?` · ${p.vm.old} oud`:''}</div>`:''}</div>`}).join(''):'<div class="empty">Geen toestellen gevonden</div>';

  if(s.vm_total!=null){$('t-vm').style.display='';$('s-vm').textContent=s.vm_total}else{$('t-vm').style.display='none'}

  const calls=s.calls||[];
  $('s-calls').textContent=calls.length;
  $('calls').innerHTML=calls.length?calls.map(c=>`<div class="row"><span class="dot ${c.kind}"></span>
      <div class="grow"><div><b>${c.parties.map(p=>esc(p.label)).join(' ↔ ')}</b></div>
      <div class="meta">${esc(c.status)}${c.detail?' · '+esc(c.detail):''}</div></div>
      <span class="dur" data-base="${c.duration}">${fmtDur(c.duration)}</span></div>`).join('')
    :'<div class="empty">Geen actieve gesprekken</div>';

  const regs=s.registrations||[];
  $('regsec').style.display=regs.length?'':'none';
  $('s-trunks').textContent=regs.length?`${regs.filter(r=>r.state!=='down').length}/${regs.length}`:'–';
  $('regs').innerHTML=regs.map(r=>`<div class="row"><span class="dot ${r.state==='ok'?'ok':r.state==='warn'?'warn':'bad'}"></span>
      <div class="grow"><div>${esc(r.name)}</div></div><span class="meta">${esc(r.tech)} · ${esc(r.status)}</span></div>`).join('');

  const ev=s.events||[];
  $('log').innerHTML=ev.length?ev.map(e=>`<li><span class="dot ${e.kind}"></span><time>${fmtTime(e.t)}</time><span>${esc(e.text)}</span></li>`).join('')
    :'<li class="empty">Nog geen gebeurtenissen</li>';
  tick();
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
connect();setInterval(tick,1000);
</script></body></html>
"""


# --------------------------------------------------------------------------- #

def load_config(path):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str  # toestelnamen hoofdlettergevoelig houden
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
        await asyncio.gather(server.serve_forever(), dash.run_ami())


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
