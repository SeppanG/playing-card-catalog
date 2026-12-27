#!/bin/bash
# ============================================================
#  PLAYING CARD CATALOG — Accesso da internet (DuckDNS + nginx + HTTPS)
#
#  Uso:  bash raspberry/04_internet.sh NOME_SOTTODOMINIO
#        (es. NOME = mio-catalogo  →  https://mio-catalogo.duckdns.org)
#
#  Prima di lanciarlo:
#   1. crea il sottodominio su https://www.duckdns.org
#   2. aggiungilo all'aggiornamento automatico dell'IP (istruzioni su duckdns.org, scheda «install»)
#   3. le porte 80 e 443 del router devono essere inoltrate alla Raspberry
#
#  Fa: sito nginx con limiti di richieste, pagina «Servizio spento» quando il
#  servizio è fermo, certificato HTTPS (Let's Encrypt), impostazione del servizio
#  dietro proxy. NON tocca gli altri siti nginx.
#  Se è la prima volta che usi certbot su questa Raspberry: EMAIL=tua@email bash ...
# ============================================================
set -e
SUB="$1"
[ -n "$SUB" ] || { echo "Uso: bash raspberry/04_internet.sh NOME_SOTTODOMINIO"; exit 1; }
DOM="$SUB.duckdns.org"
PORTA=5051
SERVICE=playing-card-catalog
CONF=/etc/nginx/sites-available/playing-card-catalog
WEBROOT=/var/www/playing-card-catalog-spento

echo "Dominio: $DOM  →  127.0.0.1:$PORTA"
getent hosts "$DOM" >/dev/null || { echo "❌ $DOM non risolve ancora: controlla DuckDNS (dominio creato e IP aggiornato) e riprova tra qualche minuto."; exit 1; }
command -v nginx >/dev/null || { echo "❌ nginx non installato"; exit 1; }

echo "── 1/5 Pagina «Servizio spento» ──"
sudo mkdir -p "$WEBROOT"
sudo tee "$WEBROOT/servizio-spento.html" >/dev/null << 'HTML'
<!doctype html>
<html lang="it"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Servizio spento</title>
<style>
:root{--bg:#f6f4ef;--ink:#1d1b16;--mut:#6b675c;--acc:#7a3fd1}
@media(prefers-color-scheme:dark){:root{--bg:#17151c;--ink:#eeebf5;--mut:#9a96a8;--acc:#a98bf0}}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:var(--bg);color:var(--ink);font:16px/1.5 -apple-system,system-ui,sans-serif;text-align:center;padding:24px}
h1{margin:.2em 0;font-size:28px;color:var(--acc)}p{color:var(--mut);max-width:28em;margin:.4em auto}.i{font-size:56px}
</style></head><body><main><div class="i">⏻</div><h1>Servizio spento</h1>
<p>Questo servizio è al momento spento e non è raggiungibile.</p><p>Riprova più tardi.</p></main></body></html>
HTML

echo "── 2/5 Sito nginx ──"
PROXY='
        proxy_pass         http://127.0.0.1:'$PORTA';
        proxy_set_header   Host $host;
        proxy_set_header   X-Real-IP $remote_addr;
        proxy_set_header   X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;'
sudo tee "$CONF" >/dev/null << NGINX
# Generato da raspberry/04_internet.sh — Playing Card Catalog
limit_req_zone \$binary_remote_addr zone=ygo_app:10m rate=30r/s;
limit_req_zone \$binary_remote_addr zone=ygo_login:1m rate=1r/s;

server {
    listen 80;
    server_name $DOM;
    server_tokens off;
    client_max_body_size 100m;

    # servizio spento (o in riavvio): pagina semplice invece dell'errore del server
    error_page 502 503 504 =503 /servizio-spento.html;
    location = /servizio-spento.html {
        root $WEBROOT;
        internal;
        add_header Cache-Control "no-store" always;
        add_header Retry-After 300 always;
    }

    # accessi: al massimo 1 al secondo per indirizzo (burst 5)
    location /login {
        limit_req zone=ygo_login burst=5 nodelay;
        limit_req_status 429;$PROXY
    }

    # immagini delle carte: senza limite (ne servono centinaia per pagina; l'app chiede comunque il login)
    location /crops/ {$PROXY
    }

    location / {
        limit_req zone=ygo_app burst=100 nodelay;
        limit_req_status 429;$PROXY
    }
}
NGINX
sudo ln -sf "$CONF" /etc/nginx/sites-enabled/playing-card-catalog
sudo nginx -t
sudo systemctl reload nginx

echo "── 3/5 Servizio dietro proxy ──"
sudo mkdir -p /etc/systemd/system/$SERVICE.service.d
printf '[Service]\nEnvironment=YGO_PROXY=1\n' | sudo tee /etc/systemd/system/$SERVICE.service.d/proxy.conf >/dev/null
sudo systemctl daemon-reload
if systemctl is-active --quiet $SERVICE; then sudo systemctl restart $SERVICE; fi

echo "── 4/5 Certificato HTTPS ──"
sudo apt-get install -y -qq certbot python3-certbot-nginx >/dev/null
if ls /etc/letsencrypt/accounts/*/directory/* >/dev/null 2>&1; then
  MAIL=""
elif [ -n "$EMAIL" ]; then
  MAIL="-m $EMAIL"
else
  echo "❌ Primo uso di certbot: rilancia con  EMAIL=tua@email bash raspberry/04_internet.sh $SUB"; exit 1
fi
sudo certbot --nginx -d "$DOM" --non-interactive --agree-tos $MAIL --redirect

echo "── 5/5 Controllo ──"
sudo nginx -t && sudo systemctl reload nginx
echo ""
echo "✅ Fatto. Indirizzo: https://$DOM"
echo "   Con il servizio spento vedrai «Servizio spento»; acceso, la pagina di accesso."
echo "   Rinnovo del certificato: già automatico."
