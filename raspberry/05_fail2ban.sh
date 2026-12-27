#!/bin/bash
# ============================================================
#  PLAYING CARD CATALOG — fail2ban: blocca chi sbaglia troppo i tentativi di accesso
#  Legge le righe «[SICUREZZA] … ip=…» che l'app scrive nel registro del servizio.
#  6 errori in 10 minuti da uno stesso indirizzo → bloccato per 1 ora.
#  Per non bloccare mai la tua rete di casa, indicala così:
#      RETE_LOCALE=192.168.1.0/24 bash raspberry/05_fail2ban.sh
# ============================================================
set -e
command -v fail2ban-client >/dev/null || sudo apt-get install -y fail2ban

sudo tee /etc/fail2ban/filter.d/playing-card-catalog.conf >/dev/null << 'FILTRO'
[Definition]
failregex = \[SICUREZZA\] (login_fallito|2fa_errato|cambio_password_negato) ip=<HOST>
ignoreregex =
FILTRO

sudo tee /etc/fail2ban/jail.d/playing-card-catalog.conf >/dev/null << JAIL
[playing-card-catalog]
enabled   = true
backend   = systemd
journalmatch = _SYSTEMD_UNIT=playing-card-catalog.service
filter    = playing-card-catalog
port      = http,https
maxretry  = 6
findtime  = 10m
bantime   = 1h
ignoreip  = 127.0.0.1/8 ::1 ${RETE_LOCALE:-}
JAIL

# prova del filtro su una riga di esempio
echo "Oct 22 22:00:00 raspberrypi python[1]: [SICUREZZA] login_fallito ip=203.0.113.9 utente='prova'" | sudo fail2ban-regex - /etc/fail2ban/filter.d/playing-card-catalog.conf | grep -E "Lines:|matched" || true

# controllo della configurazione PRIMA del riavvio (se c'è un errore non si tocca nulla)
if ! sudo fail2ban-client -t >/dev/null 2>&1; then
  echo "❌ La configurazione di fail2ban ha un errore. Dettaglio:"; sudo fail2ban-client -t 2>&1 | tail -8; exit 1
fi
sudo systemctl restart fail2ban
for i in 1 2 3 4 5 6 7 8 9 10; do sudo fail2ban-client ping >/dev/null 2>&1 && break; sleep 1; done
systemctl is-active --quiet fail2ban || { echo "❌ fail2ban non è partito:"; sudo journalctl -u fail2ban -n 8 --no-pager; exit 1; }
sudo fail2ban-client status playing-card-catalog
echo ""
echo "✅ Attivo. Per vedere i bloccati:  sudo fail2ban-client status playing-card-catalog"
echo "   Per sbloccare un indirizzo:     sudo fail2ban-client set playing-card-catalog unbanip INDIRIZZO"
