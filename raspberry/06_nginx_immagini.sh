#!/bin/bash
# ============================================================
#  PLAYING CARD CATALOG — nginx: le immagini delle carte non hanno limite di richieste
#  Una pagina della collezione ne carica centinaia in un attimo: il limite le bloccava (errore 429)
#  e fail2ban, vedendo troppi 429, bloccava l'indirizzo di chi guardava il catalogo.
#  Le immagini richiedono comunque il login nell'app. Il limite resta su login e pagine.
#  Sicuro da rilanciare: se è già applicato non fa nulla; se la prova di nginx fallisce ripristina.
# ============================================================
set -e
CONF=/etc/nginx/sites-available/playing-card-catalog
[ -f "$CONF" ] || { echo "❌ $CONF non trovato"; exit 1; }
if sudo grep -q "location /crops/" "$CONF"; then echo "✅ Già applicato."; exit 0; fi
sudo cp "$CONF" "$CONF.bak"
sudo python3 - "$CONF" << 'PY'
import re, sys
p = sys.argv[1]
s = open(p).read()
m = re.search(r'^([ \t]*)location / \{\n(.*?)^\1\}', s, re.S | re.M)
if not m:
    sys.exit("blocco 'location /' non trovato")
ind, body = m.group(1), m.group(2)
prox = [l for l in body.splitlines() if l.strip().startswith("proxy_")]
blk = (f"{ind}# immagini delle carte: nessun limite di richieste (l'app richiede comunque il login)\n"
       f"{ind}location /crops/ {{\n" + "\n".join(prox) + f"\n{ind}}}\n\n")
open(p, "w").write(s[:m.start()] + blk + s[m.start():])
PY
if sudo nginx -t; then
  sudo systemctl reload nginx
  echo "✅ Applicato. Copia di sicurezza: $CONF.bak"
else
  echo "❌ nginx non accetta la modifica: ripristino."
  sudo cp "$CONF.bak" "$CONF"; sudo nginx -t; exit 1
fi
