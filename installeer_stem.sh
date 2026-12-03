#!/usr/bin/env bash
# Installeert een stempakket uit de nieuwste GitHub-release in Asterisk.
#   bash installeer_stem.sh sanne        # -> /var/lib/asterisk/sounds/nl-sanne
#   bash installeer_stem.sh bram
# Vereist: gh (ingelogd, of GH_TOKEN), tar
set -euo pipefail
stem="${1:?Gebruik: $0 <stem>  (bijv. sanne of bram)}"
repo="${REPO:-Spelvoud/Asterisk}"
sounds="${SOUNDS:-/var/lib/asterisk/sounds}"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
tag="$(gh release list -R "$repo" --limit 50 --json tagName -q '.[].tagName' | grep '^stemmen-' | head -1)"
[ -n "$tag" ] || { echo "Geen stemmen-release gevonden in $repo"; exit 1; }
echo "Release $tag downloaden..."
gh release download "$tag" -R "$repo" -p "asterisk-sounds-nl-$stem.tar.gz" -D "$tmp"
sudo tar -C "$sounds" -xzf "$tmp/asterisk-sounds-nl-$stem.tar.gz"
sudo chown -R asterisk:asterisk "$sounds/nl-$stem" 2>/dev/null || true
echo "Geïnstalleerd in $sounds/nl-$stem ($(find "$sounds/nl-$stem" -name '*.wav' | wc -l) bestanden)"
echo "Gebruik: language=nl-$stem in sip.conf/pjsip.conf, of Set(CHANNEL(language)=nl-$stem)"
