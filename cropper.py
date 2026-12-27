"""Ritaglio automatico delle carte da una scansione.

Le carte sono appoggiate a griglia sullo scanner (spesso attaccate tra loro), con
fogli di formato variabile: 3x3 piena, 3x1, 2x1, 8 carte con l'ultima cella vuota...
Metodo: trova l'area occupata (non bianca), deduce quante colonne/righe ci stanno
dal rapporto d'aspetto di una carta (59x86 mm) e scarta le celle vuote.
"""
import cv2
import numpy as np

CARD_RATIO = 59 / 86          # larghezza / altezza di una carta
WHITE = 240                   # sopra questo valore di grigio = sfondo scanner
MAX_COLS, MAX_ROWS = 6, 6


def _load(path):
    try:   # Pillow non stampa gli avvisi "Corrupt JPEG data" tipici delle scansioni
        from PIL import Image
        return cv2.cvtColor(np.array(Image.open(path).convert("RGB")), cv2.COLOR_RGB2BGR)
    except Exception:
        return cv2.imread(str(path))


def _content_bbox(gray):
    mask = (gray < WHITE).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
    cols = np.where(mask.mean(axis=0) > 0.08)[0]
    rows = np.where(mask.mean(axis=1) > 0.08)[0]
    if len(cols) == 0 or len(rows) == 0:
        return None
    return cols[0], rows[0], cols[-1] + 1, rows[-1] + 1


def split_cards(path, empty_frac=0.5, card_w_px=697):
    """Ritorna le carte (BGR) riga per riga. Le celle vuote vengono saltate.
    card_w_px: larghezza di una carta nella scansione (59 mm a 300 dpi = 697 px)."""
    img = _load(path)
    if img is None:
        raise ValueError(f"Immagine non leggibile: {path}")
    H, W = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    bbox = _content_bbox(gray)
    if bbox is None:
        return []
    x0, y0, x1, y1 = (int(v) for v in bbox)
    nc = max(1, min(MAX_COLS, round((x1 - x0) / card_w_px)))
    cw = (x1 - x0) / nc                  # larghezza cella
    ch = cw / CARD_RATIO                 # altezza cella dedotta dal formato carta
    nr = max(1, min(MAX_ROWS, round((y1 - y0) / ch)))
    out = []
    for r in range(nr):
        for c in range(nc):
            xa, xb = int(x0 + c * cw), min(W, int(x0 + (c + 1) * cw))
            ya, yb = int(y0 + r * ch), min(H, int(y0 + (r + 1) * ch))
            if yb - ya < 0.8 * ch:       # cella tagliata dal bordo della scansione
                continue
            g = gray[ya:yb, xa:xb]
            if (g >= WHITE).mean() > empty_frac:   # cella vuota
                continue
            yb2 = min(H, yb + int(0.012 * ch))      # piccolo margine: il passcode sta quasi sul bordo inferiore
            out.append(img[ya:yb2, xa:xb])
    return out
