# Asterisk – thuiscentrale

IVR-configuratie (chan_sip) en Nederlandse spraakprompts in één stem via Deepgram Flux TTS.

## Bestanden
- `extensions_ivr.conf` – dialplan: welkom, keuzemenu (Michiel, Berbel, Irven, Maud, kantoor), avondmodus ma–vr na 20:00 alleen huiskamer, weekend volledig bereikbaar.
- `maak_prompts.sh` – genereert alle prompts uit `nl-prompts.txt` als 8 kHz mono WAV in `/var/lib/asterisk/sounds/nl/` en maakt `ontbrekend.txt` met standaardprompts die nog geen NL-tekst hebben.
- `nl-prompts.txt` – teksten, formaat `pad: tekst`.

## Gebruik
```bash
export DEEPGRAM_API_KEY="..."
bash maak_prompts.sh
VOICE=flux-bram-nl FORCE=1 bash maak_prompts.sh   # alles opnieuw met andere stem
asterisk -rx "dialplan reload"
```
Zet `language=nl` in `[general]` van `sip.conf`.
