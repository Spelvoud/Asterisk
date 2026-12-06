# Asterisk status dashboard

Live webdashboard voor je Asterisk-centrale. Het leest de status via de Asterisk Manager Interface (AMI) en laat het volgende zien:

- **Toestellen**: online, niet aangemeld, onbereikbaar of vertraagd, met latency, IP-adres en of het toestel in gesprek is (chan_sip en PJSIP)
- **Actieve gesprekken**: wie met wie belt, met een lopende teller, plus bellers die in het keuzemenu (IVR), de wachtrij of de voicemail zitten
- **Voicemail per toestel**: aantal nieuwe en oude berichten, en een melding in het logboek zodra er een nieuw bericht binnenkomt. Standaard hoort bij toestel `400` de mailbox `400@default`; wijkt dat af, zet het dan onder `[mailboxes]` in de config
- **Toestelmodel met icoon**: automatisch herkend uit de User-Agent (videotoestel zoals de Cisco 8865, bureautoestel, DECT, softphone of adapter). Overschrijven kan per toestel onder `[models]`. DECT-handsets achter een Gigaset-basisstation (N510/N670/N720/N870 IP PRO) melden zich aan met de User-Agent van de basis; het dashboard toont dan het handsetmodel uit `[dect] handset` (bijv. Gigaset S650H PRO) met een handset-icoon en eronder "via N510 IP PRO"
- **Keuzemenu (IVR)**: of het volledige menu of de avondmodus actief is en tot wanneer, of kantoor open is, en hoeveel bellers er nu in het menu zitten. De tijden komen rechtstreeks uit de `[globals]` van `extensions_ivr.conf`, dus het dashboard klopt altijd met de IVR
- **Belgeschiedenis**: de laatste gesprekken uit het CDR-gespreksverslag (MariaDB/MySQL via ODBC): inkomend, uitgaand en intern, wie opnam, gespreksduur, en gemiste oproepen, voicemail en bellers die in het keuzemenu ophingen. Filter op 'Gemist'; een tegel toont het aantal gemiste oproepen van vandaag en bij een toestel zie je hoeveel er vandaag en deze week is gebeld. Inkomende nummers zijn klikbaar om terug te bellen met je mobiel. Zie *Belgeschiedenis instellen* hieronder
- **Gesprekken per dag**: grafiek van de laatste 14 dagen (beantwoord, gemist, uitgaand) uit dezelfde CDR-tabel, met details per dag bij aanwijzen en een tabelweergave
- **Latency trunks**: lijngrafiek van de latency van je trunks over het laatste uur, 6 of 24 uur, met onbereikbare periodes gemarkeerd en per trunk gemiddelde, hoogste waarde en minuten onbereikbaar. Het dashboard meet zelf (per minuut) en bewaart de laatste 24 uur in `/var/lib/asterisk-dashboard/latency.json`, zodat een herstart de geschiedenis niet wist. Werkt voor trunks die onder `trunks =` in de config staan: bij chan_sip met `qualify=yes`, bij PJSIP met `qualify_frequency` (bijv. `60`) op de AOR van de trunk; status en latency komen dan uit `PJSIPShowContacts`
- **Maandoverzicht (PDF)**: per toestel het aantal telefoontjes (inkomend, uitgaand, intern, gemist) en de belminuten, met vergelijking met de vorige maand en een grafiek. Wordt op de 1e van elke maand automatisch gemaakt (en desgewenst gemaild), en kan via de knop *Overzicht maken* onder de belgeschiedenis voor elke maand op verzoek gemaakt worden. Zie *Maandoverzicht instellen*
- **Toesteldetails**: klik op een toestel voor model, firmwareversie en MAC-adres (uit de User-Agent), adres, transport, wanneer de registratie verloopt, NAT-instellingen en de Asterisk-instellingen (codecs, DTMF, context, caller-ID, call-limit, voicemailbox). Bij DECT-handsets is de firmware die van het basisstation. Wordt elke 15 minuten ververst
- **Voicemail beluisteren**: klik bij een toestel op de voicemailregel voor een lijst met berichten (beller, tijdstip, duur, nieuw/beluisterd) die je in de browser afspeelt of downloadt. Leest de berichten rechtstreeks uit `/var/spool/asterisk/voicemail` (alleen lezen: een bericht blijft 'nieuw' tot je het op het toestel afluistert). Berichten in `wav`-formaat spelen direct af; `gsm`, `wav49` (WAV), `ulaw` en `alaw` worden omgezet met `ffmpeg` (of `sox` voor gsm/wav49) als dat geïnstalleerd is. Uitzetten met `playback = no` onder `[voicemail]`
- **Wekoproepen**: alle met *77 geplande wekoproepen met tijd en dag (en of het een snooze is), plus een regel "Wekker morgen 06:30" bij het toestel. Leest de call files van `wakeup.py` in `/var/spool/asterisk/outgoing`; de service draait als gebruiker `asterisk` en mag die dus lezen
- **Cisco-toestellen**: IVR-status als XML-dienst op het scherm van Cisco-toestellen (usecallmanager), met knoppen om de avondmodus handmatig aan of uit te zetten. Zie *Cisco-toestellen* hieronder
- **Trunks en registraties** bij je provider
- **Gebeurtenissen**: aan- en afmelden, wie wie belt, opnemen, ophangen en herladen
- **Uptime**, Asterisk-versie en systeemnaam

Updates gaan direct naar de browser (Server-Sent Events). De pagina werkt ook op je telefoon en volgt licht of donker thema.
Je hebt alleen Python 3.8+ nodig. Er hoeft niets met pip geïnstalleerd te worden.

## 1. AMI-gebruiker aanmaken

In `/etc/asterisk/manager.conf`:

```ini
[general]
enabled = yes
port = 5038
bindaddr = 127.0.0.1        ; alleen lokaal, als het dashboard op dezelfde machine draait

[dashboard]
secret = een-lang-willekeurig-wachtwoord
deny = 0.0.0.0/0.0.0.0
permit = 127.0.0.1/255.255.255.255
read = system,call,reporting
write = system,reporting
```

Laad het daarna opnieuw met `asterisk -rx "manager reload"`.

De rechten zijn bewust beperkt: zonder `originate` en `command` kan het dashboard geen gesprekken opzetten en geen CLI-commando's uitvoeren.
Draait het dashboard op een andere machine? Pas dan `bindaddr` en `permit` aan.

## 2. Installeren

```bash
sudo mkdir -p /opt/asterisk-dashboard
sudo cp asterisk_dashboard.py /opt/asterisk-dashboard/
sudo cp dashboard.ini.example /etc/asterisk-dashboard.ini
sudo chown root:asterisk /etc/asterisk-dashboard.ini && sudo chmod 640 /etc/asterisk-dashboard.ini
sudo nano /etc/asterisk-dashboard.ini     # secret, wachtwoord, namen en trunks invullen
```

Eerst handmatig testen:

```bash
python3 /opt/asterisk-dashboard/asterisk_dashboard.py -c /etc/asterisk-dashboard.ini -v
```

Open daarna `http://<ip-van-je-pbx>:8099/`.

## 3. Als dienst laten draaien

```bash
sudo cp asterisk-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now asterisk-dashboard
journalctl -u asterisk-dashboard -f
```

## Configuratie

| Sectie | Sleutel | Betekenis |
|---|---|---|
| `[ami]` | `host`, `port`, `username`, `secret` | AMI-verbinding (`secret` mag ook via `AMI_SECRET`) |
| `[web]` | `listen`, `port` | Waar het dashboard luistert (standaard poort 8099) |
| `[web]` | `username`, `password` | Basic-auth (wachtwoord mag ook via `DASHBOARD_PASSWORD`) |
| `[web]` | `trunks` | Peers die trunks zijn; die verschijnen in de trunksectie |
| `[web]` | `hide` | Peers die je niet wilt zien |
| `[web]` | `poll_interval` | Seconden tussen volledige verversingen |
| `[names]` | `peer = Naam` | Weergavenamen; de volgorde bepaalt de volgorde op het scherm |

## Endpoints

- `/`: het dashboard
- `/api/status`: de huidige status als JSON (handig voor Home Assistant)
- `/api/stream`: live updates (SSE)
- `/healthz`: geeft `ok` of `asterisk-offline` terug

## Beveiliging

Basic-auth over gewone HTTP is prima binnen je thuisnetwerk.
Wil je het dashboard van buitenaf bereiken? Zet het dan achter een reverse proxy met HTTPS (Caddy of nginx), of gebruik een VPN zoals Tailscale of WireGuard.
Bij nginx moet je `proxy_buffering off;` zetten voor `/api/stream`.

## Belgeschiedenis instellen (CDR in MariaDB/MySQL)

1. Maak een databasegebruiker die alleen mag lezen:
   ```sql
   CREATE USER 'dashboard'@'localhost' IDENTIFIED BY 'een-lang-wachtwoord';
   GRANT SELECT ON asteriskcdrdb.cdr TO 'dashboard'@'localhost';
   ```
   Pas database- en tabelnaam aan als die bij jou anders zijn (zie `/etc/asterisk/cdr_adaptive_odbc.conf` of `cdr_odbc.conf` en `/etc/odbc.ini`).
2. Installeer een MySQL-koppeling voor Python: `apt install python3-pymysql`. Zonder die module gebruikt het dashboard de `mariadb`/`mysql`-client als die geïnstalleerd is.
3. Vul onder `[cdr]` in de config host (of socket), database, tabel, gebruiker en wachtwoord.

Het dashboard leest de kolommen `calldate` (of `start`), `clid`, `src`, `dst`, `channel`, `dstchannel`, `lastapp`, `billsec`, `disposition` en, als ze bestaan, `uniqueid` en `linkedid`. Met `linkedid` in de tabel worden gesprekken via het keuzemenu betrouwbaar samengevoegd. Een getal als `disposition` (cdr_odbc zonder `dispositionstring=yes`) wordt automatisch vertaald.

Voor gemiste oproepen moet in `cdr.conf` onder `[general]` `unanswered = yes` staan.

## Maandoverzicht instellen (PDF)

1. Installeer de PDF-bibliotheek: `apt install python3-reportlab`.
2. Kopieer het script naast het dashboard: `cp dashboard/maandrapport.py /opt/asterisk-dashboard/`.
3. Vul eventueel de sectie `[rapport]` in de config in (titel, eigen logo, mailen). Voor mailen is alleen `mail_to` nodig: zonder `smtp_host` gaat de mail precies zoals de voicemailmails van Asterisk: met het `mailcmd` uit `voicemail.conf` (standaard `/usr/sbin/sendmail -t`) en de `serveremail` als afzender; lukt dat niet, dan via SMTP op localhost:25. Zonder `mail_to` wordt er niet gemaild; de PDF's staan dan alleen in het dashboard (onder de belgeschiedenis) en in `/var/lib/asterisk-dashboard/rapporten`.
4. Zet de maandelijkse timer aan (1e van de maand, 07:00, over de vorige maand):
   ```bash
   cp dashboard/asterisk-maandrapport.service dashboard/asterisk-maandrapport.timer /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now asterisk-maandrapport.timer
   ```
5. Testen, bijvoorbeeld voor november zonder te mailen:
   ```bash
   sudo -u asterisk python3 /opt/asterisk-dashboard/maandrapport.py -c /etc/asterisk-dashboard.ini -m 2026-11 --geen-mail
   ```
   Of met de echte timer-dienst (maakt en mailt de vorige maand): `systemctl start asterisk-maandrapport.service`.

### Persoonlijke overzichten (bijv. voor de kinderen)

Zet onder `[rapport_persoonlijk]` per toestel het e-mailadres van degene die het gebruikt:
```ini
[rapport_persoonlijk]
200 = berbel@example.nl
300 = irven@example.nl, maud@example.nl
402 = michiel@example.nl | Michiel
600 = michiel@example.nl | Michiel
```
Met ` | Aanhef` erachter is het overzicht voor iemand anders dan de gebruiker van het toestel (zoals de huiskamer of het kantoor): de PDF heet dan *Telefoonoverzicht Huiskamer* en de mail begint met *Hoi Michiel*.
Elke maand krijgt die dan een eigen PDF met alleen de cijfers van dat toestel: telefoontjes, belminuten (ook per dag), gemist, vergelijking met vorige maand en met wie het meest gebeld is. Ze gebruiken de SMTP-instellingen van `[rapport]` en worden bewaard in `rapporten/persoonlijk/`. Met `--geen-persoonlijk` sla je ze over, met `--alleen-persoonlijk` mail je alleen de persoonlijke (bijvoorbeeld om ze opnieuw te versturen).

Via de knop *Overzicht maken* in het dashboard maak je op verzoek een overzicht van een van de laatste 13 maanden (ook de lopende maand tot nu toe); dat wordt niet gemaild maar meteen als link getoond.


## Cisco-toestellen: IVR-status op het scherm

Cisco-toestellen met usecallmanager (bijv. 7975 en 8865) kunnen de status van het keuzemenu tonen als XML-dienst, en de IVR ook omzetten:

- **Avond**: zet de avondmodus nu aan (alleen de huiskamer), tot het schema 's ochtends weer omslaat
- **Dag**: zet het volledige menu nu aan, tot de avondmodus volgens het schema weer begint
- **Auto**: terug naar het normale tijdschema

Een handmatige stand loopt dus altijd vanzelf af. Hij staat in AstDB als `IVR/handmatig` (`avond:<epoch>` of `dag:<epoch>`) en wordt gelezen door `extensions_ivr.conf`. Op het dashboard zie je dan "handmatig omgezet", en in het logboek staat welk toestel het deed.

### 1. Dashboard instellen

Zet onder `[cisco]` in `/etc/asterisk-dashboard.ini` de IP-adressen van de toestellen:

```ini
[cisco]
allow = 192.168.1.40, 192.168.1.41
schakelen = yes
```

Toestellen kunnen geen wachtwoord meesturen. Daarom mogen alleen de adressen in `allow` de `/cisco/`-pagina's zonder wachtwoord openen. Geef de toestellen een vast IP-adres (DHCP-reservering). Staat het dashboard achter een reverse proxy, dan ziet het het adres van de proxy: laat de toestellen dan rechtstreeks met poort 8099 praten.

Herlaad daarna de dialplan (`asterisk -rx "dialplan reload"`) en herstart het dashboard.

### 2. Toestellen instellen (SEPMAC.cnf.xml)

```xml
<servicesURL>http://192.168.1.10:8099/cisco/</servicesURL>
```

Druk op de Services-knop (op de 8865: Toepassingen) en kies *Keuzemenu (IVR)*. Wil je de status vanzelf zien als het toestel even niet gebruikt wordt:

```xml
<idleURL>http://192.168.1.10:8099/cisco/ivr</idleURL>
<idleTimeout>60</idleTimeout>
```

De pagina ververst zichzelf elke minuut. Vervang `192.168.1.10` door het adres van je PBX.

### Endpoints

- `/cisco/`: menu met de diensten
- `/cisco/ivr`: IVR-status (`CiscoIPPhoneText`)
- `/cisco/ivr/zet?modus=avond|dag|auto`: omzetten, alleen vanaf adressen in `allow` en met `schakelen = yes`

### Testen zonder toestel

```bash
curl -u michiel:wachtwoord http://localhost:8099/cisco/ivr
asterisk -rx "database show IVR"
asterisk -rx "database del IVR handmatig"     # handmatige stand wissen
```

Het AMI-account heeft hiervoor `write = system` nodig (voor `DBPut`/`DBDel`); dat staat al in het voorbeeld bovenaan.
