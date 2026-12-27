"""Lettura locale (OCR con Tesseract) del passcode, del codice set e dell'edizione di una carta.

Il passcode (8 cifre in basso a sinistra) viene letto molte volte con finestre e
pre-elaborazioni diverse e vince il valore piu' frequente (voto). Eventuali errori
residui di una cifra li corregge ygo.resolve_passcode() confrontando con il database.
"""
import os
os.environ.setdefault("OMP_THREAD_LIMIT", "1")
import collections, itertools, re
import cv2
import pytesseract

WINDOWS = [(0.953, 0.975), (0.950, 0.978), (0.956, 0.982), (0.948, 0.972), (0.958, 0.986)]
XRANGES = [(0.02, 0.30), (0.01, 0.26)]


def available():
    try:
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def _variants(g, scale=4):
    g = cv2.resize(g, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    yield g
    yield cv2.createCLAHE(3.0, (4, 4)).apply(g)
    yield cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 61, 12)
    yield cv2.threshold(cv2.GaussianBlur(g, (5, 5), 0), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]


def _ocr(img, config):
    img = cv2.copyMakeBorder(img, 30, 30, 30, 30, cv2.BORDER_CONSTANT, value=255)
    try:
        return pytesseract.image_to_string(img, config=config).strip()
    except Exception:
        return ""


def read_passcode_band(card):
    """Cerca il passcode in tutta la fascia bassa-sinistra (tollera ritagli spostati in verticale)."""
    h, w = card.shape[:2]
    g0 = cv2.cvtColor(card, cv2.COLOR_BGR2GRAY)
    band = g0[int(h * 0.925):h, 0:int(w * 0.40)]
    votes = collections.Counter()
    for v in _variants(band, 3):
        for psm in (11, 6):
            txt = _ocr(v, f"--psm {psm} -c tessedit_char_whitelist=0123456789")
            for tok in txt.split():
                if len(tok) in (7, 8, 9):
                    votes[tok] += 1
    return votes.most_common(3)


def read_passcode_windows(card, max_reads=40):
    """Ritorna [(cifre, voti), ...] dal piu' votato; lista vuota se non legge nulla."""
    h, w = card.shape[:2]
    g0 = cv2.cvtColor(card, cv2.COLOR_BGR2GRAY)
    votes, n = collections.Counter(), 0
    for (y0, y1), (x0, x1) in itertools.product(WINDOWS, XRANGES):
        zone = g0[int(h * y0):int(h * y1), int(w * x0):int(w * x1)]
        for v in _variants(zone):
            digits = re.sub(r"\D", "", _ocr(v, "--psm 7 -c tessedit_char_whitelist=0123456789"))
            n += 1
            if len(digits) in (7, 8, 9):
                votes[digits] += 1
            top = votes.most_common(2)
            if top and top[0][1] >= 4 and (len(top) == 1 or top[0][1] - top[1][1] >= 2):
                return top   # voto netto: inutile continuare
            if n >= max_reads:
                break
    return votes.most_common(3)


def read_passcode_tail(card):
    """Fascia dal 91-97% fino al bordo inferiore (il numero sta quasi sul bordo), psm 11 con bordo del
    colore medio (il bordo bianco peggiora la lettura). Ritorna [(cifre, voti), ...]."""
    h, w = card.shape[:2]
    g = cv2.cvtColor(card, cv2.COLOR_BGR2GRAY)
    votes = collections.Counter()
    for y in (0.95, 0.96, 0.94, 0.97, 0.93):
        zz = cv2.resize(g[int(h * y):h, 0:int(w * 0.40)], None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
        for blur in (0, 5):
            q = cv2.GaussianBlur(zz, (blur, blur), 0) if blur else zz
            q = cv2.copyMakeBorder(q, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=int(q.mean()))
            try:
                t = pytesseract.image_to_string(q, config="--psm 11 -c tessedit_char_whitelist=0123456789")
            except Exception:
                t = ""
            for tok in t.split():
                if len(tok) in (7, 8, 9):
                    votes[tok] += 1
    return votes.most_common(3)


def read_passcode(card):
    """Prima la fascia in fondo (la piu' affidabile), poi la fascia larga, infine le finestre mirate a voto."""
    t = read_passcode_tail(card)
    if t and t[0][1] >= 2:
        return t
    b = read_passcode_band(card)
    if b and b[0][1] >= 2:
        return b
    w = read_passcode_windows(card)
    return w or t or b


_DIGIT = str.maketrans("OIL|SB", "011158")


def _norm_set(t):
    """Normalizza il codice del set letto: 'SDF-I048' / 'SDF-IT048' / 'SDF1048' -> 'SDF-IT048'.
    Le carte sono italiane: i set vecchi usano 'I' come lingua, i nuovi 'IT'."""
    t = re.sub(r"[^A-Z0-9-]", "", t.upper())
    if "-" in t:
        left, right = t.split("-", 1)
        right = right.replace("-", "")
        if not (3 <= len(left) <= 5) or not (3 <= len(right) <= 5):
            return None
        prefix = left[-4:] if len(left) == 5 else left
        if len(prefix) == 4 and not prefix[-1].isdigit():
            prefix = prefix[:3]
    elif 6 <= len(t) <= 8:
        prefix, right = t[:3], t[3:]
    else:
        return None
    num = right[-3:].translate(_DIGIT)
    lang = right[:-3]
    if not num.isdigit() or lang not in ("I", "1", "IT", "L", "T", "17", "1T", "IL", "II", "LT", ""):
        return None
    if not re.match(r"^[A-Z0-9]{3,4}$", prefix):
        return None
    return f"{prefix}-IT{num}"


def _set_variants(zone, scale=3):
    g = cv2.resize(zone, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    g = cv2.GaussianBlur(g, (5, 5), 0)          # toglie la retinatura dello sfondo
    yield g
    yield cv2.threshold(g, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    yield cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 71, 12)


def _box_top(card):
    """Y (in pixel) del bordo superiore del riquadro della descrizione: la riga arancione piu' alta
    nella zona centrale-bassa della carta. Il codice set sta subito sopra."""
    h, w = card.shape[:2]
    hsv = cv2.cvtColor(card, cv2.COLOR_BGR2HSV)
    m = ((hsv[..., 0] >= 3) & (hsv[..., 0] <= 22) & (hsv[..., 1] > 130) & (hsv[..., 2] > 90) & (hsv[..., 2] < 235))
    prof = m[:, int(w * 0.1):int(w * 0.9)].mean(axis=1)
    for y in range(int(h * 0.68), int(h * 0.86)):
        if prof[y] > 0.5:
            return y
    return None


def _text_rows(g0, top, h, w):
    """Y di partenza di una fascia alta 2.4% h con piu' 'contrasto da testo' attorno al bordo del riquadro."""
    x0, x1 = int(w * 0.72), int(w * 0.95)
    hp = cv2.absdiff(g0, cv2.GaussianBlur(g0, (0, 0), 6)).astype(float)
    prof = hp[:, x0:x1].mean(axis=1)
    k = int(h * 0.024)
    lo, hi = max(0, top - int(h * 0.040)), min(h - k, top + int(h * 0.030))
    if hi <= lo:
        return []
    sc = [(prof[y:y + k].sum() - 0.5 * (prof[max(0, y - 4)] + prof[min(h - 1, y + k + 3)]) * k, y) for y in range(lo, hi)]
    sc.sort(reverse=True)
    out = []
    for _, y in sc:
        if all(abs(y - o) > int(h * 0.004) for o in out):
            out.append(y)
        if len(out) == 5:
            break
    return out


def read_set_code(card, want=3):
    """Codice del set (sotto l'illustrazione, a destra). La posizione verticale cambia da carta a carta:
    si cercano le fasce con piu' contrasto da testo attorno al bordo del riquadro della descrizione e si
    legge in grigio sfumato (la binarizzazione distrugge le lettere sottili). Vince il codice piu' votato."""
    h, w = card.shape[:2]
    g0 = cv2.cvtColor(card, cv2.COLOR_BGR2GRAY)
    top = _box_top(card)
    ys = _text_rows(g0, top, h, w) if top else []
    ys += [int(h * y) for y in (0.742, 0.752, 0.762, 0.772)]
    votes = collections.Counter()
    for k, y0 in enumerate(ys):
        zone = g0[y0:y0 + int(h * 0.024), int(w * 0.70):int(w * 0.97)]
        if zone.size == 0:
            continue
        for sc in (4, 6):
            z = cv2.GaussianBlur(cv2.resize(zone, None, fx=sc, fy=sc, interpolation=cv2.INTER_CUBIC), (5, 5), 0)
            code = _norm_set(_ocr(z, "--psm 7"))
            if code:
                votes[code] += 1
        t2 = votes.most_common(2)
        if t2 and t2[0][1] >= want and (len(t2) == 1 or t2[0][1] - t2[1][1] >= 2):
            break
    return votes.most_common(1)[0][0] if votes else None


def read_edition(card):
    h, w = card.shape[:2]
    g0 = cv2.cvtColor(card, cv2.COLOR_BGR2GRAY)
    zone = g0[int(h * 0.716):int(h * 0.748), int(w * 0.04):int(w * 0.45)]
    for v in _variants(zone):
        t = _ocr(v, "--psm 7").lower()
        if "ediz" in t and ("1" in t or "prima" in t or "ª" in t):
            return "1st"
        if "limitat" in t:
            return "Limited"
    return ""


def read_card(card):
    pcs = read_passcode(card)
    return {"passcode": pcs[0][0] if pcs else None,
            "alts": [p for p, _ in pcs[1:]],
            "set_code": read_set_code(card),
            "edition": read_edition(card)}
