#!/bin/bash
# ============================================================
#  PLAYING CARD CATALOG — Permessi di gestione del servizio (FACOLTATIVO)
#  Utile solo se vuoi comandare il servizio da un altro programma senza
#  password. Regola sudoers limitata SOLO a start/stop/restart del servizio "playing-card-catalog".
#  Eseguire UNA volta, con l'utente che dovrà comandare il servizio.
# ============================================================
set -e
SERVICE="playing-card-catalog"
UTENTE="$(whoami)"
SYSTEMCTL="$(command -v systemctl)"
FILE="/etc/sudoers.d/playing-card-catalog-gestione"

printf '%s\n' \
"# Generato da raspberry/03_sudoers.sh — non modificare a mano." \
"# Permette SOLO accensione, spegnimento e riavvio del servizio $SERVICE." \
"$UTENTE ALL=(root) NOPASSWD: $SYSTEMCTL start $SERVICE" \
"$UTENTE ALL=(root) NOPASSWD: $SYSTEMCTL stop $SERVICE" \
"$UTENTE ALL=(root) NOPASSWD: $SYSTEMCTL restart $SERVICE" \
| sudo tee "$FILE" > /dev/null
sudo chmod 440 "$FILE"

if sudo visudo -c -f "$FILE" > /dev/null 2>&1; then
  echo "✅ Regola sudoers installata e verificata: $FILE"
else
  echo "❌ Sintassi non valida: rimuovo il file per sicurezza."; sudo rm -f "$FILE"; exit 1
fi
echo "Prova (non deve chiedere password):  sudo -n $SYSTEMCTL restart $SERVICE"
