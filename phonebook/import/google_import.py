#!/usr/bin/env python3
"""
Importeert Google Contacts (People API) in de MariaDB-tabel phonebook.contacts.

- Contacten met source='manual' (zoals de interne toestellen) blijven onaangeroerd.
- Google-contacten worden ge-upsert op google_id (resourceName).
- Contacten die uit Google zijn verdwenen (of geen nummer meer hebben) krijgen active=0.
- Het Google-label (contactgroep) wordt de groep op de telefoon.

Eerste keer (koppelen):  python3 google_import.py --auth
Daarna (bv. via cron):   python3 google_import.py
Proef zonder schrijven:  python3 google_import.py --dry-run
"""

import argparse
import configparser
import os
import sys

import pymysql
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

HERE = os.path.dirname(os.path.abspath(__file__))
SCOPES = ["https://www.googleapis.com/auth/contacts.readonly"]
CLIENT_SECRET = os.path.join(HERE, "client_secret.json")
TOKEN_FILE = os.path.join(HERE, "token.json")
CONFIG_FILE = os.path.join(HERE, "import.ini")

# Google phone type -> kolom
PHONE_MAP = {
    "work": "office", "main": "office", "workMobile": "mobile",
    "mobile": "mobile",
    "home": "other", "other": "other",
}


def load_config():
    cp = configparser.ConfigParser()
    if not cp.read(CONFIG_FILE):
        sys.exit(f"Config niet gevonden: {CONFIG_FILE}")
    return cp


def get_credentials(do_auth: bool, port: int) -> Credentials:
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    elif do_auth:
        flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET, SCOPES)
        # Headless server: maak een SSH-tunnel (ssh -L 8765:localhost:8765 server)
        # en open de getoonde URL in je eigen browser.
        creds = flow.run_local_server(host="localhost", port=port, open_browser=False,
                                      authorization_prompt_message="Open deze URL in je browser:\n{url}\n")
    else:
        sys.exit("Geen geldige token. Draai eerst: python3 google_import.py --auth")
    with open(TOKEN_FILE, "w") as fh:
        fh.write(creds.to_json())
    os.chmod(TOKEN_FILE, 0o600)
    return creds


def fetch_groups(svc) -> dict:
    """resourceName -> naam, alleen eigen labels."""
    out = {}
    resp = svc.contactGroups().list(pageSize=1000).execute()
    for g in resp.get("contactGroups", []):
        if g.get("groupType") == "USER_CONTACT_GROUP":
            out[g["resourceName"]] = g.get("formattedName") or g.get("name")
    return out


def fetch_people(svc):
    token = None
    while True:
        resp = svc.people().connections().list(
            resourceName="people/me",
            pageSize=1000,
            pageToken=token,
            personFields="names,phoneNumbers,memberships,organizations",
        ).execute()
        yield from resp.get("connections", [])
        token = resp.get("nextPageToken")
        if not token:
            break


def clean(num: str) -> str:
    return "".join(ch for ch in num if ch.isdigit() or ch in "+*#")


def to_row(person, groups, default_group, only_labels):
    names = person.get("names") or []
    name = names[0].get("displayName") if names else None
    if not name:
        orgs = person.get("organizations") or []
        name = orgs[0].get("name") if orgs else None
    if not name:
        return None

    labels = [groups[m["contactGroupMembership"]["contactGroupResourceName"]]
              for m in person.get("memberships", [])
              if "contactGroupMembership" in m
              and m["contactGroupMembership"].get("contactGroupResourceName") in groups]
    if only_labels and not any(l in only_labels for l in labels):
        return None
    grp = next((l for l in labels if not only_labels or l in only_labels), default_group)

    cols = {"office": None, "mobile": None, "other": None}
    spill = []
    for p in person.get("phoneNumbers", []):
        num = clean(p.get("canonicalForm") or p.get("value") or "")
        if not num:
            continue
        col = PHONE_MAP.get(p.get("type", "other"), "other")
        if cols[col] is None:
            cols[col] = num
        else:
            spill.append(num)
    for num in spill:  # extra nummers in een vrije kolom zetten
        free = next((c for c in ("other", "office", "mobile") if cols[c] is None), None)
        if free:
            cols[free] = num
    if not any(cols.values()):
        return None

    return {
        "google_id": person["resourceName"][:64],
        "name": name[:64],
        "grp": (grp or default_group)[:32],
        **{k: (v[:32] if v else None) for k, v in cols.items()},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--auth", action="store_true", help="Google-account koppelen")
    ap.add_argument("--port", type=int, default=8765, help="Poort voor de OAuth-callback")
    ap.add_argument("--dry-run", action="store_true", help="Niets naar de database schrijven")
    args = ap.parse_args()

    cfg = load_config()
    default_group = cfg.get("import", "default_group", fallback="Gmail")
    only_labels = [l.strip() for l in cfg.get("import", "only_labels", fallback="").split(",") if l.strip()]

    creds = get_credentials(args.auth, args.port)
    svc = build("people", "v1", credentials=creds, cache_discovery=False)
    groups = fetch_groups(svc)

    rows = [r for r in (to_row(p, groups, default_group, only_labels) for p in fetch_people(svc)) if r]
    print(f"{len(rows)} contacten met telefoonnummer gevonden in Google")

    if args.dry_run:
        for r in rows:
            print(f"  [{r['grp']}] {r['name']}: {r['office'] or '-'} / {r['mobile'] or '-'} / {r['other'] or '-'}")
        return

    db = pymysql.connect(
        host=cfg.get("db", "host", fallback="localhost"),
        user=cfg.get("db", "user"),
        password=cfg.get("db", "password"),
        database=cfg.get("db", "database", fallback="phonebook"),
        charset="utf8mb4",
        autocommit=False,
    )
    try:
        with db.cursor() as cur:
            sql = """INSERT INTO contacts (google_id, source, name, grp, office, mobile, other, active)
                     VALUES (%(google_id)s, 'google', %(name)s, %(grp)s, %(office)s, %(mobile)s, %(other)s, 1)
                     ON DUPLICATE KEY UPDATE name=VALUES(name), grp=VALUES(grp), office=VALUES(office),
                         mobile=VALUES(mobile), other=VALUES(other), active=1"""
            cur.executemany(sql, rows)

            seen = [r["google_id"] for r in rows]
            if seen:
                ph = ",".join(["%s"] * len(seen))
                cur.execute(f"UPDATE contacts SET active=0 WHERE source='google' AND active=1 "
                            f"AND google_id NOT IN ({ph})", seen)
            else:
                cur.execute("UPDATE contacts SET active=0 WHERE source='google' AND active=1")
            gone = cur.rowcount
        db.commit()
        print(f"Bijgewerkt: {len(rows)}, gedeactiveerd: {gone}")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
