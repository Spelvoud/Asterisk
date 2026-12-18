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

## Telefoonboek
In `phonebook/` staat een XML-telefoonboek uit MariaDB voor de Cisco- en Yealink-toestellen, met een import uit Google Contacts. Zie `phonebook/README.md`. `config.php`, `import.ini` en de Google-sleutels staan in `.gitignore`.

## Stempakketten (Sanne, Bram, ...)
De geluidsbestanden staan niet in de repo zelf, maar als downloadpakket bij een release.

1. Eenmalig: zet je Deepgram-key als secret `DEEPGRAM_API_KEY` (Settings → Secrets and variables → Actions).
2. Actions → **Stempakketten maken** → *Run workflow* (standaard `sanne,bram`). Dat maakt een release met `asterisk-sounds-nl-sanne.tar.gz` en `asterisk-sounds-nl-bram.tar.gz`.
3. Op de server: `bash installeer_stem.sh sanne` (of `bram`). De bestanden komen in `/var/lib/asterisk/sounds/nl-<stem>/`.

Wisselen van stem: zet `language=nl-bram` bij de toestellen en `Set(CHANNEL(language)=nl-bram)` in de IVR.

**Herkomst en licentie:** de stemmen zijn door AI gegenereerd (Deepgram Flux TTS); de teksten zijn grotendeels vertaald uit de Asterisk core/extra sounds en vallen onder CC BY-SA 3.0. Zie [LICENTIE-STEMMEN.md](LICENTIE-STEMMEN.md). Elk pakket bevat dit bestand ook.
