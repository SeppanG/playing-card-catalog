"""Client YGOPRODeck con cache locale (rispetta il limite di 20 req/s)."""
import json, re, sqlite3, time
from pathlib import Path
import requests

BASE = "https://db.ygoprodeck.com/api/v7"
_last = [0.0]


def _get(path, **params):
    wait = 0.12 - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    r = requests.get(f"{BASE}/{path}", params=params, timeout=20,
                     headers={"User-Agent": "playing-card-catalog/1.0"})
    if r.status_code == 400:      # l'API risponde 400 quando non trova nulla
        return None
    r.raise_for_status()
    return r.json()


def card_by_id(passcode, lang="it"):
    d = _get("cardinfo.php", id=passcode, language=lang)
    return d["data"][0] if d and d.get("data") else None


def card_en_by_id(passcode):
    d = _get("cardinfo.php", id=passcode)
    return d["data"][0] if d and d.get("data") else None


def search_name(q, lang="it", limit=15):
    d = _get("cardinfo.php", fname=q, language=lang)
    out = []
    for c in (d or {}).get("data", [])[:limit]:
        out.append({"id": c["id"], "name": c["name"], "type": c.get("type", "")})
    return out


def en_set_code(set_code):
    """EEN-IT013 -> EEN-EN013 (il DB usa i codici inglesi)."""
    m = re.match(r"^([A-Z0-9]{3,4})-([A-Z]{2})([A-Z]{0,2}\d{1,3})$", set_code or "")
    return f"{m.group(1)}-EN{m.group(3)}" if m else None


def match_set(card, set_code):
    """Confronta il codice letto dall'OCR con le stampe note della carta (stesso numero, prefisso simile).
    Restituisce il codice nella forma italiana (es. SDF-IT048) o None."""
    import difflib
    m = re.match(r"^([A-Z0-9]{2,5})-([A-Z]{1,2})([A-Z]{0,2}\d{1,3})$", set_code or "")
    if not m or not card:
        return None
    pre, lang, num = m.groups()
    best, bs = None, 0
    for s in card.get("card_sets") or []:
        mm = re.match(r"^([A-Z0-9]{2,5})-([A-Z]{2})([A-Z]{0,2}\d{1,3})$", s.get("set_code") or "")
        if not mm or mm.group(3) != num:
            continue
        r = difflib.SequenceMatcher(None, pre, mm.group(1)).ratio()
        if r > bs:
            best, bs = mm.group(1), r
    if best and bs >= 0.5:
        return f"{best}-{'I' if lang == 'I' else 'IT'}{num}"
    return None


def card_by_set_code(set_code):
    en = en_set_code(set_code)
    if not en:
        return None
    d = _get("cardsetsinfo.php", setcode=en)
    if d and d.get("id"):
        return card_by_id(d["id"])
    return None


def rarity_for(card, set_code):
    """Rarità della stampa; solo se è univoca per quel codice set (altrimenti None: va scelta a mano)."""
    en = en_set_code(set_code)
    r = {s.get("set_rarity") for s in card.get("card_sets", []) or [] if s.get("set_code") == en and s.get("set_rarity")}
    return r.pop() if len(r) == 1 else None


def price_eur(card):
    """Prezzo Cardmarket (EUR) = il piu' basso tra le versioni della carta."""
    try:
        p = float(card["card_prices"][0]["cardmarket_price"])
        return p if p > 0 else None
    except (KeyError, IndexError, ValueError, TypeError):
        return None


def download_image(passcode, dest_dir):
    dest = Path(dest_dir) / f"{passcode}.jpg"
    if dest.exists():
        return dest.name
    time.sleep(0.12)
    r = requests.get(f"https://images.ygoprodeck.com/images/cards_small/{passcode}.jpg", timeout=20)
    if r.ok:
        dest.write_bytes(r.content)
        return dest.name
    return None


# ------------------------------------------------------------ libreria immagini
def all_cards():
    """Elenco completo carte (una sola richiesta, risposta grande). Solo carte con stampe TCG."""
    r = requests.get(f"{BASE}/cardinfo.php", timeout=120,
                     headers={"User-Agent": "playing-card-catalog/1.0"})
    r.raise_for_status()
    out = []
    for c in r.json().get("data", []):
        if not c.get("card_sets"):
            continue
        t = c.get("type", "")
        if "Token" in t or "Skill" in t:
            continue
        for im in c.get("card_images", []):
            out.append((str(im["id"]), str(c["id"])))      # (id immagine, passcode carta)
    return out


def cards_by_ids(ids, lang="it"):
    """{passcode: nome} per piu' carte in una sola richiesta."""
    ids = [str(i) for i in ids if i]
    if not ids:
        return {}
    d = _get("cardinfo.php", id=",".join(ids), language=lang)
    return {str(c["id"]): c["name"] for c in (d or {}).get("data", [])}


def download_small(image_id):
    """Scarica la miniatura (cards_small) di un'immagine; ritorna i byte o None."""
    time.sleep(0.12)
    r = requests.get(f"https://images.ygoprodeck.com/images/cards_small/{image_id}.jpg", timeout=20,
                     headers={"User-Agent": "playing-card-catalog/1.0"})
    return r.content if r.ok else None


# ------------------------------------------------------------ prezzi su piu' siti
SOURCES = [("Cardmarket", "cardmarket_price", "EUR"), ("TCGplayer", "tcgplayer_price", "USD"),
           ("eBay", "ebay_price", "USD"), ("Amazon", "amazon_price", "USD"),
           ("CoolStuffInc", "coolstuffinc_price", "USD")]


def price_sources(card):
    """{sito: (valuta, importo)} dai prezzi che YGOPRODeck riporta per la carta."""
    p = ((card or {}).get("card_prices") or [{}])[0]
    out = {}
    for name, key, cur in SOURCES:
        try:
            v = float(p.get(key))
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            out[name] = (cur, v)
    return out


def usd_to_eur():
    """Cambio USD->EUR (BCE) da frankfurter.dev; None se non raggiungibile."""
    for url, params in (("https://api.frankfurter.dev/v1/latest", {"base": "USD", "symbols": "EUR"}),
                        ("https://api.frankfurter.app/latest", {"from": "USD", "to": "EUR"})):
        try:
            r = requests.get(url, params=params, timeout=10)
            r.raise_for_status()
            return float(r.json()["rates"]["EUR"])
        except Exception:
            continue
    return None


def cards_info(ids, lang="it", chunk=20):
    """{passcode: dati carta} per molte carte, 20 per richiesta."""
    ids = [str(i) for i in dict.fromkeys(ids) if i]
    out = {}
    for i in range(0, len(ids), chunk):
        d = _get("cardinfo.php", id=",".join(ids[i:i + chunk]), language=lang)
        for c in (d or {}).get("data", []):
            out[str(c["id"])] = c
    return out


# ------------------------------------------------------------ correzione dei passcode letti dall'OCR
def _neighbors(code):
    """Tutti i numeri a 8 cifre a distanza 1 da quello letto (cifra sbagliata, mancante o in piu')."""
    s = code
    out = set()
    if len(s) == 8:
        for i in range(8):
            for d in "0123456789":
                if d != s[i]:
                    out.add(s[:i] + d + s[i + 1:])
    elif len(s) == 7:
        for i in range(8):
            for d in "0123456789":
                out.add(s[:i] + d + s[i:])
    elif len(s) == 9:
        for i in range(9):
            out.add(s[:i] + s[i + 1:])
    return sorted(out)


def resolve_passcode(read, alts=()):
    """Trova la carta dai passcode letti dall'OCR (il piu' votato e le alternative).
    Ritorna (lista di carte trovate, corretto?). Prima i numeri esatti (una sola richiesta);
    poi i numeri a una cifra di distanza da ciascuna lettura: vince la carta compatibile con piu' letture."""
    codes = list(dict.fromkeys(c for c in [read, *alts] if c))[:4]
    if not codes:
        return [], False
    ids = list(dict.fromkeys(c.lstrip("0") or "0" for c in codes))
    d = _get("cardinfo.php", id=",".join(ids), language="it")
    if d and d.get("data"):
        return d["data"], False
    nbs = []
    for c in codes:
        nbs.append({n.lstrip("0") for n in _neighbors(c) if n.lstrip("0")})
    pool = sorted(set().union(*nbs))
    found = {}
    for i in range(0, len(pool), 90):
        d = _get("cardinfo.php", id=",".join(pool[i:i + 90]), language="it")
        for card in (d or {}).get("data", []):
            found[str(card["id"])] = card
    if not found:
        return [], False
    score = {k: sum(k in s for s in nbs) for k in found}
    best = max(score.values())
    return [found[k] for k, v in score.items() if v == best], True
