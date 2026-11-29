#!/usr/bin/env python3
"""Hotel-style wake-up calls for Asterisk (AGI, Python 3.9+, stdlib only).

Modes (called from the dialplan, see extensions_wakeup.conf):
  AGI(wakeup.py,set,SIP/${CHANNEL(peername)})      -> *77: set a wake-up time
  AGI(wakeup.py,cancel,SIP/${CHANNEL(peername)})   -> *78: hear / cancel it
  AGI(wakeup.py,call,${WAKEUP_CHAN},${WAKEUP_SNOOZES})
                                                   -> the wake-up call itself

Scheduling works with Asterisk call files: the file is written to the
outgoing spool with its modification time set to the wake-up moment;
Asterisk only places the call once that time has passed.
"""
import datetime
import glob
import os
import re
import signal
import sys
import time
from zoneinfo import ZoneInfo

# ---- settings -------------------------------------------------------------
TZ = ZoneInfo(os.environ.get("WAKEUP_TZ", "Europe/Amsterdam"))
SPOOL = os.environ.get("WAKEUP_SPOOL", "/var/spool/asterisk/outgoing")
STAGING = os.environ.get("WAKEUP_STAGING", "/var/spool/asterisk/tmp")
CALLER_ID = '"Wekdienst" <*77>'
CALL_CONTEXT = "wakeup-call"
SNOOZE_MINUTES = 10
MAX_SNOOZES = 3
MAX_RETRIES = 2        # extra attempts when nobody answers
RETRY_SECONDS = 300    # time between those attempts
RING_SECONDS = 45      # how long the phone rings per attempt
P = "custom/wakeup-"   # prompt prefix (sounds/<lang>/custom/wakeup-*.wav)
GOODBYE = "vm-goodbye"

CHAN_RE = re.compile(r"^(SIP|PJSIP|IAX2)/[A-Za-z0-9_.]+$")


class Hangup(Exception):
    pass


# ---- minimal AGI client -----------------------------------------------------
class AGI:
    def __init__(self):
        self.env = {}
        for line in sys.stdin:
            line = line.strip()
            if not line:
                break
            key, _, value = line.partition(":")
            self.env[key.strip()] = value.strip()

    def cmd(self, command: str) -> str:
        sys.stdout.write(command + "\n")
        sys.stdout.flush()
        while True:
            line = sys.stdin.readline()
            if not line:
                raise Hangup("stdin closed")
            line = line.strip()
            if line.startswith("HANGUP"):
                continue
            break
        if not line.startswith("200"):
            raise Hangup(line)
        m = re.search(r"result=(\S*)", line)
        result = m.group(1) if m else ""
        if result == "-1":
            raise Hangup(line)
        return result

    def answer(self):
        self.cmd("ANSWER")

    def play(self, prompt: str, escape: str = "") -> str:
        """Play a prompt; returns the key pressed during it, or ''."""
        code = int(self.cmd(f'STREAM FILE {prompt} "{escape}"') or 0)
        return chr(code) if code > 0 else ""

    def get_digits(self, prompt: str, timeout_ms: int, max_digits: int) -> str:
        return self.cmd(f"GET DATA {prompt} {timeout_ms} {max_digits}")

    def say_number(self, n: int):
        self.cmd(f'SAY NUMBER {n} ""')

    def wait(self, seconds: float):
        self.cmd(f"EXEC Wait {seconds}")


# ---- call-file helpers ------------------------------------------------------
def file_prefix(chan: str) -> str:
    return "wakeup-" + chan.replace("/", "_") + "-"


def pending(chan: str):
    """Scheduled wake-up files for this phone, earliest first: [(epoch, path)]."""
    items = []
    for path in glob.glob(os.path.join(SPOOL, file_prefix(chan) + "*.call")):
        try:
            items.append((os.stat(path).st_mtime, path))
        except FileNotFoundError:
            pass
    return sorted(items)


def remove_pending(chan: str):
    for _, path in pending(chan):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def schedule(chan: str, when: datetime.datetime, snoozes: int):
    epoch = int(when.timestamp())
    name = f"{file_prefix(chan)}{epoch}-{os.getpid()}.call"
    body = (
        f"Channel: {chan}\n"
        f"CallerID: {CALLER_ID}\n"
        f"MaxRetries: {MAX_RETRIES}\n"
        f"RetryTime: {RETRY_SECONDS}\n"
        f"WaitTime: {RING_SECONDS}\n"
        f"Context: {CALL_CONTEXT}\n"
        "Extension: s\n"
        "Priority: 1\n"
        f"Setvar: WAKEUP_CHAN={chan}\n"
        f"Setvar: WAKEUP_SNOOZES={snoozes}\n"
        "Archive: no\n"
    )
    os.makedirs(STAGING, exist_ok=True)
    tmp = os.path.join(STAGING, name)
    with open(tmp, "w") as f:
        f.write(body)
    os.utime(tmp, (epoch, epoch))
    os.rename(tmp, os.path.join(SPOOL, name))  # atomic: same filesystem


# ---- time helpers -----------------------------------------------------------
def now() -> datetime.datetime:
    return datetime.datetime.now(TZ)


def next_occurrence(hour: int, minute: int) -> datetime.datetime:
    current = now()
    target = datetime.datetime.combine(
        current.date(), datetime.time(hour, minute), tzinfo=TZ)
    if target <= current + datetime.timedelta(minutes=1):
        target += datetime.timedelta(days=1)
    return target


def say_clock(agi: AGI, t: datetime.datetime):
    """'zeven uur dertig' / 'zeven uur'."""
    agi.say_number(t.hour)
    agi.play(P + "hour")
    if t.minute:
        agi.say_number(t.minute)


def say_when(agi: AGI, t: datetime.datetime):
    """'vandaag om zeven uur dertig' / 'morgen om ...'."""
    agi.play(P + ("today" if t.date() == now().date() else "tomorrow"))
    agi.play(P + "at")
    say_clock(agi, t)


# ---- modes ------------------------------------------------------------------
def mode_set(agi: AGI, chan: str):
    agi.answer()
    agi.wait(0.5)
    existing = pending(chan)
    if existing:
        agi.play(P + "existing")
        say_when(agi, datetime.datetime.fromtimestamp(existing[0][0], TZ))
        agi.play(P + "will-replace")

    for _ in range(3):
        digits = agi.get_digits(P + "enter-time", 8000, 4)
        if not re.fullmatch(r"\d{4}", digits or ""):
            agi.play(P + "invalid")
            continue
        hour, minute = int(digits[:2]), int(digits[2:])
        if hour > 23 or minute > 59:
            agi.play(P + "invalid")
            continue

        target = next_occurrence(hour, minute)
        agi.play(P + "you-will-be-woken")
        say_when(agi, target)
        choice = agi.get_digits(P + "confirm", 6000, 1)
        if choice == "1":
            remove_pending(chan)
            schedule(chan, target, snoozes=0)
            agi.play(P + "confirmed")
            agi.play(GOODBYE)
            return
        if choice != "2":
            break

    agi.play(P + "not-set")
    agi.play(GOODBYE)


def mode_cancel(agi: AGI, chan: str):
    agi.answer()
    agi.wait(0.5)
    existing = pending(chan)
    if not existing:
        agi.play(P + "none")
        agi.play(GOODBYE)
        return
    agi.play(P + "existing")
    say_when(agi, datetime.datetime.fromtimestamp(existing[0][0], TZ))
    if agi.get_digits(P + "cancel-confirm", 6000, 1) == "1":
        remove_pending(chan)
        agi.play(P + "cancelled")
    agi.play(GOODBYE)


def mode_call(agi: AGI, chan: str, snoozes: int):
    agi.play(P + "goodmorning")
    agi.play(P + "time-now")
    say_clock(agi, now())

    for _ in range(3):
        if snoozes < MAX_SNOOZES:
            choice = agi.get_digits(P + "menu", 6000, 1)
        else:
            agi.play(P + "no-more-snooze")
            break
        if choice == "1":
            schedule(chan, now() + datetime.timedelta(minutes=SNOOZE_MINUTES),
                     snoozes=snoozes + 1)
            agi.play(P + "snoozed")
            return
        if choice == "2":
            break
        if choice == "":
            continue  # no key pressed: repeat the menu
    agi.play(P + "have-a-nice-day")


def main():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # handle hangup via AGI replies
    args = sys.argv[1:]
    agi = AGI()
    if len(args) < 2 or not CHAN_RE.match(args[1]):
        agi.cmd(f'VERBOSE "wakeup.py: bad arguments {args}" 1')
        return
    mode, chan = args[0], args[1]
    try:
        if mode == "set":
            mode_set(agi, chan)
        elif mode == "cancel":
            mode_cancel(agi, chan)
        elif mode == "call":
            snoozes = int(args[2]) if len(args) > 2 and args[2].isdigit() else 0
            mode_call(agi, chan, snoozes)
        else:
            agi.cmd(f'VERBOSE "wakeup.py: unknown mode {mode}" 1')
    except Hangup:
        pass


if __name__ == "__main__":
    main()
