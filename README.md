# Asterisk – thuiscentrale

IVR-configuratie (chan_sip) en Nederlandse spraakprompts in één stem via Deepgram Flux TTS.

## Bestanden
- `extensions_ivr.conf` – dialplan: welkom, keuzemenu (Michiel, Berbel, Irven, Maud, kantoor), avondmodus elke dag van 20:00 tot 07:00 alleen huiskamer; kantoor ma–vr 08:30–17:00 en in het weekend bereikbaar.
- `maak_prompts.sh` – genereert alle prompts uit `nl-prompts.txt` als 8 kHz mono WAV in `/var/lib/asterisk/sounds/nl-sanne/` (andere map: `LANGDIR=...`) en maakt `ontbrekend.txt` met standaardprompts die nog geen NL-tekst hebben.
- `musiconhold_radio.conf` – wachtmuziek Radio 10 (live stream via ffmpeg); laden met `#include "musiconhold_radio.conf"` in `musiconhold.conf`.
- `nl-prompts.txt` – teksten, formaat `pad: tekst`.
- `wakeup.py` + `extensions_wakeup.conf` – hotel-wekoproep (zie hieronder).

## Wekoproep
- **\*77**: wektijd instellen met 4 cijfers (bijv. `0730`). Een tijd die al voorbij is, wordt automatisch morgen. Een nieuwe tijd vervangt de oude.
- **\*78**: wekoproep beluisteren en annuleren.
- **Bij de wekoproep**: 1 = 10 minuten snoozen (max. 3×), 2 = wakker. Neemt niemand op, dan volgen nog 2 pogingen met 5 minuten ertussen.

Het script werkt met Asterisk-callfiles waarvan de mtime op de wektijd staat, dus zonder cron. Het vereist alleen Python 3.9+ (stdlib, `zoneinfo`; systeempakket `tzdata`).

```bash
sudo install -o asterisk -g asterisk -m 755 wakeup.py /var/lib/asterisk/agi-bin/
sudo cp extensions_wakeup.conf /etc/asterisk/
```
In `extensions.conf`: `#include extensions_wakeup.conf`. Zet daarnaast `include => wakeup-features` in de context van de interne toestellen. Instellingen (snooze, pogingen, caller-ID, tijdzone) staan bovenin `wakeup.py`. Openstaande wekoproepen staan als `wakeup-SIP_<peer>-*.call` in `/var/spool/asterisk/outgoing/`.

## Gebruik
```bash
echo "jouw-key" > deepgram.key && chmod 600 deepgram.key   # eenmalig, staat in .gitignore
bash maak_prompts.sh
VOICE=flux-bram-nl FORCE=1 bash maak_prompts.sh   # alles opnieuw met andere stem
asterisk -rx "dialplan reload"
```
Zet `language=nl-sanne` in `[general]` van `sip.conf` (en bij PJSIP-endpoints in `pjsip.conf`).

## Statusdashboard
In `dashboard/` staat een live webdashboard (toestellen, gesprekken, trunks, gebeurtenissen) via de Asterisk Manager Interface. Zie `dashboard/README.md`. Je ingevulde `dashboard/dashboard.ini` staat in `.gitignore`.
