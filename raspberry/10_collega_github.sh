#!/bin/bash
# ============================================================
#  PLAYING CARD CATALOG — Collega la cartella dell'app al repository GitHub,
#  così dalla pagina «Sistema» (solo amministratore) si può
#  aggiornare il codice e riavviare il servizio senza terminale.
#
#  Il repository è pubblico: non serve nessun token (premi Invio quando
#  viene chiesto). Se usi una tua copia PRIVATA, indicala con
#  YGO_REPO=utente/repository e crea un token di SOLA LETTURA:
#    GitHub → Settings → Developer settings → Personal access tokens →
#    Fine-grained tokens → Generate new token
#      · Repository access: Only select repositories → la tua copia
#      · Permissions → Repository permissions → Contents: Read-only
#
#  Da eseguire UNA SOLA VOLTA sulla Raspberry:
#      bash raspberry/10_collega_github.sh
#  (il token viene chiesto a video e NON compare nella cronologia dei comandi)
#
#  data/ (collezione, utenti, immagini), .venv e le impostazioni del servizio
#  non sono tracciati da git: «git pull» non li tocca mai.
# ============================================================
set -e
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
REPO="${YGO_REPO:-SeppanG/playing-card-catalog}"
SERVICE="playing-card-catalog"

echo "Cartella app : $APP_DIR"
echo "Repository   : $REPO"
echo ""

command -v git >/dev/null 2>&1 || { echo "Installo git…"; sudo apt-get install -y git >/dev/null; }

TOKEN="$1"
if [ -z "$TOKEN" ]; then
    read -r -s -p "Token GitHub (solo per repository privati, altrimenti premi Invio): " TOKEN
    echo ""
fi

cd "$APP_DIR"
[ -d .git ] || git init -q -b main

# file locali che git deve ignorare (dati, ambiente Python, copie di sicurezza)
mkdir -p .git/info
cat > .git/info/exclude << 'EXC'
data/
.venv/
__pycache__/
*.pyc
_prima_login/
.DS_Store
EXC
git config core.fileMode false

git remote remove origin 2>/dev/null || true
git remote add origin "https://${TOKEN:+$TOKEN@}github.com/${REPO}.git"
chmod 600 .git/config            # l'eventuale token sta qui dentro: solo il tuo utente lo legge

echo "[1/3] Scarico il repository…"
if ! git fetch -q origin main 2>/tmp/ygo_fetch.err; then
    sed -E 's#(https?://)[^@/ ]+@#\1***@#g' /tmp/ygo_fetch.err
    rm -f /tmp/ygo_fetch.err
    echo "❌ Impossibile scaricare 'main'. Controlla: nome del repository ($REPO), connessione e, se è privato, il token."
    exit 1
fi
rm -f /tmp/ygo_fetch.err

echo "[2/3] Allineo il codice al repository (i dati non vengono toccati)…"
git checkout -q -f -B main origin/main
git branch -q --set-upstream-to=origin/main main 2>/dev/null || true

echo "[3/3] Permetto al servizio di aggiornare il codice e di riavviarsi da solo…"
DROP="/etc/systemd/system/$SERVICE.service.d"
sudo mkdir -p "$DROP"
sudo tee "$DROP/aggiornamenti.conf" > /dev/null << CONF
[Service]
ReadWritePaths=$APP_DIR
CONF
sudo systemctl daemon-reload
if systemctl is-active --quiet "$SERVICE"; then
    echo "   Il servizio è acceso: lo riavvio per applicare il permesso."
    sudo systemctl restart "$SERVICE"
fi

echo ""
echo "✅ Collegato. Ultime versioni:"
git log --oneline -3
echo ""
echo "D'ora in poi: quando esce una nuova versione, dal catalogo apri «Sistema» → «Aggiorna codice e riavvia»."
