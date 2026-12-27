#!/bin/bash
# ============================================================
#  PLAYING CARD CATALOG — Installazione sulla Raspberry
#  Da lanciare nella cartella dell'app:  bash raspberry/01_installa.sh
#  Installa Tesseract (OCR locale), crea l'ambiente Python e le librerie.
# ============================================================
set -e
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR"
echo "Cartella app: $APP_DIR"

echo "── 1/3 Pacchetti di sistema (OCR in italiano e inglese, Python) ──"
sudo apt-get update
sudo apt-get install -y python3-venv python3-dev libffi-dev tesseract-ocr tesseract-ocr-ita tesseract-ocr-eng

echo "── 2/3 Ambiente Python ──"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo "── 3/3 Cartelle dati e permessi ──"
mkdir -p data
chmod 700 data

echo ""
echo "✅ Installato. Versioni:"
tesseract --version | head -1
.venv/bin/python -c "import flask, cv2, argon2, pyotp, waitress; print('librerie Python ok')"
echo ""
echo "Prossimo passo:  bash raspberry/02_servizio.sh"
