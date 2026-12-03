#!/usr/bin/env bash
# =====================================================================
#  Genereert alle Nederlandse Asterisk-prompts met Deepgram Flux TTS,
#  in één stem, als 8 kHz mono WAV.
#
#  Gebruik:
#    echo "jouw-key" > deepgram.key && chmod 600 deepgram.key   # eenmalig
#    bash maak_prompts.sh                 # alleen ontbrekende bestanden
#    FORCE=1 bash maak_prompts.sh         # alles opnieuw (bv. andere stem)
#    VOICE=flux-bram-nl bash maak_prompts.sh
#
#  Bestanden:
#    nl-prompts.txt   -> "pad: tekst" per regel (naast dit script)
#    ontbrekend.txt   -> wordt aangemaakt: Engelse standaardprompts die
#                        nog geen Nederlandse tekst hebben
#
#  Vereist: curl, ffmpeg, python3
# =====================================================================
set -euo pipefail

VOICE="${VOICE:-flux-sanne-nl}"   # anouk, bram, fleur, irene, luuk, monique, ruben, sanne, yvonne
SOUNDS="${SOUNDS:-/var/lib/asterisk/sounds}"
LANGDIR="${LANGDIR:-nl-sanne}"     # map onder sounds/ = taalcode in Asterisk (language=nl-sanne)
OUTDIR="$SOUNDS/$LANGDIR"
SCRIPTDIR="$(cd "$(dirname "$0")" && pwd)"
PROMPTS="$SCRIPTDIR/nl-prompts.txt"
MISSING="$SCRIPTDIR/ontbrekend.txt"
FORCE="${FORCE:-0}"

# API-key: uit de omgeving, of anders uit deepgram.key naast dit script
# (dat bestand staat in .gitignore en komt dus niet in Git).
KEYFILE="$SCRIPTDIR/deepgram.key"
if [[ -z "${DEEPGRAM_API_KEY:-}" && -f "$KEYFILE" ]]; then
  DEEPGRAM_API_KEY="$(tr -d '[:space:]' < "$KEYFILE")"
fi
: "${DEEPGRAM_API_KEY:?Zet je key in $KEYFILE of exporteer DEEPGRAM_API_KEY}"
[[ -f "$PROMPTS" ]] || { echo "Niet gevonden: $PROMPTS"; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

ok=0; skip=0; fail=0

while IFS= read -r line || [[ -n "$line" ]]; do
  [[ -z "${line// }" || "$line" =~ ^[[:space:]]*# ]] && continue
  naam="${line%%:*}"
  tekst="${line#*:}"
  naam="$(echo "$naam" | xargs)"
  tekst="$(echo "$tekst" | sed 's/^[[:space:]]*//')"
  [[ -z "$naam" || -z "$tekst" ]] && continue
  [[ "$tekst" == "-" ]] && { skip=$((skip+1)); continue; }   # stilte/toon: overslaan

  doel="$OUTDIR/$naam.wav"
  if [[ "$FORCE" != "1" && -f "$doel" ]]; then
    skip=$((skip+1)); continue
  fi
  mkdir -p "$(dirname "$doel")"

  body=$(printf '%s' "$tekst" | python3 -c 'import json,sys; print(json.dumps({"text": sys.stdin.read()}))')
  mp3="$TMP/out.mp3"

  if curl -sS --fail --http1.1 --retry 4 --retry-delay 2 --retry-all-errors --max-time 60 "https://api.deepgram.com/v2/speak?model=${VOICE}" \
       -H "Authorization: Token ${DEEPGRAM_API_KEY}" \
       -H "Content-Type: application/json" \
       -d "$body" --output "$mp3" \
     && ffmpeg -loglevel error -y -i "$mp3" -ar 8000 -ac 1 -acodec pcm_s16le "$doel"; then
    echo "  ok   $naam"
    ok=$((ok+1))
  else
    echo "  FOUT $naam"
    fail=$((fail+1))
  fi
  sleep 0.2
done < "$PROMPTS"

# ---------------------------------------------------------------------
#  Dekkingsrapport: welke Engelse standaardprompts missen nog in het NL?
#  (core-sounds-en.txt / extra-sounds-en.txt worden meegeleverd met de
#   Asterisk-geluidspakketten)
# ---------------------------------------------------------------------
: > "$MISSING"
for lijst in "$SOUNDS/en/core-sounds-en.txt" "$SOUNDS/en/extra-sounds-en.txt" \
             "$SOUNDS/core-sounds-en.txt"    "$SOUNDS/extra-sounds-en.txt"; do
  [[ -f "$lijst" ]] || continue
  while IFS= read -r l; do
    [[ "$l" == *:* ]] || continue
    n="$(echo "${l%%:*}" | xargs)"
    case "$n" in beep|silence/*|tones/*|*-tone*|"") continue;; esac
    if ! grep -q "^${n}:" "$PROMPTS" && [[ ! -f "$OUTDIR/$n.wav" && ! -f "$OUTDIR/$n.gsm" ]]; then
      echo "$l" >> "$MISSING"
    fi
  done < "$lijst"
done
sort -u -o "$MISSING" "$MISSING"

chown -R asterisk:asterisk "$OUTDIR" 2>/dev/null || true

echo
echo "Klaar met stem $VOICE: $ok gemaakt, $skip overgeslagen (bestond al of stilte/toon), $fail fouten."
if [[ -s "$MISSING" ]]; then
  echo "$(wc -l < "$MISSING") standaardprompts hebben nog geen Nederlandse tekst -> $MISSING"
else
  echo "Geen ontbrekende standaardprompts gevonden (of geen core-sounds-en.txt aanwezig)."
fi
