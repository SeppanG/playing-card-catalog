#!/bin/bash
# ============================================================
#  PLAYING CARD CATALOG — Servizio systemd (accensione/spegnimento)
#  Crea il servizio "playing-card-catalog" in ascolto sulla porta 5051 della rete locale.
#  NON viene avviato al boot: lo accendi/spegni con
#  systemctl. Per avvio automatico: vedi in fondo.
# ============================================================
set -e
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV="$APP_DIR/.venv"
SERVICE="playing-card-catalog"
UTENTE="$(whoami)"
PORTA=5051

[ -x "$VENV/bin/python" ] || { echo "❌ Esegui prima: bash raspberry/01_installa.sh"; exit 1; }
mkdir -p "$APP_DIR/data"

sudo tee "/etc/systemd/system/$SERVICE.service" > /dev/null << UNIT
[Unit]
Description=Playing Card Catalog
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$UTENTE
Group=$UTENTE
WorkingDirectory=$APP_DIR
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=YGO_HOST=0.0.0.0
Environment=PORT=$PORTA
Environment=YGO_DATA=$APP_DIR/data
ExecStart=$VENV/bin/python app.py
Restart=on-failure
RestartSec=5
# Sicurezza: niente nuovi privilegi, sola lettura fuori dalla cartella dati
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$APP_DIR/data
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
echo "✅ Servizio '$SERVICE' creato (spento)."
echo ""
echo "Prova:   sudo systemctl start $SERVICE"
echo "Stato:   systemctl is-active $SERVICE      Log: sudo journalctl -u $SERVICE -n 30"
echo "Ferma:   sudo systemctl stop $SERVICE"
echo "Indirizzo in rete locale: http://$(hostname -I | awk '{print $1}'):$PORTA"
echo ""
echo "(Solo se un giorno vuoi l'avvio automatico al boot:  sudo systemctl enable $SERVICE)"
