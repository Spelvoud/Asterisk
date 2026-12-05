#!/usr/bin/env python3
"""
Maandoverzicht van de telefooncentrale als PDF
----------------------------------------------
Per toestel: aantal telefoontjes (inkomend, uitgaand, intern, gemist) en
belminuten, met vergelijking met de vorige maand. Leest dezelfde CDR-tabel
en dezelfde configuratie als het dashboard.

    python3 maandrapport.py -c /etc/asterisk-dashboard.ini            # vorige maand
    python3 maandrapport.py -c /etc/asterisk-dashboard.ini -m 2026-11 # bepaalde maand
    python3 maandrapport.py -c ... --geen-mail                        # alleen PDF maken

Benodigd: python3-reportlab (apt install python3-reportlab).
"""
import argparse
import asyncio
import logging
import os
import shutil
import smtplib
import socket
import subprocess
import ssl
import sys
from datetime import date, datetime
from email.message import EmailMessage

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asterisk_dashboard as ad  # noqa: E402

log = logging.getLogger("maandrapport")

MAANDEN = ["januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus",
           "september", "oktober", "november", "december"]


def maand_grenzen(jaar, maand):
    begin = date(jaar, maand, 1)
    eind = date(jaar + (maand == 12), maand % 12 + 1, 1)
    return begin, eind


def ts(d):
    return datetime.combine(d, datetime.min.time()).timestamp()


def leeg():
    return {"in": 0, "out": 0, "intern": 0, "missed": 0, "sec": 0, "sec_out": 0}


def tel_per_toestel(dash, calls):
    """Telt per toestel. Een intern gesprek telt bij beide toestellen mee."""
    per = {}
    tot = {"in": 0, "out": 0, "intern": 0, "missed": 0, "sec": 0, "menu": 0}

    def p(name):
        return per.setdefault(name, leeg())

    for c in calls:
        gemist = c["kind"] in ("bad", "vm") and c["dir"] != "out"
        if c["dir"] == "out":
            tot["out"] += 1
            if c["a_peer"]:
                s = p(c["a_peer"])
                s["out"] += 1
                s["sec"] += c["talk"]
                s["sec_out"] += c["talk"]
        elif c["dir"] == "in":
            tot["in"] += 1
            for peer in c["answered_by"]:
                s = p(peer)
                s["in"] += 1
                s["sec"] += c["talk"]
        else:
            tot["intern"] += 1
            if c["a_peer"]:
                s = p(c["a_peer"])
                s["intern"] += 1
                s["sec"] += c["talk"]
            for peer in c["answered_by"]:
                if peer != c["a_peer"]:
                    s = p(peer)
                    s["intern"] += 1
                    s["sec"] += c["talk"]
        if gemist:
            tot["missed"] += 1
            for peer in c["targets"]:
                p(peer)["missed"] += 1
        if c["kind"] == "info":
            tot["menu"] += 1
        tot["sec"] += c["talk"]
    per = {k: v for k, v in per.items() if k and k not in dash.trunks}
    return per, tot


def persoonlijk(dash, calls, peer):
    """Cijfers van één toestel: totalen, belminuten per dag en met wie het meest gebeld is."""
    s = leeg()
    per_dag = {}
    contacten = {}

    def contact(wie, sec):
        c = contacten.setdefault(wie, [0, 0])
        c[0] += 1
        c[1] += sec

    for c in calls:
        dag = datetime.fromtimestamp(c["t"]).day
        betrokken = False
        if c["dir"] == "out" and c["a_peer"] == peer:
            s["out"] += 1
            s["sec"] += c["talk"]
            s["sec_out"] += c["talk"]
            contact(c["to"], c["talk"])
            betrokken = True
        elif c["dir"] == "in" and peer in c["answered_by"]:
            s["in"] += 1
            s["sec"] += c["talk"]
            contact(c["from"], c["talk"])
            betrokken = True
        elif c["dir"] == "intern" and (c["a_peer"] == peer or peer in c["answered_by"]):
            s["intern"] += 1
            s["sec"] += c["talk"]
            contact(c["to"] if c["a_peer"] == peer else c["from"], c["talk"])
            betrokken = True
        if c["kind"] in ("bad", "vm") and c["dir"] != "out" and peer in c["targets"]:
            s["missed"] += 1
        if betrokken:
            d = per_dag.setdefault(dag, [0, 0])
            d[0] += 1
            d[1] += c["talk"]
    top = sorted(contacten.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))[:5]
    return s, per_dag, top


def maak_persoonlijk_pdf(pad, titel, jaar, maand, dash, peer, s, s_vorig, per_dag, top, logo_pad="", eigen=True):
    """eigen=True: 'Jouw telefoonoverzicht' voor de gebruiker van het toestel; anders zakelijk
    ('Telefoonoverzicht Huiskamer') voor iemand die het overzicht van een gedeeld toestel ontvangt."""
    from reportlab.graphics.charts.barcharts import VerticalBarChart
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ink, mute, line, accent = (colors.HexColor(x) for x in ("#1b1f29", "#667085", "#e3e6ec", "#257de0"))
    bad = colors.HexColor("#d64545")
    st = {
        "h1": ParagraphStyle("h1", fontName="Helvetica-Bold", fontSize=20, leading=24, textColor=ink),
        "sub": ParagraphStyle("sub", fontName="Helvetica", fontSize=10, leading=14, textColor=mute),
        "h2": ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=11, leading=14, textColor=ink,
                             spaceBefore=6, spaceAfter=6),
        "small": ParagraphStyle("small", fontName="Helvetica", fontSize=8.5, leading=11.5, textColor=mute),
        "kpi": ParagraphStyle("kpi", fontName="Helvetica-Bold", fontSize=18, leading=21, textColor=ink),
        "kpil": ParagraphStyle("kpil", fontName="Helvetica", fontSize=8.5, leading=11, textColor=mute),
    }
    naam = dash.label(peer)
    maandnaam = f"{MAANDEN[maand - 1]} {jaar}"
    begin, eind = maand_grenzen(jaar, maand)
    dagen = (eind - begin).days
    lopend = eind > date.today()

    beeld = _kop_logo(logo_pad)
    kopje = f"Jouw telefoonoverzicht {maandnaam}" if eigen else f"Telefoonoverzicht {naam}"
    onder = (f"{naam} · toestel {peer} · {titel}" if eigen else f"{maandnaam} · toestel {peer} · {titel}")
    onder += " · lopende maand" if lopend else ""
    kop = Table([[beeld, [Paragraph(kopje, st["h1"]), Spacer(1, 1.5 * mm), Paragraph(onder, st["sub"])]]],
                colWidths=[beeld.width + 5 * mm, None])
    kop.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")] +
                            [(k, (0, 0), (-1, -1), 0) for k in ("LEFTPADDING", "RIGHTPADDING", "TOPPADDING",
                                                                 "BOTTOMPADDING")]))
    story = [kop, Spacer(1, 8 * mm)]

    tel, tel_v = s["in"] + s["out"] + s["intern"], s_vorig["in"] + s_vorig["out"] + s_vorig["intern"]
    m, m_v = minuten(s["sec"]), minuten(s_vorig["sec"])

    def vgl(nu, toen, eenheid):
        if not (nu or toen):
            return "vorige maand ook 0"
        if nu == toen:
            return "net als vorige maand"
        return f"{'meer' if nu > toen else 'minder'} dan vorige maand ({nl_getal(toen)}{' ' + eenheid if eenheid else ''})"
    kpis = [(nl_getal(tel), "telefoontjes", vgl(tel, tel_v, "")),
            (nl_getal(m), "belminuten", vgl(m, m_v, "min")),
            (f"{s['in']} / {s['out']} / {s['intern']}", "inkomend / uitgaand / intern", ""),
            (nl_getal(s["missed"]), "gemist", "")]
    kt = Table([[Paragraph(v, st["kpi"]) for v, _, _ in kpis], [Paragraph(l, st["kpil"]) for _, l, _ in kpis],
                [Paragraph(x, st["kpil"]) for _, _, x in kpis]], colWidths=[42.5 * mm] * 4)
    kt.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, line), ("LINEAFTER", (0, 0), (-2, -1), 0.6, line),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 2), (-1, 2), 8), ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story += [kt, Spacer(1, 8 * mm)]

    # Belminuten per dag (één reeks)
    waarden = [minuten(per_dag.get(d, [0, 0])[1]) for d in range(1, dagen + 1)]
    if any(waarden) or any(per_dag.get(d, [0])[0] for d in range(1, dagen + 1)):
        story.append(Paragraph("Belminuten per dag", st["h2"]))
        dr = Drawing(170 * mm, 52 * mm)
        ch = VerticalBarChart()
        ch.x, ch.y, ch.width, ch.height = 10 * mm, 8 * mm, 158 * mm, 40 * mm
        ch.data = [waarden]
        ch.categoryAxis.categoryNames = [str(d) if d == 1 or d % 5 == 0 else "" for d in range(1, dagen + 1)]
        for ax in (ch.categoryAxis.labels, ch.valueAxis.labels):
            ax.fontName, ax.fontSize, ax.fillColor = "Helvetica", 7.5, mute
        ch.categoryAxis.strokeColor = line
        ch.categoryAxis.tickDown = 0
        ch.valueAxis.valueMin = 0
        top_v = max(waarden) or 1
        stap = next(x for x in (5, 10, 15, 20, 30, 60, 120, 240, 600) if top_v / x <= 4)
        ch.valueAxis.valueMax = -(-top_v // stap) * stap
        ch.valueAxis.valueStep = stap
        ch.valueAxis.strokeColor = None
        ch.valueAxis.visibleGrid = True
        ch.valueAxis.gridStrokeColor = line
        ch.valueAxis.gridStrokeWidth = 0.5
        ch.bars[0].fillColor = accent
        ch.bars[0].strokeColor = None
        ch.barSpacing, ch.groupSpacing = 0, 2.2
        dr.add(ch)
        story += [dr, Spacer(1, 4 * mm)]

    # Met wie het meest
    if top:
        story.append(Paragraph("Met wie je het meest belde" if eigen else "Met wie het meest gebeld is", st["h2"]))
        rows = [["", "Telefoontjes", "Minuten"]] + [[w, n, nl_getal(minuten(sec))] for w, (n, sec) in top]
        t = Table(rows, colWidths=[110 * mm, 30 * mm, 30 * mm], hAlign="LEFT")
        t.setStyle(TableStyle([
            ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5), ("TEXTCOLOR", (0, 0), (-1, 0), mute),
            ("FONT", (0, 1), (-1, -1), "Helvetica", 9.5), ("TEXTCOLOR", (0, 1), (-1, -1), ink),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("LINEBELOW", (0, 0), (-1, 0), 0.8, ink),
            ("LINEBELOW", (0, 1), (-1, -2), 0.4, line),
            ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        story += [t, Spacer(1, 6 * mm)]
    elif not tel:
        story.append(Paragraph("Deze maand is er met dit toestel niet gebeld.", st["sub"]))

    story.append(Paragraph(
        "<b>Belminuten</b>: tijd dat er echt gesproken werd. <b>Gemist</b>: "
        f"{'jouw' if eigen else 'het'} toestel ging over maar er werd "
        "niet opgenomen (ook als de beller daarna naar de voicemail ging). Uitgaand telt alle nummers die "
        f"{'je belde' if eigen else 'vanaf dit toestel gebeld zijn'}, ook als er niet werd opgenomen.", st["small"]))

    _bouw(pad, story, f"Telefoonoverzicht {naam} {maandnaam}", titel, f"{naam} · {maandnaam}")


def _kop_logo(logo_pad):
    from reportlab.lib.units import mm
    beeld = logo(17 * mm)
    if logo_pad:
        try:
            from reportlab.lib.utils import ImageReader
            from reportlab.platypus import Image
            iw, ih = ImageReader(logo_pad).getSize()
            beeld = Image(logo_pad, width=17 * mm * min(2.5, iw / ih), height=17 * mm)
            beeld.width = 17 * mm * min(2.5, iw / ih)
        except Exception as e:
            log.warning("Eigen logo %s niet bruikbaar (%s); standaardlogo gebruikt", logo_pad, e)
    return beeld


def _bouw(pad, story, titel_doc, auteur, voettekst):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate

    def voet(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#667085"))
        canvas.drawString(20 * mm, 12 * mm, voettekst)
        canvas.drawRightString(A4[0] - 20 * mm, 12 * mm, f"Pagina {doc.page}")
        canvas.restoreState()

    tmp = pad + ".tmp"
    doc = SimpleDocTemplate(tmp, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm, topMargin=18 * mm,
                            bottomMargin=20 * mm, title=titel_doc, author=auteur)
    doc.build(story, onFirstPage=voet, onLaterPages=voet)
    os.replace(tmp, pad)


def nl_getal(n):
    return f"{n:,}".replace(",", ".")


def minuten(sec):
    return round(sec / 60)


def _boog(cx, cy, r, a0, a1, breedte, kleur, n=40):
    import math
    from reportlab.graphics.shapes import Path
    p = Path(strokeColor=kleur, strokeWidth=breedte, fillColor=None, strokeLineCap=1, strokeLineJoin=1)
    for i in range(n + 1):
        a = math.radians(a0 + (a1 - a0) * i / n)
        (p.moveTo if i == 0 else p.lineTo)(cx + r * math.cos(a), cy + r * math.sin(a))
    return p


def logo(grootte, kleur="#257de0"):
    """Het logo: een telefoonhoorn met geluidsgolven op een afgerond vlak (vector, dus altijd scherp)."""
    from reportlab.graphics.shapes import Drawing, Rect
    from reportlab.lib import colors
    u = grootte / 16.0
    wit = colors.white
    d = Drawing(grootte, grootte)
    d.add(Rect(0, 0, grootte, grootte, rx=4 * u, ry=4 * u, fillColor=colors.HexColor(kleur), strokeColor=None))
    cx, cy, r = 7.8 * u, 7.5 * u, 4.3 * u
    d.add(_boog(cx, cy, r, 150, 300, 2.3 * u, wit))           # hoorn
    d.add(_boog(cx, cy, r, 138, 166, 3.9 * u, wit, 8))        # oorstuk
    d.add(_boog(cx, cy, r, 284, 312, 3.9 * u, wit, 8))        # spreekstuk
    d.add(_boog(cx + u, cy + u, 2.6 * u, 12, 78, 1.4 * u, wit, 12))   # geluidsgolven
    d.add(_boog(cx + u, cy + u, 5.0 * u, 15, 75, 1.4 * u, wit, 12))
    return d


def maak_pdf(pad, titel, jaar, maand, per, tot, per_vorig, dash, logo_pad=""):
    from reportlab.graphics.charts.barcharts import HorizontalBarChart
    from reportlab.graphics.shapes import Drawing, String
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ink, mute, line, accent = (colors.HexColor(x) for x in ("#1b1f29", "#667085", "#e3e6ec", "#257de0"))
    bad = colors.HexColor("#d64545")
    st = {
        "h1": ParagraphStyle("h1", fontName="Helvetica-Bold", fontSize=20, leading=24, textColor=ink),
        "sub": ParagraphStyle("sub", fontName="Helvetica", fontSize=10, leading=14, textColor=mute),
        "h2": ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=11, leading=14, textColor=ink,
                             spaceBefore=6, spaceAfter=6),
        "small": ParagraphStyle("small", fontName="Helvetica", fontSize=8.5, leading=11.5, textColor=mute),
        "kpi": ParagraphStyle("kpi", fontName="Helvetica-Bold", fontSize=18, leading=21, textColor=ink),
        "kpil": ParagraphStyle("kpil", fontName="Helvetica", fontSize=8.5, leading=11, textColor=mute),
    }
    maandnaam = f"{MAANDEN[maand - 1]} {jaar}"
    begin, eind = maand_grenzen(jaar, maand)
    laatste = (date.fromordinal(eind.toordinal() - 1)).day
    lopend = eind > date.today()
    if lopend:
        laatste = date.today().day

    # Volgorde: zoals onder [names], daarna overige toestellen met gesprekken
    namen = [n for n in dash.names if n not in dash.trunks and n not in dash.hidden]
    namen += sorted((n for n in per if n not in namen), key=lambda n: dash.label(n).lower())

    # Kop: logo links, titel en periode rechts daarvan. Eigen logo (PNG/JPG) via [rapport] logo.
    beeld = _kop_logo(logo_pad)
    kop = Table([[beeld, [Paragraph(f"Telefoonoverzicht {maandnaam}", st["h1"]), Spacer(1, 1.5 * mm),
                          Paragraph(f"{titel} · 1 t/m {laatste} {maandnaam}{' (lopende maand)' if lopend else ''}"
                                    f" · gemaakt op {datetime.now().strftime('%d-%m-%Y %H:%M')}", st["sub"])]]],
                colWidths=[(beeld.width if hasattr(beeld, "width") else 17 * mm) + 5 * mm, None])
    kop.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                             ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0),
                             ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
    story = [kop, Spacer(1, 8 * mm)]

    # Kerncijfers
    totaal = tot["in"] + tot["out"] + tot["intern"]
    kpis = [(nl_getal(totaal), "telefoontjes"),
            (nl_getal(minuten(tot["sec"])), "belminuten"),
            (f"{tot['in']} / {tot['out']} / {tot['intern']}", "inkomend / uitgaand / intern"),
            (nl_getal(tot["missed"]), "gemist")]
    kt = Table([[Paragraph(v, st["kpi"]) for v, _ in kpis], [Paragraph(l, st["kpil"]) for _, l in kpis]],
               colWidths=[42.5 * mm] * 4)
    kt.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, line), ("LINEAFTER", (0, 0), (-2, -1), 0.6, line),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 8), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TEXTCOLOR", (3, 0), (3, 0), bad if tot["missed"] else ink),
    ]))
    story += [kt, Spacer(1, 8 * mm), Paragraph("Per toestel", st["h2"])]

    # Tabel per toestel
    head = ["Toestel", "Inkomend", "Uitgaand", "Intern", "Gemist", "Telefoontjes", "Belminuten", "Vorige maand"]
    rows = [head]
    for n in namen:
        s = per.get(n, leeg())
        v = per_vorig.get(n, leeg())
        tel = s["in"] + s["out"] + s["intern"]
        m, mv = minuten(s["sec"]), minuten(v["sec"])
        verschil = "" if not (m or mv) else (f"{mv} min ({'+' if m - mv >= 0 else '−'}{abs(m - mv)})")
        rows.append([dash.label(n), s["in"], s["out"], s["intern"], s["missed"] or "–", tel,
                     nl_getal(m), verschil])
    rows.append(["Totaal", tot["in"], tot["out"], tot["intern"], tot["missed"] or "–", totaal,
                 nl_getal(minuten(tot["sec"])), ""])
    cw = [38 * mm, 17 * mm, 17 * mm, 15 * mm, 15 * mm, 22 * mm, 20 * mm, 26 * mm]
    t = Table(rows, colWidths=cw, repeatRows=1)
    ts_ = [
        ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5), ("TEXTCOLOR", (0, 0), (-1, 0), mute),
        ("FONT", (0, 1), (-1, -1), "Helvetica", 9.5), ("TEXTCOLOR", (0, 1), (-1, -1), ink),
        ("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 9.5),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, ink), ("LINEABOVE", (0, -1), (-1, -1), 0.8, ink),
        ("LINEBELOW", (0, 1), (-1, -3), 0.4, line),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("TEXTCOLOR", (7, 1), (7, -1), mute), ("FONT", (7, 1), (7, -1), "Helvetica", 8.5),
    ]
    for i, r in enumerate(rows[1:-1], start=1):
        if r[4] != "–":
            ts_.append(("TEXTCOLOR", (4, i), (4, i), bad))
    t.setStyle(TableStyle(ts_))
    story += [t, Spacer(1, 8 * mm)]

    # Grafiek: belminuten per toestel (één reeks, waarden direct bij de staaf)
    data = [(dash.label(n), minuten(per.get(n, leeg())["sec"])) for n in namen]
    if any(v for _, v in data):
        story.append(Paragraph("Belminuten per toestel", st["h2"]))
        bar_h = 16
        h = bar_h * len(data) + 20
        d = Drawing(170 * mm, h)
        ch = HorizontalBarChart()
        ch.x, ch.y = 36 * mm, 8
        ch.width, ch.height = 118 * mm, bar_h * len(data)
        ch.data = [[v for _, v in reversed(data)]]
        ch.categoryAxis.categoryNames = [l for l, _ in reversed(data)]
        ch.categoryAxis.labels.fontName = "Helvetica"
        ch.categoryAxis.labels.fontSize = 8.5
        ch.categoryAxis.labels.fillColor = ink
        ch.categoryAxis.labels.boxAnchor = "e"
        ch.categoryAxis.labels.dx = -4
        ch.categoryAxis.strokeColor = line
        ch.categoryAxis.tickLeft = 0
        vmax = max(v for _, v in data) or 1
        ch.valueAxis.valueMin = 0
        ch.valueAxis.valueMax = vmax * 1.12
        ch.valueAxis.visible = False
        ch.bars[0].fillColor = accent
        ch.bars[0].strokeColor = None
        ch.barWidth = 9
        ch.groupSpacing = bar_h - 9
        ch.barLabelFormat = lambda v: f"{nl_getal(int(v))} min"
        ch.barLabels.fontName = "Helvetica"
        ch.barLabels.fontSize = 8
        ch.barLabels.fillColor = mute
        ch.barLabels.boxAnchor = "w"
        ch.barLabels.dx = 3
        d.add(ch)
        story += [d, Spacer(1, 6 * mm)]

    # Toelichting
    uitleg = ("<b>Inkomend</b>: van buiten, opgenomen op dit toestel. <b>Uitgaand</b>: alle nummers die vanaf dit "
              "toestel naar buiten gebeld zijn, ook als er niet werd opgenomen. <b>Intern</b>: gesprekken tussen "
              "eigen toestellen; die tellen bij beide toestellen mee, maar in het totaal één keer. "
              "<b>Gemist</b>: het toestel ging over maar niemand nam op (inclusief doorgeschakeld naar voicemail); "
              "ging een oproep op meerdere toestellen tegelijk over, dan telt hij bij elk van die toestellen, "
              "maar in het totaal één keer. "
              "<b>Belminuten</b>: tijd dat er daadwerkelijk gesproken werd.")
    if tot["menu"]:
        uitleg += f" Daarnaast hingen {tot['menu']} bellers op in het keuzemenu voordat er een toestel overging."
    story.append(Paragraph(uitleg, st["small"]))

    def voet(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(mute)
        canvas.drawString(20 * mm, 12 * mm, f"Telefoonoverzicht {maandnaam}")
        canvas.drawRightString(A4[0] - 20 * mm, 12 * mm, f"Pagina {doc.page}")
        canvas.restoreState()

    tmp = pad + ".tmp"
    doc = SimpleDocTemplate(tmp, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm, topMargin=18 * mm,
                            bottomMargin=20 * mm, title=f"Telefoonoverzicht {maandnaam}", author=titel)
    doc.build(story, onFirstPage=voet, onLaterPages=voet)
    os.replace(tmp, pad)


def adressen(tekst):
    return [a.strip() for a in (tekst or "").replace(";", ",").split(",") if a.strip()]


def mail_pdf(cfg, pad, jaar, maand, tot):
    """Het totaaloverzicht naar [rapport] mail_to."""
    maandnaam = f"{MAANDEN[maand - 1]} {jaar}"
    tekst = (f"Hierbij het telefoonoverzicht van {maandnaam}.\n\n"
             f"Telefoontjes: {tot['in'] + tot['out'] + tot['intern']} "
             f"(inkomend {tot['in']}, uitgaand {tot['out']}, intern {tot['intern']}, gemist {tot['missed']})\n"
             f"Belminuten: {minuten(tot['sec'])}\n")
    return verstuur(cfg, adressen(cfg.get("rapport", "mail_to", fallback="")),
                    f"Telefoonoverzicht {maandnaam}", tekst, pad)


def asterisk_mailinstellingen(cfg):
    """mailcmd en serveremail uit voicemail.conf: zo mailt Asterisk zelf (voicemail-naar-mail)."""
    import configparser
    pad = cfg.get("rapport", "voicemail_conf", fallback="/etc/asterisk/voicemail.conf")
    vm = configparser.ConfigParser(interpolation=None, strict=False, delimiters=("=",),
                                   inline_comment_prefixes=(";",), comment_prefixes=(";", "#"))
    try:
        with open(pad, encoding="utf-8", errors="replace") as f:
            # voicemail.conf gebruikt ook '=>' en dubbele secties; alleen [general] is nodig
            tekst = f.read().replace("=>", "=")
        vm.read_string(tekst)
        g = vm["general"]
        return (g.get("mailcmd", "").strip() or "/usr/sbin/sendmail -t"), g.get("serveremail", "").strip()
    except (OSError, configparser.Error, KeyError):
        return "/usr/sbin/sendmail -t", ""


def verstuur(cfg, to, onderwerp, tekst, pad):
    """Mailt de PDF. Zonder smtp_host op dezelfde manier als Asterisk-voicemail: met het mailcmd uit
    voicemail.conf (standaard /usr/sbin/sendmail -t) en als afzender de serveremail; lukt dat niet,
    dan via SMTP op localhost:25."""
    import shlex
    g = lambda k, d="": cfg.get("rapport", k, fallback=d).strip()  # noqa: E731
    if not to:
        return False
    host = g("smtp_host")
    mailcmd, serveremail = asterisk_mailinstellingen(cfg)
    afzender = g("mail_from") or g("smtp_user")
    if not afzender:
        adres = serveremail if "@" in serveremail else f"{serveremail or 'asterisk'}@{socket.getfqdn()}"
        afzender = f"Telefooncentrale <{adres}>"
    msg = EmailMessage()
    msg["Subject"] = onderwerp
    msg["From"] = afzender
    msg["To"] = ", ".join(to)
    msg.set_content(tekst)
    with open(pad, "rb") as f:
        msg.add_attachment(f.read(), maintype="application", subtype="pdf", filename=os.path.basename(pad))

    if not host:
        cmd = shlex.split(mailcmd)
        if cmd and (os.path.exists(cmd[0]) or shutil.which(cmd[0])):
            if "-t" not in cmd:
                cmd.append("-t")
            r = subprocess.run(cmd, input=msg.as_bytes(), capture_output=True, timeout=60)
            if r.returncode == 0:
                log.info("Aangeboden aan %s", " ".join(cmd))
                return True
            log.warning("%s gaf fout %d: %s; probeer localhost:25", cmd[0], r.returncode,
                        r.stderr.decode(errors="replace").strip()[:300])
        with smtplib.SMTP("localhost", 25, timeout=15) as s:
            s.send_message(msg)
        log.info("Aangeboden aan de mailserver op localhost:25")
        return True

    port = int(g("smtp_port", "587"))
    mode = g("smtp_tls", "starttls").lower()
    pw = os.environ.get("SMTP_PASSWORD") or g("smtp_password")
    ctx = ssl.create_default_context()
    if mode == "ssl":
        s = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
    else:
        s = smtplib.SMTP(host, port, timeout=30)
        if mode == "starttls":
            s.starttls(context=ctx)
    with s:
        if g("smtp_user"):
            s.login(g("smtp_user"), pw)
        s.send_message(msg)
    return True


async def main_async(args, cfg):
    dash = ad.Dashboard(cfg)
    if args.maand:
        jaar, maand = (int(x) for x in args.maand.split("-"))
    else:
        t = date.today()
        jaar, maand = (t.year - (t.month == 1), (t.month - 2) % 12 + 1)
    begin, eind = maand_grenzen(jaar, maand)
    vb, ve = maand_grenzen(begin.year - (begin.month == 1), (begin.month - 2) % 12 + 1)

    # Iets ruimer ophalen zodat gesprekken rond middernacht compleet zijn; daarna op begintijd filteren
    rows = await dash.cdr_rows_between(ts(vb) - 3600, ts(eind) + 3600)
    calls = dash.group_calls(rows)
    deze = [c for c in calls if ts(begin) <= c["t"] < ts(eind)]
    vorige = [c for c in calls if ts(vb) <= c["t"] < ts(ve)]
    per, tot = tel_per_toestel(dash, deze)
    per_vorig, _ = tel_per_toestel(dash, vorige)

    map_ = args.map or cfg.get("rapport", "map", fallback=os.path.join(dash.state_dir, "rapporten"))
    os.makedirs(map_, exist_ok=True)
    pad = os.path.join(map_, f"telefoonoverzicht-{jaar}-{maand:02d}.pdf")
    titel = cfg.get("rapport", "titel", fallback=dash.title)
    maak_pdf(pad, titel, jaar, maand, per, tot, per_vorig, dash,
             logo_pad=cfg.get("rapport", "logo", fallback="").strip())
    log.info("PDF gemaakt: %s (%d gesprekken)", pad, len(deze))
    fout = 0
    if not args.geen_mail and not args.alleen_persoonlijk:
        try:
            if mail_pdf(cfg, pad, jaar, maand, tot):
                log.info("Verstuurd naar %s", cfg.get("rapport", "mail_to"))
        except (OSError, smtplib.SMTPException) as e:
            log.error("Mailen mislukt: %s", e)
            fout = 2

    # Persoonlijke overzichten: [rapport_persoonlijk] toestel = e-mailadres(sen)
    if args.geen_persoonlijk or not cfg.has_section("rapport_persoonlijk"):
        return fout
    pmap = os.path.join(map_, "persoonlijk")
    os.makedirs(pmap, exist_ok=True)
    for peer, waarde in cfg.items("rapport_persoonlijk"):
        # "adres[, adres]" of "adres[, adres] | Aanhef": met aanhef is het overzicht voor iemand anders dan
        # de gebruiker van het toestel (bijv. Huiskamer of Kantoor naar Michiel)
        adres, _, aanhef = waarde.partition("|")
        peer, to, aanhef = peer.strip(), adressen(adres), aanhef.strip()
        eigen = not aanhef
        s_, per_dag, top = persoonlijk(dash, deze, peer)
        s_v, _, _ = persoonlijk(dash, vorige, peer)
        ppad = os.path.join(pmap, f"telefoonoverzicht-{jaar}-{maand:02d}-{peer}.pdf")
        maak_persoonlijk_pdf(ppad, titel, jaar, maand, dash, peer, s_, s_v, per_dag, top,
                             logo_pad=cfg.get("rapport", "logo", fallback="").strip(), eigen=eigen)
        log.info("Persoonlijk overzicht %s: %s", dash.label(peer), ppad)
        if args.geen_mail or not to:
            continue
        naam = dash.label(peer)
        maandnaam = f"{MAANDEN[maand - 1]} {jaar}"
        tel = s_["in"] + s_["out"] + s_["intern"]
        regel2 = f"Inkomend {s_['in']}, uitgaand {s_['out']}, intern {s_['intern']}, gemist {s_['missed']}.\n"
        if eigen:
            onderwerp = f"Jouw telefoonoverzicht {maandnaam}"
            tekst = (f"Hoi {naam},\n\nHierbij jouw telefoonoverzicht van {maandnaam}.\n\n"
                     f"Je had {tel} telefoontje{'s' if tel != 1 else ''} en belde in totaal "
                     f"{minuten(s_['sec'])} minuten.\n" + regel2)
        else:
            onderwerp = f"Telefoonoverzicht {naam} {maandnaam}"
            tekst = (f"Hoi {aanhef},\n\nHierbij het telefoonoverzicht van {naam} (toestel {peer}) over "
                     f"{maandnaam}.\n\n{tel} telefoontje{'s' if tel != 1 else ''}, samen "
                     f"{minuten(s_['sec'])} belminuten.\n" + regel2)
        try:
            if verstuur(cfg, to, onderwerp, tekst, ppad):
                log.info("Verstuurd naar %s (%s)", ", ".join(to), naam)
        except (OSError, smtplib.SMTPException) as e:
            log.error("Mailen naar %s mislukt: %s", ", ".join(to), e)
            fout = 2
    return fout


def main():
    ap = argparse.ArgumentParser(description="Maandoverzicht telefooncentrale als PDF")
    ap.add_argument("-c", "--config", default="/etc/asterisk-dashboard.ini")
    ap.add_argument("-m", "--maand", help="JJJJ-MM (standaard: vorige maand)")
    ap.add_argument("--map", help="map voor de PDF (standaard [rapport] map)")
    ap.add_argument("--geen-mail", action="store_true", help="alleen de PDF's maken, niet mailen")
    ap.add_argument("--geen-persoonlijk", action="store_true", help="geen persoonlijke overzichten maken")
    ap.add_argument("--alleen-persoonlijk", action="store_true",
                    help="het totaaloverzicht niet mailen (wel maken), alleen de persoonlijke versturen")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = ad.load_config(args.config)
    try:
        sys.exit(asyncio.run(main_async(args, cfg)))
    except ad.CDRError as e:
        log.error("%s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
