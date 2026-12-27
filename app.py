import csv, io, os, signal, sqlite3, threading, time, uuid, datetime as dt
from pathlib import Path
import cv2
from flask import (Flask, render_template, request, redirect, url_for, jsonify,
                   send_from_directory, Response, flash, abort, g, has_request_context)
import json, re, shutil, cropper, ocr, ygo, auth, aggiorna

ROOT = Path(__file__).parent
DATA = Path(os.environ.get("YGO_DATA") or ROOT / "data")   # cartella dati (su Raspberry può stare su disco esterno)
CROPS = DATA / "cards"
UPLOADS = DATA / "uploads"
REF = DATA / "ref"
for p in (CROPS, UPLOADS, REF):
    p.mkdir(parents=True, exist_ok=True)
DB = DATA / "collezione.db"

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.filters["from_json"] = lambda v: json.loads(v) if v else []
# --- sicurezza -----------------------------------------------------------------
HOST = os.environ.get("YGO_HOST", "127.0.0.1")
AUTH_ON = os.environ.get("YGO_AUTH", "on").lower() != "off"
if not AUTH_ON and HOST not in ("127.0.0.1", "localhost"):
    raise SystemExit("YGO_AUTH=off è ammesso solo con YGO_HOST=127.0.0.1 (uso locale sul proprio computer).")
app.secret_key = auth.load_secret(DATA)
auth.init(DATA, enabled=AUTH_ON, secure=os.environ.get("YGO_SECURE_COOKIE") == "1")
auth.init_app(app)
aggiorna.init_app(app, ROOT, DATA)      # pagina «Sistema»: aggiorna codice da GitHub / riavvia
if os.environ.get("YGO_PROXY") == "1":          # dietro Caddy/nginx: legge l'indirizzo reale del client
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
UPLOAD_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}

CONDITIONS = {"NM": 1.00, "EX": 0.85, "GD": 0.70, "LP": 0.55, "PL": 0.40, "PO": 0.25}
EDITIONS = ["", "1st", "Unlimited", "Limited"]
COND_LABEL = {"NM": "Near Mint · come nuova", "EX": "Excellent · ottima", "GD": "Good · buona",
              "LP": "Light Played · leggermente usurata", "PL": "Played · usurata", "PO": "Poor · rovinata"}


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def init():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS cards(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          status TEXT DEFAULT 'pending',     -- pending | ok
          passcode TEXT, name TEXT, name_en TEXT, type TEXT, atk TEXT, def TEXT,
          set_code TEXT, rarity TEXT, edition TEXT DEFAULT '', condition TEXT DEFAULT 'NM',
          language TEXT DEFAULT 'IT', qty INTEGER DEFAULT 1,
          price_eur REAL, price_updated TEXT, crop TEXT, source TEXT, notes TEXT,
          created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS price_history(
          id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, day TEXT, price REAL, total REAL);
        """)

    with db() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(cards)")}
        c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        for col, typ in (("cands", "TEXT"), ("score", "REAL"), ("prices", "TEXT"), ("level", "INTEGER"),
                         ("race", "TEXT"), ("attribute", "TEXT"), ("frame", "TEXT"), ("archetype", "TEXT"),
                         ("desc", "TEXT"), ("scale", "INTEGER"), ("linkval", "INTEGER"), ("ban", "TEXT"),
                         ("sets", "TEXT"), ("url", "TEXT"), ("crops", "TEXT"), ("deck", "TEXT"), ("scans", "TEXT"), ("ocr_flag", "TEXT")):
            if col not in cols:
                c.execute(f"ALTER TABLE cards ADD COLUMN {col} {typ}")


init()


def pref_get(k, default=None):
    """Preferenza personale dell'utente collegato (vista, ordinamento, base prezzi).
    Se non ne ha ancora una parte dal valore generale; senza login (uso locale sul PC) vale quello generale."""
    if has_request_context() and g.get("user") and g.user["id"]:
        return auth.pref_get(k, meta_get(k, default))
    return meta_get(k, default)


def pref_set(k, v):
    if has_request_context() and g.get("user") and g.user["id"]:
        auth.pref_set(k, v)
    else:
        meta_set(k, v)


def meta_get(k, default=None):
    with db() as c:
        r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def meta_set(k, v):
    with db() as c:
        c.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


FX_FALLBACK = 0.92


def fx_rate(force=False):
    """(cambio USD->EUR, stimato?) con cache di 24 ore; se la rete manca usa l'ultimo noto."""
    last = meta_get("fx_usd_eur"); day = meta_get("fx_day")
    today = dt.date.today().isoformat()
    if last and day == today and not force:
        return float(last), False
    r = ygo.usd_to_eur()
    if r:
        meta_set("fx_usd_eur", r); meta_set("fx_day", today)
        return r, False
    return (float(last), False) if last else (FX_FALLBACK, True)


def prices_eur(info, rate):
    """{sito: prezzo in euro} per una carta (dollari convertiti con il cambio)."""
    return {n: round(v * (rate if cur == "USD" else 1.0), 2) for n, (cur, v) in ygo.price_sources(info).items()}


BASES = {"cm": "Cardmarket", "min": "Più basso tra i siti", "avg": "Media dei siti", "max": "Più alto tra i siti",
         "set": "Prezzo della stampa (set + rarità)"}


_fxc = [0.0, FX_FALLBACK]


def fx_cached():
    if time.time() - _fxc[0] > 300:
        _fxc[1] = fx_rate()[0]; _fxc[0] = time.time()
    return _fxc[1]


def set_matches(r):
    """Stampe (da YGOPRODeck) che corrispondono al codice set della carta; il codice IT/EN/E ecc. si confronta
    per sigla del set e numero finale."""
    try:
        sets = json.loads(r["sets"]) if r["sets"] else []
    except Exception:
        return []
    code = r["set_code"] or ""
    m = re.match(r"^([A-Z0-9]+)-[A-Z]*?(\d+)$", code)
    if not m:
        return []
    out = []
    for x in sets:
        c = x.get("code") or ""
        mm = re.match(r"^([A-Z0-9]+)-[A-Z]*?(\d+)$", c)
        if mm and mm.group(1) == m.group(1) and int(mm.group(2)) == int(m.group(2)):
            out.append(x)
    return out


def set_price_eur(r):
    """Prezzo (€) della stampa esatta: set + rarità (se nota, altrimenti la più economica)."""
    ms = set_matches(r)
    if r["rarity"]:
        sel = [x for x in ms if (x.get("rarity") or "").lower() == r["rarity"].lower()]
        ms = sel or ms
    vals = []
    for x in ms:
        try:
            v = float(x.get("price"))
            if v > 0:
                vals.append(v)
        except (TypeError, ValueError):
            pass
    return round(min(vals) * fx_cached(), 2) if vals else None


def row_prices(r):
    try:
        return json.loads(r["prices"]) if r["prices"] else {}
    except Exception:
        return {}


def unit_price(r, basis=None):
    """Prezzo unitario (NM) secondo la base scelta; ripiega sul prezzo Cardmarket salvato."""
    basis = basis or pref_get("basis", "cm")
    if basis == "set":
        sp = set_price_eur(r)
        if sp is not None:
            return sp
        basis = "cm"
    p = row_prices(r)
    if not p:
        return r["price_eur"]
    if basis == "min":
        return min(p.values())
    if basis == "max":
        return max(p.values())
    if basis == "avg":
        return sum(p.values()) / len(p)
    return p.get("Cardmarket", r["price_eur"])


def detail_fields(info):
    """Campi descrittivi della carta (stelle, attributo, colore…) presi dal database."""
    ban = info.get("banlist_info") or {}
    sets = [{"code": x.get("set_code"), "name": x.get("set_name"), "rarity": x.get("set_rarity"),
             "price": x.get("set_price")} for x in info.get("card_sets") or []]
    return {"level": info.get("level"), "race": info.get("race"), "attribute": info.get("attribute"),
            "frame": info.get("frameType"), "archetype": info.get("archetype"), "desc": info.get("desc"),
            "scale": info.get("scale"), "linkval": info.get("linkval"),
            "ban": ", ".join(f"{k[4:].upper()}: {v}" for k, v in ban.items()) or None,
            "sets": json.dumps(sets), "url": info.get("ygoprodeck_url")}


def apply_info(row_id, info, set_code=None):
    """Salva nella carta i dati presi dal database."""
    rar = ygo.rarity_for(info, set_code) if set_code else None
    rate, _ = fx_rate()          # prima della transazione: usa un'altra connessione
    d = detail_fields(info)
    with db() as c:
        c.execute("""UPDATE cards SET passcode=?, name=?, type=?, atk=?, def=?,
                     rarity=COALESCE(?,rarity), price_eur=?, prices=?, price_updated=?,
                     level=?, race=?, attribute=?, frame=?, archetype=?, desc=?, scale=?, linkval=?,
                     ban=?, sets=?, url=? WHERE id=?""",
                  (str(info["id"]), info["name"], info.get("type"), info.get("atk"), info.get("def"),
                   rar, ygo.price_eur(info), json.dumps(prices_eur(info, rate)),
                   dt.date.today().isoformat(), d["level"], d["race"], d["attribute"], d["frame"],
                   d["archetype"], d["desc"], d["scale"], d["linkval"], d["ban"], d["sets"], d["url"], row_id))


FRAMES = {"normal": "Normale", "effect": "Effetto", "ritual": "Rituale", "fusion": "Fusione",
          "synchro": "Synchro", "xyz": "Xyz", "link": "Link", "spell": "Magia", "trap": "Trappola",
          "token": "Token", "skill": "Skill"}


def frame_label(f):
    if not f:
        return ""
    base = f.replace("_pendulum", "")
    return FRAMES.get(base, base.title()) + (" Pendulum" if "pendulum" in f else "")


SEP = "; "


def split_decks(v):
    return [x.strip() for x in (v or "").split(SEP.strip()) if x.strip()]


def join_decks(names):
    out = []
    for n in names:
        if n and n not in out:
            out.append(n)
    return SEP.join(out) or None


def deck_names():
    with db() as c:
        vals = [r[0] for r in c.execute("SELECT DISTINCT deck FROM cards WHERE deck IS NOT NULL AND deck<>''")]
    return sorted({d for v in vals for d in split_decks(v)}, key=str.lower)


def scans_of(r):
    """[{'f': file, 'deck': nome}] — una voce per ogni foto della carta."""
    if r["scans"]:
        return json.loads(r["scans"])
    if r["crops"]:
        return [{"f": f, "deck": r["deck"] or ""} for f in json.loads(r["crops"])]
    return [{"f": r["crop"], "deck": r["deck"] or ""}]


def merge_dups():
    """Somma le carte doppie confermate (stessa carta, lingua e condizione; il codice set, quando c'è, deve coincidere),
    anche se appartengono a deck diversi: i nomi dei deck si concatenano e ogni foto conserva il proprio."""
    merged = 0
    with db() as c:
        rows = c.execute("SELECT * FROM cards WHERE status='ok' AND passcode IS NOT NULL ORDER BY id").fetchall()
        groups = {}
        for r in rows:                       # prima le righe con codice set, poi quelle senza
            if r["set_code"]:
                groups.setdefault((r["passcode"], r["language"] or "", r["condition"] or "", r["set_code"]), []).append(r)
        for r in rows:
            if r["set_code"]:
                continue
            ks = [k for k in groups if k[:3] == (r["passcode"], r["language"] or "", r["condition"] or "")]
            k = ks[0] if ks else (r["passcode"], r["language"] or "", r["condition"] or "", "")
            groups.setdefault(k, []).append(r)
        for rs in groups.values():
            if len(rs) < 2:
                continue
            keep = rs[0]
            scans = []
            decks = []
            for r in rs:
                for sc in scans_of(r):
                    if sc["f"] and sc["f"] not in [x["f"] for x in scans]:
                        scans.append(sc)
                decks += split_decks(r["deck"])
            for r in rs[1:]:
                c.execute("UPDATE price_history SET card_id=? WHERE card_id=? AND day NOT IN "
                          "(SELECT day FROM price_history WHERE card_id=?)", (keep["id"], r["id"], keep["id"]))
                c.execute("DELETE FROM price_history WHERE card_id=?", (r["id"],))
                c.execute("DELETE FROM cards WHERE id=?", (r["id"],))
                merged += 1
            decks += [sc["deck"] for sc in scans if sc.get("deck")]
            sc_ = next((r["set_code"] for r in rs if r["set_code"]), None)
            rar_ = next((r["rarity"] for r in rs if r["rarity"]), None)
            ed_ = next((r["edition"] for r in rs if r["edition"]), "")
            c.execute("UPDATE cards SET qty=?, scans=?, deck=?, set_code=?, rarity=?, edition=? WHERE id=?",
                      (sum(r["qty"] or 1 for r in rs), json.dumps(scans), join_decks(decks), sc_, rar_, ed_, keep["id"]))
    return merged


def _complete():
    """Scarica i dati mancanti (stelle, attributo, set, descrizione…) per le carte già riconosciute."""
    with db() as c:
        rows = c.execute("SELECT id, passcode, set_code FROM cards WHERE passcode IS NOT NULL AND name IS NOT NULL "
                         "AND (frame IS NULL OR sets IS NULL OR name_en IS NULL)").fetchall()
    JOB["total"] = len(rows)
    ids = [r["passcode"].lstrip("0") for r in rows]
    infos = ygo.cards_info(ids, "it")
    en = ygo.cards_info(ids, "en")
    rate, _ = fx_rate()
    for r in rows:
        k = r["passcode"].lstrip("0")
        info = infos.get(k)
        if info:
            d = detail_fields(info)
            if k in en and en[k].get("card_sets"):          # elenco set con i nomi originali
                d["sets"] = detail_fields(en[k])["sets"]
            rar = ygo.rarity_for(info, r["set_code"]) if r["set_code"] else None
            with db() as c:
                c.execute("""UPDATE cards SET level=?, race=?, attribute=?, frame=?, archetype=?, desc=?, scale=?,
                             linkval=?, ban=?, sets=?, url=?, name_en=?, type=COALESCE(type,?), atk=COALESCE(atk,?),
                             def=COALESCE(def,?), rarity=COALESCE(rarity,?) WHERE id=?""",
                          (d["level"], d["race"], d["attribute"], d["frame"], d["archetype"], d["desc"], d["scale"],
                           d["linkval"], d["ban"], d["sets"], d["url"], en.get(k, {}).get("name"),
                           info.get("type"), info.get("atk"), info.get("def"), rar, r["id"]))
            JOB["recognized"] += 1
        JOB["done"] += 1


def identify(row_id, passcode, set_code):
    """Prova passcode (letto da OCR) e poi codice set; ritorna True se identificata."""
    try:
        info = ygo.card_by_id(passcode) if passcode else None
        if not info and set_code:
            info = ygo.card_by_set_code(set_code)
        if info:
            apply_info(row_id, info, set_code)
            return True
    except Exception as e:      # rete assente ecc.: la carta resta da confermare
        app.logger.warning("identify: %s", e)
    return False


# ---------------------------------------------------------------- catalogo
def filter_sql(a):
    """SQL + parametri dei filtri del catalogo (a = request.args)."""
    sql, args = "SELECT * FROM cards WHERE status='ok'", []
    q = a.get("q", "").strip()
    if q:
        sql += " AND (name LIKE ? OR name_en LIKE ? OR passcode LIKE ? OR set_code LIKE ?)"
        args += [f"%{q}%"] * 4
    if a.get("rarity"):
        sql += " AND rarity=?"; args.append(a["rarity"])
    if a.get("set"):
        sql += " AND set_code LIKE ?"; args.append(a["set"] + "-%")
    if a.get("condition"):
        sql += " AND condition=?"; args.append(a["condition"])
    if a.get("dup"):
        sql += " AND qty>1"
    if a.get("chk"):
        sql += " AND ocr_flag IS NOT NULL AND ocr_flag<>''"
    deck = a.get("deck", "")
    if deck == "__none__":
        sql += " AND (deck IS NULL OR deck='')"
    elif deck:
        sql += " AND ('; '||deck||'; ') LIKE ?"; args.append(f"%; {deck}; %")
    if a.get("frame"):
        sql += " AND frame LIKE ?"; args.append(a["frame"] + "%")
    if a.get("attr"):
        sql += " AND attribute=?"; args.append(a["attr"])
    return sql + " ORDER BY name COLLATE NOCASE", args


@app.route("/")
def index():
    q = request.args.get("q", "").strip()
    rar = request.args.get("rarity", "")
    sc = request.args.get("set", "")
    cond = request.args.get("condition", "")
    frm = request.args.get("frame", "")
    attr = request.args.get("attr", "")
    deck = request.args.get("deck", "")
    dup = request.args.get("dup", "")
    chk = request.args.get("chk", "")
    view = request.args.get("view")
    if view in ("grid", "list"):
        pref_set("view", view)          # ricorda l'ultima scelta
    else:
        view = pref_get("view", "grid")  # all'apertura: immagini
    sql, args = filter_sql(request.args)
    with db() as c:
        cards = c.execute(sql, args).fetchall()
        rars = [r[0] for r in c.execute("SELECT DISTINCT rarity FROM cards WHERE status='ok' AND rarity IS NOT NULL")]
        sets = [r[0] for r in c.execute("SELECT DISTINCT substr(set_code,1,instr(set_code,'-')-1) FROM cards WHERE status='ok' AND set_code LIKE '%-%'")]
        pending = c.execute("SELECT COUNT(*) FROM cards WHERE status='pending'").fetchone()[0]
        attrs = [r[0] for r in c.execute("SELECT DISTINCT attribute FROM cards WHERE status='ok' AND attribute IS NOT NULL")]
        incomplete = c.execute("SELECT COUNT(*) FROM cards WHERE name IS NOT NULL AND (frame IS NULL OR sets IS NULL)").fetchone()[0]
        to_check = c.execute("SELECT COUNT(*) FROM cards WHERE status='ok' AND ocr_flag IS NOT NULL AND ocr_flag<>''").fetchone()[0]
        hist = c.execute("SELECT day, SUM(total) t FROM (SELECT day, total FROM price_history GROUP BY day, card_id) GROUP BY day ORDER BY day").fetchall()
    basis = pref_get("basis", "cm")
    ord_ = request.args.get("ord")
    if ord_ in ORDERS:
        pref_set("ord", ord_)
    else:
        ord_ = pref_get("ord", "name")
        ord_ = ord_ if ord_ in ORDERS else "name"
    cards, group = order_cards(cards, ord_, basis)
    total = sum(value(r, basis) for r in cards)
    total_min = sum(value(r, "min") for r in cards)
    total_max = sum(value(r, "max") for r in cards)
    fx, fx_est = fx_rate()
    return render_template("index.html", cards=cards, total=total, n=sum(r["qty"] for r in cards),
                           total_min=total_min, total_max=total_max, basis=basis, bases=BASES,
                           fx=fx, fx_est=fx_est, min_max=min_max, row_prices=row_prices, unit=lambda r: unit_price(r, basis),
                           rars=rars, sets=sorted(sets), pending=pending, conditions=CONDITIONS,
                           hist=[(h["day"], round(h["t"], 2)) for h in hist], value=lambda r: value(r, basis),
                           orders=ORDERS, ord=ord_, group=group,
                           q=q, rarity=rar, set_=sc, condition=cond, frame=frm, attr=attr, deck=deck, decks=deck_names(), dup=dup, view=view, attrs=sorted(attrs),
                           frames=FRAMES, incomplete=incomplete, frame_label=frame_label, chk=chk, to_check=to_check,
                           decks_all=deck_names())


ORDERS = {"name": "Nome (A-Z)", "frame": "Colore / tipo", "deck": "Deck", "set": "Set (codice)",
          "passcode": "Codice (passcode)", "rarity": "Rarità", "attr": "Attributo",
          "level": "Stelle (alte prima)", "atk": "ATK (alto prima)", "def": "DEF (alta prima)",
          "qty": "Quantità (più copie prima)", "price": "Prezzo unitario (alto prima)",
          "val": "Valore totale (alto prima)", "new": "Più recenti prima"}
_GROUPED = ("frame", "deck", "set", "rarity", "attr")


def order_cards(cards, key, basis):
    """Ordina le carte e, per i criteri 'a gruppi' (colore, deck, set...), restituisce anche l'etichetta del gruppo."""
    def nm(r):
        return (r["name"] or "").lower()
    frame_rank = {k: i for i, k in enumerate(FRAMES)}
    def fr(r):
        f = (r["frame"] or "").replace("_pendulum", "")
        return frame_rank.get(f, 99)
    def d1(r):
        ds = split_decks(r["deck"])
        return ds[0] if ds else None
    def sp(r):
        s = r["set_code"] or ""
        return s.split("-")[0] if "-" in s else None
    num = lambda v: -(v if isinstance(v, (int, float)) else -1)
    keyf = {
        "name": lambda r: nm(r),
        "frame": lambda r: (fr(r), nm(r)),
        "deck": lambda r: (d1(r) is None, (d1(r) or "").lower(), nm(r)),
        "set": lambda r: (sp(r) is None, r["set_code"] or "", nm(r)),
        "passcode": lambda r: (r["passcode"] is None, int(r["passcode"]) if str(r["passcode"] or "").isdigit() else 0),
        "rarity": lambda r: (not r["rarity"], r["rarity"] or "", nm(r)),
        "attr": lambda r: (not r["attribute"], r["attribute"] or "", nm(r)),
        "level": lambda r: (num(r["level"]), nm(r)),
        "atk": lambda r: (num(r["atk"]), nm(r)),
        "def": lambda r: (num(r["def"]), nm(r)),
        "qty": lambda r: (-(r["qty"] or 1), nm(r)),
        "price": lambda r: (-(unit_price(r, basis) or 0), nm(r)),
        "val": lambda r: (-value(r, basis), nm(r)),
        "new": lambda r: -r["id"],
    }[key]
    cards = sorted(cards, key=keyf)
    group = None
    if key in _GROUPED:
        def label(r):
            if key == "frame":
                return frame_label(r["frame"]) if r["frame"] else "Non completate"
            if key == "deck":
                return d1(r) or "Collezione (senza deck)"
            if key == "set":
                return sp(r) or "Senza codice set"
            if key == "rarity":
                return r["rarity"] or "Rarità non indicata"
            return r["attribute"] or "Senza attributo"
        group = label
    return cards, group


def value(r, basis=None):
    p = unit_price(r, basis)
    if p is None:
        return 0.0
    return p * CONDITIONS.get(r["condition"], 1.0) * (r["qty"] or 1)


def min_max(r):
    """((sito, prezzo) piu' basso, (sito, prezzo) piu' alto) tra i siti, oppure (None, None)."""
    p = row_prices(r)
    if not p:
        return None, None
    lo = min(p.items(), key=lambda kv: kv[1]); hi = max(p.items(), key=lambda kv: kv[1])
    return lo, hi


# ---------------------------------------------------------------- import
def recognize(row_id, crop_file):
    """Legge passcode/codice set dalla carta (OCR locale) e li verifica su YGOPRODeck.
    Assegna la carta se il risultato e' univoco; altrimenti salva dei candidati da scegliere."""
    img = cv2.imread(str(CROPS / crop_file))
    if img is None:
        return False
    info = ocr.read_card(img)
    with db() as c:
        c.execute("UPDATE cards SET passcode=COALESCE(?,passcode), set_code=COALESCE(?,set_code), "
                  "edition=CASE WHEN edition='' OR edition IS NULL THEN ? ELSE edition END WHERE id=?",
                  (info["passcode"], info["set_code"], info["edition"] or "", row_id))
    try:
        hits, corrected = ygo.resolve_passcode(info["passcode"], info["alts"]) if info["passcode"] else ([], False)
        flag = "passcode corretto dall'API (cifra letta male)" if corrected else ""
        if not hits and info["set_code"]:
            card = ygo.card_by_set_code(info["set_code"])
            hits = [card] if card else []
            flag = "riconosciuta dal codice set (passcode non letto)" if card else flag
        if len(hits) > 1 and info["set_code"]:        # il codice set sceglie tra i candidati
            en = ygo.en_set_code(info["set_code"])
            keep = [h for h in hits if any(s.get("set_code") == en for s in h.get("card_sets") or [])]
            hits = keep or hits
    except Exception as e:                            # rete assente ecc.: resta da confermare
        app.logger.warning("recognize: %s", e)
        return False
    if len(hits) == 1:
        sc = info["set_code"]
        if sc:
            fixed = ygo.match_set(hits[0], sc)
            if fixed and fixed != sc:
                sc = fixed
                with db() as c:
                    c.execute("UPDATE cards SET set_code=? WHERE id=?", (sc, row_id))
            elif not fixed:
                sc = None              # codice illeggibile: meglio vuoto che sbagliato
                with db() as c:
                    c.execute("UPDATE cards SET set_code=NULL WHERE id=?", (row_id,))
        apply_info(row_id, hits[0], sc)
        if flag:
            with db() as c:
                c.execute("UPDATE cards SET ocr_flag=? WHERE id=?", (flag, row_id))
        return True
    if hits:
        cands = [{"pc": str(h["id"]), "img": None, "score": None, "name": h["name"]} for h in hits[:6]]
        with db() as c:
            c.execute("UPDATE cards SET cands=? WHERE id=?", (json.dumps(cands), row_id))
    return False


JOB = {"running": False, "label": "", "total": 0, "done": 0, "recognized": 0, "msg": "", "finished": False}
_job_lock = threading.Lock()


def _start_job(label, target, *args):
    with _job_lock:
        if JOB["running"]:
            return False
        JOB.update(running=True, label=label, total=0, done=0, recognized=0, msg="", finished=False)
    def run():
        try:
            target(*args)
            JOB["finished"] = True
        except Exception as e:
            JOB["msg"] = f"Interrotto: {e}"
        finally:
            JOB["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return True


def _import_files(paths, deck=""):
    """paths: [(nome originale, percorso)] -> ritaglia, salva e riconosce ogni carta."""
    todo = []
    for orig, path in paths:
        try:
            crops = cropper.split_cards(path)
        except ValueError as e:
            JOB["msg"] += f" {e}"
            continue
        for i, img in enumerate(crops):
            fn = f"{uuid.uuid4().hex}.jpg"
            cv2.imwrite(str(CROPS / fn), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
            with db() as c:
                rid = c.execute("INSERT INTO cards(crop,source,deck) VALUES(?,?,?)", (fn, f"{orig} #{i+1}", deck or None)).lastrowid
            todo.append((rid, fn))
        JOB["total"] = len(todo)
    for rid, fn in todo:
        if recognize(rid, fn):
            JOB["recognized"] += 1
        JOB["done"] += 1


def _rematch():
    with db() as c:
        rows = c.execute("SELECT id, crop FROM cards WHERE status='pending' AND name IS NULL AND crop IS NOT NULL").fetchall()
    JOB["total"] = len(rows)
    for r in rows:
        if recognize(r["id"], r["crop"]):
            JOB["recognized"] += 1
        JOB["done"] += 1


@app.route("/import", methods=["GET", "POST"])
def import_():
    if request.method == "POST":
        paths = []
        for f in request.files.getlist("files"):
            if not f.filename:
                continue
            if Path(f.filename).suffix.lower() not in UPLOAD_EXT:
                flash(f"{f.filename}: formato non ammesso (solo immagini JPG, PNG, TIFF, BMP, WEBP).")
                continue
            with db() as c:
                if c.execute("SELECT 1 FROM cards WHERE source LIKE ? LIMIT 1", (f"{f.filename} #%",)).fetchone():
                    flash(f"{f.filename}: già importato (salto). Per rifarlo scartalo prima da «Da confermare».")
                    continue
            path = UPLOADS / f"{uuid.uuid4().hex[:8]}_{Path(f.filename).name}"
            f.save(path)
            paths.append((f.filename, path))
        if paths and not _start_job("Importo e riconosco le carte…", _import_files, paths, (request.form.get("deck") or "").strip()):
            flash("C'è già un'importazione in corso: attendi che finisca.")
        elif not ocr.available():
            flash("Tesseract (OCR) non trovato: le carte vengono ritagliate ma i codici non si leggono da soli.")
        return redirect(url_for("import_"))
    return render_template("import.html", ocr_ok=ocr.available(), job=JOB, decks=deck_names())


@app.route("/job/status")
def job_status():
    return jsonify(JOB)


@app.route("/review")
def review():
    flt = request.args.get("f", "")
    with db() as c:
        sql = "SELECT * FROM cards WHERE status='pending'"
        if flt == "unrec":
            sql += " AND name IS NULL"
        elif flt == "rec":
            sql += " AND name IS NOT NULL"
        cards = c.execute(sql + " ORDER BY id").fetchall()
        tot = c.execute("SELECT COUNT(*), SUM(name IS NOT NULL) FROM cards WHERE status='pending'").fetchone()
    groups = {}
    for r in cards:
        groups.setdefault((r["source"] or "?").rsplit(" #", 1)[0], []).append(r)
    return render_template("review.html", groups=groups.items(), n=len(cards), tot=tot[0] or 0,
                           rec=tot[1] or 0, flt=flt, conditions=CONDITIONS, editions=EDITIONS, decks=deck_names())


@app.route("/review/discard_file", methods=["POST"])
def discard_file():
    src = request.form.get("source", "")
    with db() as c:
        n = c.execute("DELETE FROM cards WHERE status='pending' AND source LIKE ?", (f"{src} #%",)).rowcount
    flash(f"Scartate {n} carte di {src}. Ora puoi reimportare il file.")
    return redirect(url_for("review"))


@app.route("/card/<int:cid>/scan_deck", methods=["POST"])
def scan_deck(cid):
    with db() as c:
        r = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
        if r:
            scans = scans_of(r)
            i = int(request.form.get("i", 0))
            if 0 <= i < len(scans):
                scans[i]["deck"] = (request.form.get("deck") or "").strip()
                c.execute("UPDATE cards SET scans=?, deck=? WHERE id=?",
                          (json.dumps(scans), join_decks([x["deck"] for x in scans]), cid))
    return redirect(url_for("card_page", cid=cid))


@app.route("/review/set_deck", methods=["POST"])
def set_deck():
    src = request.form.get("source", ""); deck = (request.form.get("deck") or "").strip() or None
    with db() as c:
        c.execute("UPDATE cards SET deck=? WHERE status='pending' AND source LIKE ?", (deck, f"{src} #%"))
    flash(f"Deck di {src}: {deck or 'nessuno (collezione)'}.")
    return redirect(url_for("review"))


@app.route("/card/<int:cid>/pick", methods=["POST"])
def pick(cid):
    pc = request.form.get("pick", "").strip()
    if pc:
        identify(cid, pc, None)
    return redirect((request.referrer or url_for("review")))


@app.route("/review/rematch", methods=["POST"])
def rematch():
    if not _start_job("Rileggo le carte non riconosciute…", _rematch):
        flash("C'è già un'operazione in corso: attendi che finisca.")
    return redirect(url_for("import_"))


@app.route("/card/<int:cid>/save", methods=["POST"])
def save(cid):
    f = request.form
    passcode = f.get("passcode", "").strip()
    set_code = f.get("set_code", "").strip().upper()
    with db() as c:
        old = c.execute("SELECT passcode FROM cards WHERE id=?", (cid,)).fetchone()
        c.execute("""UPDATE cards SET set_code=?, edition=?, condition=?, qty=?, rarity=?, notes=?, language=?
                     WHERE id=?""", (set_code, f.get("edition", ""), f.get("condition", "NM"),
                                     int(f.get("qty") or 1), f.get("rarity") or None, f.get("notes", ""),
                                     f.get("language", "IT"), cid))
    if passcode and (passcode != (old["passcode"] or "") or request.form.get("reprice")):
        identify(cid, passcode, set_code)
    if f.get("confirm"):
        with db() as c:
            c.execute("UPDATE cards SET status='ok', ocr_flag=NULL WHERE id=? AND name IS NOT NULL", (cid,))
        merge_dups()
    return redirect(request.referrer or url_for("review"))


@app.route("/review/confirm_all", methods=["POST"])
def confirm_all():
    with db() as c:
        c.execute("UPDATE cards SET status='ok' WHERE status='pending' AND name IS NOT NULL")
    n = merge_dups()
    if n:
        flash(f"Unite {n} carte doppie (le quantità sono state sommate).")
    return redirect(url_for("index"))


@app.route("/card/<int:cid>/delete", methods=["POST"])
def delete(cid):
    backup_db(min_age=300)
    with db() as c:
        c.execute("DELETE FROM cards WHERE id=?", (cid,))
    return redirect(request.referrer or url_for("index"))


@app.route("/api/search")
def api_search():
    q = request.args.get("q", "").strip()
    if len(q) < 3:
        return jsonify([])
    try:
        return jsonify(ygo.search_name(q))
    except Exception:
        return jsonify([])


# ---------------------------------------------------------------- prezzi
@app.route("/settings/basis", methods=["POST"])
def set_basis():
    b = request.form.get("basis", "cm")
    if b in BASES:
        pref_set("basis", b)
    return redirect(url_for("index"))


@app.route("/prices/refresh", methods=["POST"])
def refresh():
    today = dt.date.today().isoformat()
    with db() as c:
        rows = c.execute("SELECT * FROM cards WHERE status='ok' AND passcode IS NOT NULL").fetchall()
    try:
        infos = ygo.cards_info([r["passcode"] for r in rows])
    except Exception as e:
        flash(f"Errore di rete, prezzi non aggiornati: {e}")
        return redirect(url_for("index"))
    rate, est = fx_rate(force=True)
    basis = pref_get("basis", "cm")
    ok = 0
    with db() as c:
        for r in rows:
            info = infos.get(str(r["passcode"]).lstrip("0")) or infos.get(str(r["passcode"]))
            if not info:
                continue
            pr = prices_eur(info, rate)
            cm = ygo.price_eur(info)
            c.execute("UPDATE cards SET price_eur=?, prices=?, price_updated=? WHERE id=?",
                      (cm, json.dumps(pr), today, r["id"]))
            upd = dict(r, price_eur=cm, prices=json.dumps(pr))
            tot = (unit_price(upd, basis) or 0) * CONDITIONS.get(r["condition"], 1) * r["qty"]
            c.execute("DELETE FROM price_history WHERE card_id=? AND day=?", (r["id"], today))
            c.execute("INSERT INTO price_history(card_id,day,price,total) VALUES(?,?,?,?)",
                      (r["id"], today, unit_price(upd, basis), tot))
            ok += 1
    flash(f"Prezzi aggiornati per {ok} carte (cambio USD→EUR {rate:.4f}{' stimato' if est else ''}).")
    return redirect(url_for("index"))


# ---------------------------------------------------------------- export
SRC_NAMES = [n for n, _, _ in ygo.SOURCES]


def export_rows():
    with db() as c:
        rows = c.execute("SELECT * FROM cards WHERE status='ok' ORDER BY name").fetchall()
    head = ["Nome", "Passcode", "Set", "Rarità", "Edizione", "Condizione", "Lingua", "Qtà", "Deck", "Tipo", "Colore", "Attributo", "Livello/Rango", "ATK", "DEF"] + \
           [f"{n} €" for n in SRC_NAMES] + ["Min €", "Sito min", "Max €", "Sito max", "Valore € (cond.×qtà)", "Aggiornato"]
    data = []
    for r in rows:
        p = row_prices(r); lo, hi = min_max(r)
        data.append([r["name"], r["passcode"], r["set_code"], r["rarity"], r["edition"], r["condition"], r["language"], r["qty"], r["deck"] or "",
                     r["type"], frame_label(r["frame"]), r["attribute"], r["level"] or r["linkval"], r["atk"], r["def"]]
                    + [p.get(n) for n in SRC_NAMES]
                    + [lo[1] if lo else None, lo[0] if lo else "", hi[1] if hi else None, hi[0] if hi else "",
                       round(value(r), 2), r["price_updated"]])
    return head, data, rows


@app.route("/export.csv")
def export_csv():
    head, data, _ = export_rows()
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(head)
    for row in data:
        w.writerow([("" if v is None else (f"{v:.2f}".replace(".", ",") if isinstance(v, float) else v)) for v in row])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=collezione_carte.csv"})


@app.route("/export.xlsx")
def export_xlsx():
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.title = "Collezione"
    head, data, rows = export_rows()
    ws.append(head)
    for row in data:
        ws.append(row)
    ws.append([]); ws.append(["TOTALE", "", "", "", "", "", "", sum(r["qty"] for r in rows)] + [""] * (len(SRC_NAMES) + 11)
                             + [round(sum(value(r) for r in rows), 2)])
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=collezione_carte.xlsx"})


@app.route("/shutdown", methods=["POST"])
def shutdown():
    """Chiude l'app in modo pulito (solo da questa stessa pagina locale)."""
    if AUTH_ON:      # in modalità protetta l'app si ferma solo dal servizio (systemd)
        abort(404)
    origin = request.headers.get("Origin")
    if origin and origin.split("://", 1)[-1] != request.host:
        return "Richiesta non valida", 403

    def stop():
        time.sleep(0.8)                       # lascia partire la risposta
        os.kill(os.getpid(), signal.SIGINT)   # stesso effetto di Ctrl+C: il server termina da solo

    threading.Thread(target=stop, daemon=True).start()
    return render_template("bye.html")


SITES = [
    {"name": "YGOPRODeck", "url": "https://ygoprodeck.com", "api": "https://ygoprodeck.com/api-guide/", "cur": "—",
     "what": "Dati delle carte: nome (anche in italiano), tipo, colore, stelle, ATK/DEF, attributo, descrizione, elenco completo dei set e codici, banlist. Raccoglie anche i prezzi degli altri siti.",
     "note": "Fonte principale (API gratuita, senza chiave). I prezzi sono il valore più basso trovato tra tutte le versioni della carta, senza distinzione di condizione.",
     "search": None},
    {"name": "Cardmarket", "url": "https://www.cardmarket.com/it/YuGiOh", "cur": "EUR", "prices": True,
     "what": "Il mercato europeo di riferimento (venditori privati e negozi, nuovo e usato).",
     "note": "Prezzo in € preso da YGOPRODeck. Sul sito le offerte indicano la condizione (da Mint a Poor).",
     "search": "https://www.cardmarket.com/it/YuGiOh/Products/Search?searchString={q}"},
    {"name": "TCGplayer", "url": "https://www.tcgplayer.com/search/yugioh/product", "cur": "USD", "prices": True,
     "what": "Mercato americano; prezzi in dollari convertiti in € al cambio BCE.",
     "note": "Tende ad essere diverso da Cardmarket (mercato e stampe diverse).",
     "search": "https://www.tcgplayer.com/search/yugioh/product?q={q}"},
    {"name": "eBay", "url": "https://www.ebay.it", "cur": "USD", "prices": True,
     "what": "Prezzi di annunci e aste. Per l'usato reale usa il link «venduti» nella scheda carta: mostra i prezzi a cui le carte sono state davvero vendute.",
     "note": "Prezzo in $ da YGOPRODeck, convertito in €.",
     "search": "https://www.ebay.it/sch/i.html?_nkw={q}+yugioh&LH_Sold=1&LH_Complete=1"},
    {"name": "Amazon", "url": "https://www.amazon.it", "cur": "USD", "prices": True,
     "what": "Venditori terzi e negozi; per lo più carte nuove.", "note": "Prezzo in $ da YGOPRODeck, convertito in €.",
     "search": "https://www.amazon.it/s?k={q}+yugioh"},
    {"name": "CoolStuffInc", "url": "https://www.coolstuffinc.com", "cur": "USD", "prices": True,
     "what": "Negozio americano di carte singole.", "note": "Prezzo in $ da YGOPRODeck, convertito in €.",
     "search": "https://www.coolstuffinc.com/main_search.php?pa=searchOnName&page=1&q={q}"},
    {"name": "Frankfurter (BCE)", "url": "https://frankfurter.dev", "cur": "—",
     "what": "Cambio dollaro → euro aggiornato (dati della Banca Centrale Europea), memorizzato 24 ore.",
     "note": "Se non raggiungibile si usa un cambio stimato e l'app lo segnala.", "search": None},
]


@app.context_processor
def _helpers():
    from urllib.parse import quote_plus
    def site_links(name):
        return [(x["name"], x["search"].format(q=quote_plus(name or ""))) for x in SITES if x.get("search")]
    return {"site_links": site_links, "SITES": SITES, "COND": COND_LABEL, "CONDS": CONDITIONS}


@app.route("/fonti")
def fonti():
    return render_template("fonti.html", fx=fx_rate())


BACKUPS = DATA / "backups"


def backup_db(min_age=6 * 3600, keep=14):
    """Copia di sicurezza del database (API di backup di SQLite): al più una ogni min_age secondi."""
    try:
        BACKUPS.mkdir(exist_ok=True)
        old = sorted(BACKUPS.glob("collezione_*.db"))
        if old and time.time() - old[-1].stat().st_mtime < min_age:
            return old[-1]
        dest = BACKUPS / f"collezione_{dt.datetime.now():%Y%m%d_%H%M%S}.db"
        src = sqlite3.connect(DB); dst = sqlite3.connect(dest)
        with dst:
            src.backup(dst)
        src.close(); dst.close()
        for f in sorted(BACKUPS.glob("collezione_*.db"))[:-keep]:
            f.unlink()
        return dest
    except Exception as e:
        app.logger.warning("backup: %s", e)
        return None


@app.route("/backup/download")
def backup_download():
    p = backup_db(min_age=0)
    if not p:
        flash("Backup non riuscito.")
        return redirect(url_for("index"))
    return send_from_directory(BACKUPS, p.name, as_attachment=True)


@app.route("/cards/merge", methods=["POST"])
def merge_route():
    backup_db(min_age=300)
    n = merge_dups()
    flash(f"Unite {n} carte doppie." if n else "Nessuna carta doppia da unire.")
    return redirect(url_for("index"))


@app.route("/cards/complete", methods=["POST"])
def complete_route():
    if not _start_job("Scarico i dati completi delle carte…", _complete):
        flash("C'è già un'operazione in corso: attendi che finisca.")
    return redirect(url_for("import_"))


@app.route("/cards/bulk", methods=["POST"])
def bulk():
    ids = [int(x) for x in request.form.getlist("ids") if x.isdigit()]
    act = request.form.get("action", "")
    if act == "delete" and not auth.can("admin"):
        abort(403)
    if not ids:
        flash("Nessuna carta selezionata.")
        return redirect(request.referrer or url_for("index"))
    backup_db(min_age=300)
    ph = ",".join("?" * len(ids))
    with db() as c:
        if act == "deck":
            name = (request.form.get("deck") or "").strip()
            for r in c.execute(f"SELECT * FROM cards WHERE id IN ({ph})", ids).fetchall():
                scans = scans_of(r)
                for sc in scans:
                    sc["deck"] = name
                c.execute("UPDATE cards SET scans=?, deck=? WHERE id=?", (json.dumps(scans), name or None, r["id"]))
            flash(f"{len(ids)} carte assegnate al deck «{name}»." if name else f"{len(ids)} carte tolte dai deck.")
        elif act == "condition" and request.form.get("condition") in CONDITIONS:
            c.execute(f"UPDATE cards SET condition=? WHERE id IN ({ph})", [request.form["condition"], *ids])
            flash(f"Condizione {request.form['condition']} applicata a {len(ids)} carte.")
        elif act == "checked":
            c.execute(f"UPDATE cards SET ocr_flag=NULL WHERE id IN ({ph})", ids)
            flash(f"{len(ids)} carte segnate come controllate.")
        elif act == "delete":
            c.execute(f"DELETE FROM cards WHERE id IN ({ph})", ids)
            flash(f"Eliminate {len(ids)} carte.")
    if act in ("deck", "condition"):
        merge_dups()
    return redirect(request.referrer or url_for("index"))


@app.route("/card/<int:cid>/checked", methods=["POST"])
def card_checked(cid):
    with db() as c:
        c.execute("UPDATE cards SET ocr_flag=NULL WHERE id=?", (cid,))
    return redirect(url_for("card_page", cid=cid))


@app.route("/variazioni")
def variazioni():
    """Carte che salgono o scendono di più tra gli ultimi due aggiornamenti dei prezzi."""
    with db() as c:
        hist = c.execute("SELECT card_id, day, price, total FROM price_history ORDER BY card_id, day").fetchall()
        cards = {r["id"]: r for r in c.execute("SELECT * FROM cards WHERE status='ok'")}
    last = {}
    for h in hist:
        last.setdefault(h["card_id"], []).append(h)
    rows = []
    for cid, hs in last.items():
        if cid in cards and len(hs) >= 2 and hs[-1]["price"] is not None and hs[-2]["price"] is not None:
            a, b = hs[-2], hs[-1]
            rows.append({"c": cards[cid], "from": a["day"], "to": b["day"], "p0": a["price"], "p1": b["price"],
                         "d": b["price"] - a["price"], "dt": (b["total"] or 0) - (a["total"] or 0)})
    up = sorted([r for r in rows if r["d"] > 0.005], key=lambda r: -r["dt"])[:15]
    down = sorted([r for r in rows if r["d"] < -0.005], key=lambda r: r["dt"])[:15]
    days = sorted({h["day"] for h in hist})
    return render_template("variazioni.html", up=up, down=down, ndays=len(days), n=len(rows))


@app.route("/print")
def print_page():
    sql, args = filter_sql(request.args)
    with db() as c:
        cards = c.execute(sql, args).fetchall()
    basis = pref_get("basis", "cm")
    desc = ", ".join(f"{k}: {v}" for k, v in request.args.items() if v and k not in ("view", "layout"))
    return render_template("print.html", cards=cards, layout=request.args.get("layout", "grid"), desc=desc,
                           n=sum(r["qty"] for r in cards), total=sum(value(r, basis) for r in cards),
                           unit=lambda r: unit_price(r, basis), value=lambda r: value(r, basis),
                           basis_name=BASES[basis], today=dt.date.today().strftime("%d/%m/%Y"))


@app.route("/card/<int:cid>")
def card_page(cid):
    with db() as c:
        r = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
    if not r:
        return redirect(url_for("index"))
    basis = pref_get("basis", "cm")
    sets = json.loads(r["sets"]) if r["sets"] else []
    with db() as c:
        hist = c.execute("SELECT day, price FROM price_history WHERE card_id=? AND price IS NOT NULL ORDER BY day", (cid,)).fetchall()
    ms = set_matches(r)
    return render_template("card.html", c=r, sets=sets, hist=[(h["day"], h["price"]) for h in hist],
                           set_price=set_price_eur(r), rar_opts=sorted({x.get("rarity") for x in ms if x.get("rarity")}), frame_label=frame_label(r["frame"]), conditions=CONDITIONS,
                           editions=EDITIONS, prices=row_prices(r), unit=unit_price(r, basis), val=value(r, basis),
                           bases=BASES, basis=basis, min_max=min_max(r), decks=deck_names(),
                           scans=scans_of(r), decklist=split_decks(r["deck"]))


@app.route("/crops/<path:fn>")
def crops(fn):
    return send_from_directory(CROPS, fn)


if __name__ == "__main__":
    backup_db()
    PORT = int(os.environ.get("PORT", 5050))
    if AUTH_ON and HOST not in ("127.0.0.1", "localhost"):
        from waitress import serve         # server di produzione (non quello di sviluppo di Flask)
        kw = {}
        if os.environ.get("YGO_PROXY") == "1":
            # Waitress 3 scarta di default le intestazioni X-Forwarded-*: senza questo il server vedrebbe
            # tutti i client come 127.0.0.1 (fail2ban e limiti per indirizzo inutili) e la connessione come http.
            kw = dict(trusted_proxy="127.0.0.1", trusted_proxy_count=1,
                      trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"},
                      clear_untrusted_proxy_headers=True)
        serve(app, host=HOST, port=PORT, threads=int(os.environ.get("YGO_THREADS", 6)), **kw)
    else:
        app.run(host=HOST, port=PORT, debug=False)
