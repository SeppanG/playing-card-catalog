"""Accesso, ruoli e sicurezza del Playing Card Catalog

- utenti in un database separato (data/utenti.db), password con Argon2
- 3 ruoli: utente (sola lettura), appassionato (gestisce la collezione), admin
- 2FA obbligatoria per appassionato e admin, facoltativa per utente: a scelta app di autenticazione (TOTP) o passkey (WebAuthn)
- blocco dopo troppi tentativi (per account e per indirizzo), registro degli eventi
- sessioni con scadenza per inattività, controllo dell'origine sulle richieste POST (anti-CSRF)
- regola di base: ogni pagina NON elencata in POLICY è riservata all'admin
"""
import contextlib, hmac, io, json, os, re, secrets, sqlite3, time
from pathlib import Path
from urllib.parse import urlsplit

import pyotp
try:
    import webauthn
    from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                          ResidentKeyRequirement, UserVerificationRequirement)
    PK_LIB = True
except ImportError:          # senza la libreria le passkey restano semplicemente spente
    PK_LIB = False
from flask.sessions import SecureCookieSessionInterface
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from flask import (Blueprint, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)

bp = Blueprint("auth", __name__)
_ph = PasswordHasher()
_DUMMY = _ph.hash("password-fittizia-per-uniformare-i-tempi")

ROLES = ("utente", "appassionato", "admin")
RANK = {r: i for i, r in enumerate(ROLES)}
ROLE_LABEL = {"utente": "Utente", "appassionato": "Appassionato", "admin": "Amministratore"}
TOTP_REQUIRED = {"appassionato", "admin"}

MIN_PW = 12
MAX_FAILS = 5          # tentativi sbagliati prima del blocco dell'account
LOCK_S = 15 * 60       # durata del blocco
IP_MAX, IP_WIN = 30, 15 * 60   # tentativi falliti massimi per indirizzo in 15 minuti
IDLE_S = 30 * 60       # scadenza per inattività
ABS_S = 12 * 3600      # durata massima di una sessione
PRE_S = 5 * 60         # tempo per completare il secondo fattore

# livello minimo richiesto per ogni pagina; quelle non elencate richiedono "admin"
POLICY = {
    # utente: consultazione
    "index": "utente", "card_page": "utente", "crops": "utente", "print_page": "utente",
    "variazioni": "utente", "fonti": "utente", "set_basis": "utente",
    "auth.logout": "utente", "auth.account": "utente", "auth.account_password": "utente",
    "auth.account_2fa": "utente", "auth.account_2fa_off": "utente", "auth.passkey_delete": "utente",
    # appassionato: gestione della collezione
    "import_": "appassionato", "job_status": "appassionato", "review": "appassionato",
    "discard_file": "appassionato", "scan_deck": "appassionato", "set_deck": "appassionato",
    "pick": "appassionato", "rematch": "appassionato", "save": "appassionato",
    "confirm_all": "appassionato", "refresh": "appassionato",
    "export_csv": "appassionato", "export_xlsx": "appassionato", "merge_route": "appassionato",
    "complete_route": "appassionato", "bulk": "appassionato", "card_checked": "appassionato",
    "api_search": "appassionato",
    # admin (default): delete, backup_download, shutdown, auth.users, auth.audit ...
}
# le quattro rotte delle passkey controllano da sole chi chiama (utente in accesso o in attesa del secondo passaggio)
PUBLIC = {"auth.login", "auth.login_2fa", "auth.setup_2fa", "auth.healthz",
          "auth.pk_reg_options", "auth.pk_reg_verify", "auth.pk_login_options", "auth.pk_login_verify"}

_cfg = {"db": None, "enabled": True, "secure": False}


# ------------------------------------------------------------------ database
@contextlib.contextmanager
def _db():
    c = sqlite3.connect(_cfg["db"], timeout=10)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init(data_dir, enabled=True, secure=False):
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    _cfg.update(db=data_dir / "utenti.db", enabled=enabled, secure=secure)
    if os.environ.get("YGO_2FA", "on").lower() == "off":
        TOTP_REQUIRED.clear()          # TEMPORANEO: la 2FA non è più obbligatoria (chi l'ha attivata la usa comunque)
        _cfg["twofa_off"] = True
        print("[ATTENZIONE] YGO_2FA=off: verifica in due passaggi NON obbligatoria. Riattivala appena possibile.", flush=True)
    with _db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT UNIQUE NOT NULL COLLATE NOCASE,
          pw_hash TEXT NOT NULL,
          role TEXT NOT NULL CHECK(role IN ('utente','appassionato','admin')),
          active INTEGER NOT NULL DEFAULT 1,
          must_change INTEGER NOT NULL DEFAULT 0,
          totp_secret TEXT, totp_enabled INTEGER NOT NULL DEFAULT 0, totp_last INTEGER NOT NULL DEFAULT 0,
          fails INTEGER NOT NULL DEFAULT 0, locked_until REAL NOT NULL DEFAULT 0,
          sess_ver INTEGER NOT NULL DEFAULT 1,
          created TEXT DEFAULT CURRENT_TIMESTAMP, last_login TEXT);
        CREATE TABLE IF NOT EXISTS audit(
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT DEFAULT CURRENT_TIMESTAMP,
          user TEXT, ip TEXT, event TEXT, detail TEXT);
        CREATE TABLE IF NOT EXISTS passkeys(
          id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL,
          cred_id TEXT UNIQUE NOT NULL, pubkey BLOB NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0,
          name TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP, last_used TEXT);
        CREATE INDEX IF NOT EXISTS ix_pk_uid ON passkeys(uid);
        CREATE TABLE IF NOT EXISTS attempts(ip TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS prefs(uid INTEGER, k TEXT, v TEXT, PRIMARY KEY(uid, k));
        CREATE INDEX IF NOT EXISTS ix_att ON attempts(ip, ts);
        DELETE FROM audit WHERE id < (SELECT COALESCE(MAX(id),0) FROM audit) - 5000;
        """)
    try:
        os.chmod(_cfg["db"], 0o600)
    except OSError:
        pass


def load_secret(data_dir):
    """Chiave che firma i cookie di sessione: generata una volta e tenuta in un file riservato."""
    p = Path(data_dir) / "secret.key"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(48))
    return p.read_bytes()


def _ip():
    try:
        return request.remote_addr or "-"
    except RuntimeError:
        return "cli"


_LOG_EVENTI = {"login_fallito", "2fa_errato", "ip_bloccato", "cambio_password_negato", "account_bloccato"}


def audit(event, user=None, detail=""):
    if event in _LOG_EVENTI:      # letta da fail2ban (raspberry/05_fail2ban.sh): ip=… è l'indirizzo reale del client
        print(f"[SICUREZZA] {event} ip={_ip()} utente={str(user or '-')[:40]!r}", flush=True)
    try:
        with _db() as c:
            c.execute("INSERT INTO audit(user,ip,event,detail) VALUES(?,?,?,?)", (user, _ip(), event, str(detail)[:300]))
    except Exception:
        pass


def _by_name(name):
    with _db() as c:
        return c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()


def _by_id(uid):
    with _db() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


# ------------------------------------------------------------------ regole password / utenti
_BAD = ("password", "qwerty", "123456", "yugioh", "abcdef", "letmein", "admin")


def check_password(pw, username=""):
    if len(pw) < MIN_PW:
        return f"La password deve avere almeno {MIN_PW} caratteri."
    if len(pw) > 200:
        return "Password troppo lunga."
    low = pw.lower()
    if username and username.lower() in low:
        return "La password non deve contenere il nome utente."
    if any(b in low for b in _BAD) or len(set(pw)) < 6:
        return "Password troppo prevedibile: evita parole comuni e sequenze."
    return None


def check_username(name):
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,32}", name or ""):
        return "Nome utente: da 3 a 32 caratteri tra lettere, numeri, punto, trattino e underscore."
    return None


def temp_password(username=""):
    for _ in range(20):
        pw = secrets.token_urlsafe(12)
        if not check_password(pw, username):
            return pw
    raise RuntimeError("impossibile generare una password temporanea")


def create_user(username, password, role, must_change=False):
    err = check_username(username) or (None if role in ROLES else "Ruolo non valido.") or check_password(password, username)
    if err:
        raise ValueError(err)
    try:
        with _db() as c:
            return c.execute("INSERT INTO users(username,pw_hash,role,must_change) VALUES(?,?,?,?)",
                             (username, _ph.hash(password), role, 1 if must_change else 0)).lastrowid
    except sqlite3.IntegrityError:
        raise ValueError("Esiste già un utente con questo nome.")


def set_password(uid, password, must_change=False):
    with _db() as c:
        c.execute("UPDATE users SET pw_hash=?, must_change=?, fails=0, locked_until=0, sess_ver=sess_ver+1 WHERE id=?",
                  (_ph.hash(password), 1 if must_change else 0, uid))


# ------------------------------------------------------------------ preferenze personali (vista, ordine, base prezzi)
def pref_get(k, default=None):
    u = g.get("user")
    if not u or not u["id"]:
        return default
    with _db() as c:
        r = c.execute("SELECT v FROM prefs WHERE uid=? AND k=?", (u["id"], k)).fetchone()
    return r["v"] if r else default


def pref_set(k, v):
    u = g.get("user")
    if u and u["id"]:
        with _db() as c:
            c.execute("INSERT INTO prefs(uid,k,v) VALUES(?,?,?) ON CONFLICT(uid,k) DO UPDATE SET v=excluded.v", (u["id"], k, str(v)))


# ------------------------------------------------------------------ anti-forza bruta
def _ip_blocked():
    with _db() as c:
        c.execute("DELETE FROM attempts WHERE ts<?", (time.time() - IP_WIN,))
        n = c.execute("SELECT COUNT(*) FROM attempts WHERE ip=?", (_ip(),)).fetchone()[0]
    return n >= IP_MAX


def _fail(u):
    with _db() as c:
        c.execute("INSERT INTO attempts(ip,ts) VALUES(?,?)", (_ip(), time.time()))
        if u:
            fails = u["fails"] + 1
            if fails >= MAX_FAILS:
                c.execute("UPDATE users SET fails=0, locked_until=? WHERE id=?", (time.time() + LOCK_S, u["id"]))
            else:
                c.execute("UPDATE users SET fails=? WHERE id=?", (fails, u["id"]))
    if u and u["fails"] + 1 >= MAX_FAILS:
        audit("account_bloccato", u["username"], f"{LOCK_S // 60} minuti")


def _usable(u):
    return bool(u) and u["active"] and u["locked_until"] <= time.time()


# ------------------------------------------------------------------ TOTP
def _verify_totp(secret, code, last):
    """Restituisce il 'passo' del codice se valido e non già usato, altrimenti 0."""
    if not re.fullmatch(r"\d{6}", code or ""):
        return 0
    t = pyotp.TOTP(secret)
    now = int(time.time()) // 30
    for step in (now - 1, now, now + 1):
        if step > last and hmac.compare_digest(t.at(step * 30), code):
            return step
    return 0


def _qr_svg(uri):
    import qrcode, qrcode.image.svg
    buf = io.BytesIO()
    qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2).save(buf)
    s = buf.getvalue().decode()
    return s[s.index("<svg"):]


def _otp_uri(secret, username):
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name="Playing Card Catalog")


# ------------------------------------------------------------------ passkey (WebAuthn)
RP_NAME = "Playing Card Catalog"
PK_CHAL_S = 5 * 60


def pk_list(uid):
    with _db() as c:
        return c.execute("SELECT id,name,created,last_used FROM passkeys WHERE uid=? ORDER BY id", (uid,)).fetchall()


def has_factor(u):
    """True se l'utente ha già almeno un secondo fattore (app di autenticazione o passkey)."""
    return bool(u["totp_enabled"]) or bool(pk_list(u["id"]))


def _rp():
    """(rp_id, origine) del sito corrente; None se l'indirizzo non permette le passkey
    (servono un nome di dominio e HTTPS: un indirizzo come 192.168.x.x non va bene)."""
    host = request.host.rsplit(":", 1)[0] if not request.host.startswith("[") else ""
    if not host or re.fullmatch(r"[\d.]+", host) or ":" in host:
        return None
    if not (request.is_secure or host == "localhost"):
        return None
    return host, f"{'https' if request.is_secure else 'http'}://{request.host}"


def pk_available():
    return PK_LIB and _rp() is not None


def pk_why():
    """Perché le passkey non sono disponibili qui (testo per la pagina), oppure stringa vuota."""
    if not PK_LIB:
        return "la libreria delle passkey non è installata sul server (sulla Raspberry: pip install -r requirements.txt, poi riavvio)"
    if _rp():
        return ""
    host = request.host.rsplit(":", 1)[0]
    if re.fullmatch(r"[\d.]+", host) or ":" in host:
        return f"stai usando l'indirizzo {request.host}: le passkey servono il nome di dominio, apri il sito con il suo indirizzo https://"
    return (f"il server vede la connessione a {request.host} come non protetta (http): "
            "controlla che nginx passi l'intestazione X-Forwarded-Proto")


def _put_challenge(kind, chal):
    session["pkc"] = {"c": bytes_to_base64url(chal), "k": kind, "ts": time.time()}


def _take_challenge(kind):
    d = session.pop("pkc", None)
    if not d or d.get("k") != kind or time.time() - d.get("ts", 0) > PK_CHAL_S:
        return None
    return base64url_to_bytes(d["c"])


def _json_error(msg, code=400):
    return jsonify(error=msg), code


def _pk_actor(adding):
    """Chi sta chiamando: (utente, in_attesa). L'utente in attesa del secondo passaggio può registrare
    una passkey solo se non ha ancora alcun secondo fattore (primo collegamento obbligatorio)."""
    if g.get("user") and g.user.get("id"):
        u = _by_id(g.user["id"])
        return (u, False) if _usable(u) and not u["must_change"] else (None, False)
    u = _pre_user()
    if not u:
        return None, True
    if adding and has_factor(u):
        return None, True
    return u, True


@bp.route("/passkey/registra/opzioni", methods=["POST"])
def pk_reg_options():
    if not pk_available():
        return _json_error("Le passkey funzionano solo da un indirizzo https con nome di dominio.")
    u, _pre = _pk_actor(adding=True)
    if not u:
        return _json_error("Non autorizzato.", 401)
    rp_id, _o = _rp()
    exclude = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["cred_id"]))
               for r in _creds(u["id"])]
    opts = webauthn.generate_registration_options(
        rp_id=rp_id, rp_name=RP_NAME, user_name=u["username"], user_display_name=u["username"],
        user_id=str(u["id"]).encode(), exclude_credentials=exclude,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,      # serve per entrare senza scrivere il nome utente
            user_verification=UserVerificationRequirement.REQUIRED))
    _put_challenge("reg", opts.challenge)
    return current_json(options_to_json(opts))


def current_json(text):
    from flask import Response
    r = Response(text, mimetype="application/json")
    r.headers["Cache-Control"] = "no-store"
    return r


def _creds(uid):
    with _db() as c:
        return c.execute("SELECT * FROM passkeys WHERE uid=?", (uid,)).fetchall()


@bp.route("/passkey/registra/verifica", methods=["POST"])
def pk_reg_verify():
    if not pk_available():
        return _json_error("Passkey non disponibili su questo indirizzo.")
    u, pre = _pk_actor(adding=True)
    if not u:
        return _json_error("Non autorizzato.", 401)
    data = request.get_json(silent=True) or {}
    chal = _take_challenge("reg")
    if not chal or not isinstance(data.get("credential"), dict):
        return _json_error("Richiesta scaduta: riprova.")
    rp_id, origin = _rp()
    try:
        v = webauthn.verify_registration_response(
            credential=data["credential"], expected_challenge=chal, expected_rp_id=rp_id,
            expected_origin=origin, require_user_verification=True)
    except Exception:
        audit("passkey_errore", u["username"], "registrazione")
        return _json_error("Passkey non accettata (serve lo sblocco con Face ID, impronta o PIN).")
    name = re.sub(r"[^\w .,'()-]", "", str(data.get("name") or ""))[:40].strip() or "Passkey"
    try:
        with _db() as c:
            c.execute("INSERT INTO passkeys(uid,cred_id,pubkey,sign_count,name) VALUES(?,?,?,?,?)",
                      (u["id"], bytes_to_base64url(v.credential_id), v.credential_public_key, v.sign_count, name))
    except sqlite3.IntegrityError:
        return _json_error("Questa passkey è già registrata.")
    audit("passkey_aggiunta", u["username"], name)
    if pre:
        nxt = session["pre"].get("next", "")
        _open(_by_id(u["id"]))
        return jsonify(ok=True, next=_safe_next(nxt) or url_for("index"))
    return jsonify(ok=True)


def _pk_check(row, cred, chal):
    """Verifica la firma della passkey; restituisce il nuovo contatore, oppure None se non valida."""
    rp_id, origin = _rp()
    try:
        v = webauthn.verify_authentication_response(
            credential=cred, expected_challenge=chal, expected_rp_id=rp_id, expected_origin=origin,
            credential_public_key=bytes(row["pubkey"]), credential_current_sign_count=row["sign_count"],
            require_user_verification=True)
    except Exception:
        return None
    n = v.new_sign_count
    # contatore che non avanza (quando è in uso) = possibile copia della chiave
    if (n or row["sign_count"]) and n <= row["sign_count"]:
        return None
    return n


@bp.route("/passkey/accesso/opzioni", methods=["POST"])
def pk_login_options():
    """Due usi: dopo la password (solo le passkey di quell'utente) oppure 'direct' dalla pagina di accesso
    (senza nome utente né password: il dispositivo propone le passkey che ha per questo sito)."""
    if not pk_available():
        return _json_error("Passkey non disponibili su questo indirizzo.")
    direct = bool((request.get_json(silent=True) or {}).get("direct"))
    allow = None
    if not direct:
        u = _pre_user()
        rows = _creds(u["id"]) if u else []
        if not rows:
            return _json_error("Non autorizzato.", 401)
        allow = [PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["cred_id"])) for r in rows]
    rp_id, _o = _rp()
    opts = webauthn.generate_authentication_options(
        rp_id=rp_id, user_verification=UserVerificationRequirement.REQUIRED, allow_credentials=allow)
    _put_challenge("auth_direct" if direct else "auth", opts.challenge)
    return current_json(options_to_json(opts))


@bp.route("/passkey/accesso/verifica", methods=["POST"])
def pk_login_verify():
    if not pk_available():
        return _json_error("Passkey non disponibili su questo indirizzo.")
    data = request.get_json(silent=True) or {}
    direct = bool(data.get("direct"))
    pre = None if direct else _pre_user()
    if not direct and not pre:
        return _json_error("Sessione scaduta: rifai l'accesso.", 401)
    if _ip_blocked():
        audit("ip_bloccato")
        return _json_error("Troppi tentativi. Riprova tra qualche minuto.", 429)
    cred = data.get("credential")
    chal = _take_challenge("auth_direct" if direct else "auth")
    row, u, new_count = None, pre, None
    if chal and isinstance(cred, dict) and isinstance(cred.get("id"), str):
        with _db() as c:
            if direct:
                row = c.execute("SELECT * FROM passkeys WHERE cred_id=?", (cred["id"],)).fetchone()
            else:
                row = c.execute("SELECT * FROM passkeys WHERE uid=? AND cred_id=?", (pre["id"], cred["id"])).fetchone()
        if row:
            u = _by_id(row["uid"])
            handle = (cred.get("response") or {}).get("userHandle")
            if _usable(u) and (not handle or handle == bytes_to_base64url(str(u["id"]).encode())):
                new_count = _pk_check(row, cred, chal)
    if new_count is None or not _usable(u):
        _fail(u if _usable(u) else None)
        audit("login_fallito" if direct else "2fa_errato", (u["username"] if u else "passkey"))
        if not direct and u and not _usable(_by_id(u["id"])):
            session.clear()
        return _json_error("Passkey non valida o non riconosciuta da questo sito.", 401)
    with _db() as c:
        c.execute("UPDATE passkeys SET sign_count=?, last_used=CURRENT_TIMESTAMP WHERE id=?", (new_count, row["id"]))
    nxt = data.get("next", "") if direct else session["pre"].get("next", "")
    audit("passkey_accesso", u["username"], row["name"] or "")
    _open(_by_id(u["id"]))
    return jsonify(ok=True, next=_safe_next(nxt) or url_for("index"))


@bp.route("/account/passkey/elimina", methods=["POST"])
def passkey_delete():
    u = _by_id(g.user["id"])
    try:
        _ph.verify(u["pw_hash"], request.form.get("current", ""))
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        flash("Password non corretta.")
        return redirect(url_for("auth.account"))
    pid = request.form.get("id", type=int)
    rows = pk_list(u["id"])
    if not any(r["id"] == pid for r in rows):
        flash("Passkey non trovata.")
    elif u["role"] in TOTP_REQUIRED and not u["totp_enabled"] and len(rows) <= 1:
        flash("È la tua unica verifica in due passaggi: aggiungine prima un'altra (passkey o app di autenticazione).")
    else:
        with _db() as c:
            c.execute("DELETE FROM passkeys WHERE id=? AND uid=?", (pid, u["id"]))
        audit("passkey_eliminata", u["username"])
        flash("Passkey eliminata.")
    return redirect(url_for("auth.account"))


# ------------------------------------------------------------------ sessione
def can(role):
    u = g.get("user")
    return bool(u) and RANK[u["role"]] >= RANK[role]


def _safe_next(n):
    n = n or ""
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n and not n.startswith("/login") else ""


def _finish(u, nxt=""):
    _open(u)
    return redirect(_safe_next(nxt) or url_for("index"))


def _open(u):
    session.clear()
    session.permanent = True
    now = int(time.time())
    session.update(uid=u["id"], sv=u["sess_ver"], t0=now, ts=now)
    with _db() as c:
        c.execute("UPDATE users SET fails=0, locked_until=0, last_login=CURRENT_TIMESTAMP WHERE id=?", (u["id"],))
    audit("login", u["username"])


def _pre_user():
    pre = session.get("pre")
    if not pre or time.time() - pre.get("ts", 0) > PRE_S:
        return None
    u = _by_id(pre["uid"])
    return u if _usable(u) else None


def _same_origin():
    o = request.headers.get("Origin") or request.headers.get("Referer")
    return bool(o) and urlsplit(o).netloc == request.host


def _wants_json():
    return request.path.startswith("/api/") or request.path.endswith("/status") or \
        "application/json" in request.headers.get("Accept", "")


class _Sessione(SecureCookieSessionInterface):
    """Cookie 'Secure' solo quando la richiesta arriva in HTTPS (da internet, via nginx);
    in rete locale su http://IP:porta resterebbe altrimenti scartato dal browser."""
    def get_cookie_secure(self, app):
        return request.is_secure or _cfg["secure"]


def init_app(app):
    app.register_blueprint(bp)
    app.session_interface = _Sessione()
    app.config.update(
        SESSION_COOKIE_NAME="ygo_session",       # nome proprio: non si scontra con altre app sullo stesso indirizzo
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=ABS_S,
        MAX_CONTENT_LENGTH=int(os.environ.get("YGO_MAX_UPLOAD_MB", "800")) * 1024 * 1024)
    app.before_request(_guard)
    app.after_request(_headers)
    app.context_processor(lambda: {
        "user": g.get("user"), "ROLE_LABEL": ROLE_LABEL, "can": can, "AUTH_ON": _cfg["enabled"],
        "TWOFA_OFF": _cfg.get("twofa_off", False), "pk_why": pk_why})
    for code, msg in ((403, "Non hai i permessi per questa operazione."), (404, "Pagina non trovata."),
                      (413, "File troppo grande."), (429, "Troppe richieste: riprova tra poco.")):
        app.register_error_handler(code, lambda e, code=code, msg=msg: (render_template("errore.html", code=code, msg=msg), code))


def _guard():
    g.user = None
    if not _cfg["enabled"]:
        g.user = {"id": 0, "username": "locale", "role": "admin", "must_change": 0, "totp_enabled": 0}
        return
    ep = request.endpoint
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not _same_origin():
        audit("origine_non_valida", None, request.path)
        abort(403)
    uid = session.get("uid")
    if uid:
        now = time.time()
        u = _by_id(uid)
        if (not u or not u["active"] or u["sess_ver"] != session.get("sv")
                or now - session.get("ts", 0) > IDLE_S or now - session.get("t0", 0) > ABS_S):
            session.clear()
        else:
            g.user = dict(u)
            session["ts"] = int(now)
    if ep is None or ep in PUBLIC:
        return
    if not g.user:
        if _wants_json():
            return jsonify(error="non autenticato"), 401
        if request.method == "GET":
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
        return redirect(url_for("auth.login"))
    if g.user["must_change"] and ep not in ("auth.account_password", "auth.logout", "auth.account"):
        flash("Devi scegliere una nuova password prima di continuare.")
        return redirect(url_for("auth.account"))
    if RANK[g.user["role"]] < RANK[POLICY.get(ep, "admin")]:
        audit("accesso_negato", g.user["username"], f"{ep}")
        abort(403)


def _headers(resp):
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    h.setdefault("Content-Security-Policy",
                 "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                 "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                 "base-uri 'self'; form-action 'self'")
    if request.is_secure or _cfg["secure"]:
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    if resp.mimetype == "text/html":
        h["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------------------ pagine di accesso
@bp.route("/healthz")
def healthz():
    return "ok", 200, {"Content-Type": "text/plain", "Cache-Control": "no-store"}


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("index"))
    nxt = request.values.get("next", "")
    if request.method == "POST":
        if _ip_blocked():
            audit("ip_bloccato")
            return render_template("login.html", error="Troppi tentativi da questo indirizzo. Riprova tra qualche minuto.", next=nxt), 429
        username = request.form.get("username", "").strip()[:64]
        pw = request.form.get("password", "")[:256]
        u = _by_name(username)
        ok = False
        try:
            _ph.verify(u["pw_hash"] if _usable(u) else _DUMMY, pw)
            ok = _usable(u)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            ok = False
        if not ok:
            _fail(u if _usable(u) else None)
            audit("login_fallito", username)
            return render_template("login.html", error="Credenziali non valide, oppure account temporaneamente bloccato.", next=nxt), 401
        if _ph.check_needs_rehash(u["pw_hash"]):
            with _db() as c:
                c.execute("UPDATE users SET pw_hash=? WHERE id=?", (_ph.hash(pw), u["id"]))
        hf = has_factor(u)
        if hf or u["role"] in TOTP_REQUIRED:
            session.clear()
            session["pre"] = {"uid": u["id"], "ts": time.time(), "next": _safe_next(nxt)}
            return redirect(url_for("auth.login_2fa" if hf else "auth.setup_2fa"))
        return _finish(u, nxt)
    return render_template("login.html", error=None, next=nxt)


@bp.route("/login/2fa", methods=["GET", "POST"])
def login_2fa():
    u = _pre_user()
    if not u or not has_factor(u):
        return redirect(url_for("auth.login"))
    ctx = dict(setup=False, has_totp=bool(u["totp_enabled"]), npk=len(pk_list(u["id"])), pk_ok=pk_available())
    if request.method == "POST":
        if not u["totp_enabled"]:
            return redirect(url_for("auth.login_2fa"))
        if _ip_blocked():
            return render_template("totp.html", error="Troppi tentativi. Riprova tra qualche minuto.", **ctx), 429
        step = _verify_totp(u["totp_secret"], re.sub(r"\D", "", request.form.get("code", "")), u["totp_last"])
        if step:
            with _db() as c:
                c.execute("UPDATE users SET totp_last=? WHERE id=?", (step, u["id"]))
            return _finish(u, session["pre"].get("next", ""))
        _fail(u)
        audit("2fa_errato", u["username"])
        if not _usable(_by_id(u["id"])):
            session.clear()
            return redirect(url_for("auth.login"))
        return render_template("totp.html", error="Codice non valido.", **ctx), 401
    return render_template("totp.html", error=None, **ctx)


@bp.route("/login/2fa/setup", methods=["GET", "POST"])
def setup_2fa():
    """Primo collegamento dell'app di autenticazione (obbligatorio per appassionato e admin)."""
    u = _pre_user()
    if not u or has_factor(u):
        return redirect(url_for("auth.login"))
    pre = session["pre"]
    secret = pre.setdefault("secret", pyotp.random_base32())
    session["pre"] = pre
    error = None
    if request.method == "POST":
        step = _verify_totp(secret, re.sub(r"\D", "", request.form.get("code", "")), 0)
        if step:
            with _db() as c:
                c.execute("UPDATE users SET totp_secret=?, totp_enabled=1, totp_last=? WHERE id=?", (secret, step, u["id"]))
            audit("2fa_attivata", u["username"])
            return _finish(_by_id(u["id"]), pre.get("next", ""))
        _fail(u)
        error = "Codice non valido: controlla l'ora del telefono e riprova."
    return render_template("totp.html", error=error, setup=True, secret=secret, pk_ok=pk_available(),
                           qr=_qr_svg(_otp_uri(secret, u["username"])))


@bp.route("/logout", methods=["POST"])
def logout():
    audit("logout", g.user["username"] if g.get("user") else None)
    session.clear()
    return redirect(url_for("auth.login"))


# ------------------------------------------------------------------ account personale
@bp.route("/account")
def account():
    u = _by_id(g.user["id"]) if g.user.get("id") else None
    return render_template("account.html", pks=pk_list(u["id"]) if u else [], pk_ok=pk_available(),
                           pk_lib=PK_LIB, required=(g.user["role"] in TOTP_REQUIRED))


@bp.route("/account/password", methods=["POST"])
def account_password():
    u = _by_id(g.user["id"])
    cur, new, new2 = (request.form.get(k, "") for k in ("current", "new", "new2"))
    try:
        _ph.verify(u["pw_hash"], cur)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        _fail(u)
        audit("cambio_password_negato", u["username"])
        flash("La password attuale non è corretta.")
        return redirect(url_for("auth.account"))
    err = check_password(new, u["username"]) or (None if new == new2 else "Le due nuove password non coincidono.") \
        or ("La nuova password deve essere diversa dalla precedente." if cur == new else None)
    if err:
        flash(err)
        return redirect(url_for("auth.account"))
    set_password(u["id"], new)
    audit("password_cambiata", u["username"])
    u = _by_id(u["id"])
    session["sv"] = u["sess_ver"]       # questa sessione resta valida, le altre no
    flash("Password cambiata.")
    return redirect(url_for("index"))


@bp.route("/account/2fa", methods=["GET", "POST"])
def account_2fa():
    """Attivazione volontaria della 2FA per chi non la deve già avere."""
    u = _by_id(g.user["id"])
    if u["totp_enabled"]:
        return redirect(url_for("auth.account"))
    secret = session.setdefault("enroll", pyotp.random_base32())
    if u["must_change"]:
        return redirect(url_for("auth.account"))
    error = None
    if request.method == "POST":
        step = _verify_totp(secret, re.sub(r"\D", "", request.form.get("code", "")), 0)
        if step:
            with _db() as c:
                c.execute("UPDATE users SET totp_secret=?, totp_enabled=1, totp_last=? WHERE id=?", (secret, step, u["id"]))
            session.pop("enroll", None)
            audit("2fa_attivata", u["username"])
            flash("Verifica in due passaggi attivata.")
            return redirect(url_for("auth.account"))
        error = "Codice non valido."
    return render_template("totp.html", error=error, setup=True, secret=secret,
                           qr=_qr_svg(_otp_uri(secret, u["username"])), account=True, pk_ok=False)


@bp.route("/account/2fa/off", methods=["POST"])
def account_2fa_off():
    u = _by_id(g.user["id"])
    if u["role"] in TOTP_REQUIRED and not pk_list(u["id"]):
        flash("Per il tuo ruolo la verifica è obbligatoria: aggiungi prima una passkey, poi potrai togliere l'app.")
        return redirect(url_for("auth.account"))
    try:
        _ph.verify(u["pw_hash"], request.form.get("current", ""))
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        flash("Password non corretta.")
        return redirect(url_for("auth.account"))
    with _db() as c:
        c.execute("UPDATE users SET totp_enabled=0, totp_secret=NULL, totp_last=0 WHERE id=?", (u["id"],))
    audit("2fa_disattivata", u["username"])
    flash("Verifica in due passaggi disattivata.")
    return redirect(url_for("auth.account"))


# ------------------------------------------------------------------ amministrazione
def _admins_left(excluding=None):
    with _db() as c:
        return c.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1 AND id<>?", (excluding or 0,)).fetchone()[0]


@bp.route("/admin/utenti", methods=["GET", "POST"])
def users():
    temp = None
    if request.method == "POST":
        act = request.form.get("action", "")
        uid = int(request.form.get("id") or 0)
        t = _by_id(uid) if uid else None
        me = g.user["id"]
        try:
            if act == "create":
                name, role = request.form.get("username", "").strip(), request.form.get("role", "")
                pw = temp_password(name)
                create_user(name, pw, role, must_change=True)
                audit("utente_creato", g.user["username"], f"{name} ({role})")
                temp = (name, pw)
            elif not t:
                raise ValueError("Utente non trovato.")
            elif act == "toggle":
                if t["id"] == me or (t["role"] == "admin" and t["active"] and not _admins_left(t["id"])):
                    raise ValueError("Non puoi disattivare te stesso né l'ultimo amministratore.")
                with _db() as c:
                    c.execute("UPDATE users SET active=1-active, sess_ver=sess_ver+1, fails=0, locked_until=0 WHERE id=?", (uid,))
                audit("utente_attivato_disattivato", g.user["username"], t["username"])
            elif act == "role":
                role = request.form.get("role", "")
                if role not in ROLES:
                    raise ValueError("Ruolo non valido.")
                if t["id"] == me or (t["role"] == "admin" and role != "admin" and not _admins_left(t["id"])):
                    raise ValueError("Non puoi cambiare il tuo ruolo né quello dell'ultimo amministratore.")
                with _db() as c:
                    c.execute("UPDATE users SET role=?, sess_ver=sess_ver+1 WHERE id=?", (role, uid))
                audit("ruolo_cambiato", g.user["username"], f"{t['username']} -> {role}")
                flash(f"Ruolo di {t['username']}: {ROLE_LABEL[role]}. " +
                      ("Dovrà attivare la verifica in due passaggi al prossimo accesso." if role in TOTP_REQUIRED and not has_factor(t) else ""))
            elif act == "reset_pw":
                pw = temp_password(t["username"])
                set_password(uid, pw, must_change=True)
                audit("password_azzerata", g.user["username"], t["username"])
                temp = (t["username"], pw)
            elif act == "reset_2fa":
                with _db() as c:
                    c.execute("UPDATE users SET totp_enabled=0, totp_secret=NULL, totp_last=0, sess_ver=sess_ver+1 WHERE id=?", (uid,))
                    c.execute("DELETE FROM passkeys WHERE uid=?", (uid,))
                audit("2fa_azzerata", g.user["username"], t["username"])
                flash(f"2FA di {t['username']} azzerata: la reimposterà al prossimo accesso.")
            elif act == "unlock":
                with _db() as c:
                    c.execute("UPDATE users SET fails=0, locked_until=0 WHERE id=?", (uid,))
                audit("sbloccato", g.user["username"], t["username"])
            elif act == "delete":
                if t["id"] == me or (t["role"] == "admin" and t["active"] and not _admins_left(t["id"])):
                    raise ValueError("Non puoi eliminare te stesso né l'ultimo amministratore.")
                with _db() as c:
                    c.execute("DELETE FROM users WHERE id=?", (uid,))
                    c.execute("DELETE FROM prefs WHERE uid=?", (uid,))
                    c.execute("DELETE FROM passkeys WHERE uid=?", (uid,))
                audit("utente_eliminato", g.user["username"], t["username"])
        except ValueError as e:
            flash(str(e))
    with _db() as c:
        rows = c.execute("SELECT *, (SELECT COUNT(*) FROM passkeys WHERE uid=users.id) AS npk "
                         "FROM users ORDER BY role='admin' DESC, username").fetchall()
    return render_template("users.html", rows=rows, roles=ROLES, temp=temp, now=time.time())


@bp.route("/admin/registro")
def audit_log():
    with _db() as c:
        rows = c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 300").fetchall()
    return render_template("audit.html", rows=rows)
