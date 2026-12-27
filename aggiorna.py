"""Pagina «Sistema» (solo amministratore): aggiornamento del codice da GitHub e riavvio del servizio.

Funziona solo sulla Raspberry, dove la cartella dell'app è collegata al repository GitHub
(raspberry/10_collega_github.sh) e il servizio gira sotto systemd con Restart=on-failure.
Il riavvio non usa sudo: il servizio si chiude con un codice di errore e systemd lo rimette in piedi
(un normale «systemctl stop» invece lo ferma davvero).

I dati (data/: database, utenti, immagini) non sono tracciati da git e non vengono mai toccati dall'aggiornamento.
Qui c'è anche il BACKUP COMPLETO di data/ (un unico .zip da scaricare) e il RIPRISTINO da uno di questi zip.
"""
import hashlib, json, os, re, shutil, sqlite3, subprocess, tempfile, threading, time, zipfile
from pathlib import Path

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, send_file, url_for

import auth

bp = Blueprint("sistema", __name__)
_cfg = {"base": None, "data": None}
_lock = threading.Lock()
_job = {"attivo": False, "passi": [], "esito": None}
_lock_dati = threading.Lock()          # un solo backup/ripristino alla volta

GIT_TIMEOUT = 90
PIP_TIMEOUT = 300
BACKUP_APP = "playing-card-catalog"
BACKUP_INFO = "BACKUP_INFO.json"
PASSWORD_MIN = 10                       # lunghezza minima della password del backup
COPIE_SICUREZZA = 3                     # quante copie «prima_ripristino_*.zip» tenere in data/backups/
NON_COMPRIMERE = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".zip", ".gz"}
RX_VERSIONE = re.compile(r'VERSIONE\s*=\s*"([\d.]+)"')


def init_app(app, base_dir, data_dir):
    _cfg.update(base=Path(base_dir), data=Path(data_dir))
    app.register_blueprint(bp)
    app.context_processor(lambda: {"APP_VERSION": versione()})


# ------------------------------------------------------------------ utilità
def versione(testo=None):
    try:
        t = testo if testo is not None else (_cfg["base"] / "version.py").read_text(encoding="utf-8")
        m = RX_VERSIONE.search(t)
        return m.group(1) if m else "?"
    except OSError:
        return "?"


def _pulisci(s):
    """Toglie eventuali token dai messaggi (https://TOKEN@github.com/...)."""
    return re.sub(r"(https?://)[^@/\s]+@", r"\1***@", s or "")


def _git(*args, timeout=GIT_TIMEOUT):
    r = subprocess.run(["git", *args], cwd=_cfg["base"], capture_output=True, text=True, timeout=timeout)
    return r.returncode, _pulisci((r.stdout or "") + (r.stderr or "")).strip()


def sotto_systemd():
    return bool(os.environ.get("INVOCATION_ID"))


def repo_collegato():
    return (_cfg["base"] / ".git").is_dir()


def _file_esito():
    return _cfg["data"] / "aggiornamento.json"


def _leggi_esito():
    try:
        return json.loads(_file_esito().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _scrivi_esito(ok, messaggio, v_prima, v_dopo):
    try:
        _file_esito().write_text(json.dumps({
            "ok": ok, "messaggio": messaggio, "da": v_prima, "a": v_dopo,
            "quando": time.strftime("%d/%m/%Y %H:%M:%S")}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _hash_requirements():
    try:
        return hashlib.sha256((_cfg["base"] / "requirements.txt").read_bytes()).hexdigest()
    except OSError:
        return ""


def _passo(testo):
    _job["passi"].append(testo)


def _esci_per_riavvio(ritardo=1.5):
    """Chiude il processo dopo che la risposta HTTP è partita: systemd (Restart=on-failure) lo riavvia."""
    def _f():
        time.sleep(ritardo)
        os._exit(3)
    threading.Thread(target=_f, daemon=True).start()


# ------------------------------------------------------------------ operazioni
def controlla():
    """git fetch e confronto con origin/main. Restituisce un dizionario per la pagina."""
    if not repo_collegato():
        return {"ok": False, "errore": "La cartella non è collegata a GitHub (esegui raspberry/10_collega_github.sh)."}
    try:
        rc, out = _git("fetch", "-q", "origin", "main")
        if rc:
            return {"ok": False, "errore": f"Non riesco a contattare GitHub: {out[:300]}"}
        _, n = _git("rev-list", "--count", "HEAD..origin/main")
        _, log = _git("log", "--format=%s", "HEAD..origin/main")
        rc, testo = _git("show", "origin/main:version.py")
        remota = versione(testo) if rc == 0 else "?"
        _, indietro_locale = _git("rev-list", "--count", "origin/main..HEAD")
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return {"ok": False, "errore": "git non risponde o non è installato." if isinstance(e, FileNotFoundError)
                else "GitHub non ha risposto in tempo."}
    n = int(n or 0)
    return {"ok": True, "da_scaricare": n, "novita": [r for r in log.splitlines() if r][:15],
            "versione_remota": remota, "versione_locale": versione(),
            "anomalia": bool(int(indietro_locale or 0))}


def _esegui_aggiornamento(utente):
    v0 = versione()
    try:
        _passo("Scarico le novità da GitHub…")
        rc, out = _git("fetch", "-q", "origin", "main")
        if rc:
            raise RuntimeError(f"fetch non riuscito: {out[:300]}")
        h0 = _hash_requirements()
        rc, out = _git("pull", "--ff-only", "origin", "main")
        if rc:
            raise RuntimeError("Le modifiche locali sul server impediscono l'aggiornamento (o la storia è divergente). "
                               f"Dettagli: {out[:300]}")
        _, ultima = _git("log", "-1", "--format=%s")
        v1 = versione()
        _passo(f"Codice aggiornato ({v0} → {v1}). Ultima modifica: {ultima[:120]}")
        if _hash_requirements() != h0:
            _passo("Le librerie sono cambiate: le installo (può richiedere un minuto)…")
            py = _cfg["base"] / ".venv" / "bin" / "python"
            r = subprocess.run([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                                "-r", "requirements.txt"], cwd=_cfg["base"], capture_output=True, text=True,
                               timeout=PIP_TIMEOUT)
            if r.returncode:
                raise RuntimeError("Installazione delle librerie non riuscita: " + _pulisci(r.stderr)[-300:])
            _passo("Librerie installate.")
        ok, msg = True, f"Aggiornato dalla versione {v0} alla {v1}." if v0 != v1 else "Codice già allineato."
        _scrivi_esito(ok, msg, v0, v1)
        auth.audit("aggiornamento_codice", utente, f"{v0} -> {v1}")
        _job["esito"] = {"ok": True, "messaggio": msg, "riavvio": sotto_systemd()}
        if sotto_systemd():
            _passo("Riavvio il servizio: la pagina torna disponibile tra pochi secondi.")
            _esci_per_riavvio()
    except Exception as e:
        msg = _pulisci(str(e))
        _scrivi_esito(False, msg, v0, versione())
        auth.audit("aggiornamento_fallito", utente, msg[:200])
        _job["esito"] = {"ok": False, "messaggio": msg, "riavvio": False}
    finally:
        _job["attivo"] = False


# ------------------------------------------------------------------ backup e ripristino dei dati
def _escluso_top(nome):
    """Voci di data/ che NON fanno parte del backup: le copie già fatte, i file di lavoro, l'esito aggiornamenti."""
    return nome in ("backups", "aggiornamento.json") or nome.startswith((".tmp", ".ripristino"))


def _file_dati(data):
    """[(percorso assoluto, nome relativo con /)] dei file di data/ da salvare (niente link simbolici né -wal/-shm)."""
    out = []
    for root, dirs, files in os.walk(data):
        rel = Path(root).relative_to(data)
        if str(rel) == ".":
            dirs[:] = sorted(d for d in dirs if not _escluso_top(d))
            files = [f for f in files if not _escluso_top(f)]
        for f in sorted(files):
            ab = Path(root) / f
            if ab.is_symlink() or not ab.is_file() or f.endswith(("-wal", "-shm", "-journal")):
                continue
            out.append((ab, (rel / f).as_posix()))
    return out


def dimensioni():
    """(byte dei dati da salvare, byte liberi sul disco)."""
    data = _cfg["data"]
    tot = 0
    for ab, _ in _file_dati(data):
        try:
            tot += ab.stat().st_size
        except OSError:
            pass
    return tot, shutil.disk_usage(data).free


def _pz():
    try:
        import pyzipper
        return pyzipper
    except ImportError:
        raise RuntimeError("Manca la libreria pyzipper: aggiorna il codice dalla pagina Sistema.")


def _apri_zip(percorso, password, modo="r"):
    """Zip cifrato AES-256 (apribile anche con 7-Zip, Keka, The Unarchiver…; non con l'Utility Archivio di macOS)."""
    pz = _pz()
    if modo == "r":
        z = pz.AESZipFile(percorso)
    else:
        z = pz.AESZipFile(percorso, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6,
                          encryption=pz.WZ_AES, strict_timestamps=False)
        z.setencryption(pz.WZ_AES, nbits=256)
    z.setpassword(password.encode("utf-8"))
    return z


def _password_valida(pw, conferma=None):
    if len(pw or "") < PASSWORD_MIN:
        return f"La password del backup deve avere almeno {PASSWORD_MIN} caratteri."
    if conferma is not None and pw != conferma:
        return "Le due password non coincidono."
    return None


def crea_zip(dest, data, password):
    """Scrive in `dest` (percorso o file aperto in 'wb') il backup completo di data/, cifrato con `password`.
    I database SQLite sono copiati con l'API di backup, quindi coerenti anche mentre il sito lavora."""
    files = _file_dati(data)
    info = {"app": BACKUP_APP, "versione": versione(), "creato": time.strftime("%Y-%m-%d %H:%M:%S"),
            "file": len(files)}
    with tempfile.TemporaryDirectory(dir=data, prefix=".tmp_backup_") as tmp:
        with _apri_zip(dest, password, "w") as z:
            for i, (ab, rel) in enumerate(files):
                sorgente = ab
                if rel.endswith(".db"):
                    sorgente = Path(tmp) / f"{i}.db"
                    s = sqlite3.connect(ab); d = sqlite3.connect(sorgente)
                    try:
                        s.backup(d)
                    finally:
                        d.close(); s.close()
                tipo = zipfile.ZIP_STORED if ab.suffix.lower() in NON_COMPRIMERE else zipfile.ZIP_DEFLATED
                z.write(sorgente, rel, compress_type=tipo)
            z.writestr(BACKUP_INFO, json.dumps(info, ensure_ascii=False))
    return info


def _valida_zip(percorso, password):
    """Controlli rapidi (senza estrarre). Solleva ValueError con un messaggio chiaro. Restituisce (info, byte totali)."""
    try:
        z = _apri_zip(percorso, password)
    except RuntimeError:
        raise
    except Exception:          # BadZipFile di zipfile o di pyzipper, file illeggibile…
        raise ValueError("Il file non è uno zip valido.")
    with z:
        nomi = set(z.namelist())
        if BACKUP_INFO not in nomi:
            raise ValueError("Non è un backup di questo catalogo (manca " + BACKUP_INFO + ").")
        try:
            info = json.loads(z.read(BACKUP_INFO))
            assert info.get("app") == BACKUP_APP
        except RuntimeError:
            raise ValueError("Password del backup errata.")
        except Exception:
            raise ValueError("Non è un backup di questo catalogo (intestazione non riconosciuta).")
        tot = 0
        for i in z.infolist():
            n = i.filename
            parti = n.split("/")
            if n.startswith("/") or "\\" in n or ".." in parti or re.match(r"^[A-Za-z]:", n):
                raise ValueError(f"Percorso non ammesso nello zip: {n[:80]!r}")
            if (i.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Lo zip contiene collegamenti simbolici: non è un backup valido.")
            if n != BACKUP_INFO and _escluso_top(parti[0]):
                raise ValueError(f"Lo zip contiene una voce non ammessa: {parti[0]!r}.")
            tot += i.file_size
        for necessario in ("collezione.db", "utenti.db"):
            if necessario not in nomi:
                raise ValueError(f"Nel backup manca {necessario}: non lo ripristino per non lasciare il sito inutilizzabile.")
    return info, tot


def _rimuovi(p):
    p = Path(p)
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p, ignore_errors=True)
    else:
        p.unlink(missing_ok=True)


def _esegui_ripristino(utente, percorso_zip, password):
    data = _cfg["data"]
    lavoro = data / ".ripristino_tmp"
    nuovo, vecchio = lavoro / "nuovo", lavoro / "vecchio"
    v0 = versione()
    try:
        _passo("Controllo l'integrità dello zip…")
        with _apri_zip(percorso_zip, password) as z:
            if z.testzip():
                raise RuntimeError("Lo zip è danneggiato (controllo CRC non superato).")
            info, tot = _valida_zip(percorso_zip, password)
            attuali, liberi = dimensioni()
            if liberi < tot + attuali // 2 + 50 * 2**20:
                raise RuntimeError("Spazio sul disco insufficiente per il ripristino.")
            _passo(f"Backup del {info.get('creato', '?')} (versione {info.get('versione', '?')}): estraggo i file…")
            nuovo.mkdir(parents=True)
            for i in z.infolist():
                if i.filename != BACKUP_INFO:
                    z.extract(i, nuovo)
        for f in nuovo.rglob("*"):
            if f.is_file() and (f.suffix == ".db" or f.name == "secret.key"):
                os.chmod(f, 0o600)
        _passo("Controllo i database del backup…")
        for f in nuovo.rglob("*.db"):
            c = sqlite3.connect(f)
            try:
                if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError(f"Il database {f.name} nel backup è danneggiato.")
                if f.name == "utenti.db" and not c.execute(
                        "SELECT 1 FROM users WHERE role='admin' AND active=1 LIMIT 1").fetchone():
                    raise RuntimeError("Il backup non contiene alcun amministratore attivo: dopo il ripristino nessuno potrebbe entrare.")
            finally:
                c.close()
        _passo("Salvo una copia di sicurezza dello stato attuale (data/backups)…")
        (data / "backups").mkdir(exist_ok=True)
        sicurezza = data / "backups" / f"prima_ripristino_{time.strftime('%Y%m%d_%H%M%S')}.zip"
        crea_zip(sicurezza, data, password)
        for vecchia in sorted((data / "backups").glob("prima_ripristino_*.zip"))[:-COPIE_SICUREZZA]:
            vecchia.unlink(missing_ok=True)
        _passo("Sostituisco i dati…")
        spostati, portati = [], []
        try:
            vecchio.mkdir()
            for e in list(data.iterdir()):
                if _escluso_top(e.name):
                    continue
                shutil.move(str(e), str(vecchio / e.name)); spostati.append(e.name)
            for e in list(nuovo.iterdir()):
                if (data / e.name).exists():
                    _rimuovi(data / e.name)
                shutil.move(str(e), str(data / e.name)); portati.append(e.name)
        except Exception:
            for n in portati:
                _rimuovi(data / n)
            for n in spostati:
                _rimuovi(data / n)
                shutil.move(str(vecchio / n), str(data / n))
            raise
        shutil.rmtree(lavoro, ignore_errors=True)
        msg = f"Dati ripristinati dal backup del {info.get('creato', '?')}. Copia dello stato precedente: backups/{sicurezza.name}."
        _scrivi_esito(True, msg, v0, versione())
        auth.audit("ripristino_dati", utente, f"backup {info.get('creato', '?')}")
        _job["esito"] = {"ok": True, "messaggio": msg, "riavvio": sotto_systemd()}
        if sotto_systemd():
            _passo("Riavvio il servizio per caricare i nuovi dati: dovrai accedere di nuovo.")
            _esci_per_riavvio()
    except Exception as e:
        msg = _pulisci(str(e))
        shutil.rmtree(lavoro, ignore_errors=True)
        auth.audit("ripristino_fallito", utente, msg[:200])
        _job["esito"] = {"ok": False, "messaggio": msg.rstrip(". ") + ". I dati attuali non sono stati modificati.", "riavvio": False}
    finally:
        Path(percorso_zip).unlink(missing_ok=True)
        shutil.rmtree(lavoro / "nuovo", ignore_errors=True)
        _job["attivo"] = False
        _lock_dati.release()


# ------------------------------------------------------------------ pagine
@bp.route("/admin/sistema")
def pagina():
    dati, liberi = dimensioni()
    return render_template("sistema.html", versione=versione(), collegato=repo_collegato(),
                           systemd=sotto_systemd(), esito=_leggi_esito(),
                           dati_mb=round(dati / 2**20, 1), liberi_mb=round(liberi / 2**20), pw_min=PASSWORD_MIN)


@bp.route("/admin/sistema/backup", methods=["POST"])
def api_backup():
    """Crea lo zip di tutta la cartella dati e lo manda al browser (download)."""
    utente = g.user["username"] if g.get("user") else None
    data = _cfg["data"]
    pw = request.form.get("password", "")
    errore = _password_valida(pw, request.form.get("conferma_password", ""))
    if errore:
        flash(errore)
        return redirect(url_for("sistema.pagina"))
    if not _lock_dati.acquire(blocking=False):
        flash("Un backup o un ripristino è già in corso: riprova tra poco.")
        return redirect(url_for("sistema.pagina"))
    try:
        dati, liberi = dimensioni()
        if liberi < dati + 50 * 2**20:
            flash("Spazio sul disco insufficiente per preparare il backup.")
            return redirect(url_for("sistema.pagina"))
        tmp = tempfile.TemporaryFile(dir=data, prefix=".tmp_dl_")      # sparisce da solo quando il download finisce
        try:
            info = crea_zip(tmp, data, pw)
        except Exception as e:
            tmp.close()
            auth.audit("backup_fallito", utente, _pulisci(str(e))[:200])
            flash("Backup non riuscito: " + _pulisci(str(e))[:200])
            return redirect(url_for("sistema.pagina"))
    finally:
        _lock_dati.release()
    tmp.seek(0)
    auth.audit("backup_scaricato", utente, f"{info['file']} file")
    nome = f"playing_card_catalog_backup_{time.strftime('%Y%m%d_%H%M%S')}.zip"
    resp = send_file(tmp, mimetype="application/zip", as_attachment=True, download_name=nome)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/admin/sistema/ripristina", methods=["POST"])
def api_ripristina():
    """Riceve uno zip di backup e lo ripristina in background (stato su /admin/sistema/stato)."""
    if request.form.get("conferma", "").strip() != "RIPRISTINA":
        return jsonify(ok=False, errore="Per confermare scrivi RIPRISTINA nel campo apposito."), 400
    pw = request.form.get("password", "")
    if not pw:
        return jsonify(ok=False, errore="Inserisci la password del backup."), 400
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(ok=False, errore="Scegli il file zip del backup."), 400
    if _job["attivo"] or not _lock_dati.acquire(blocking=False):
        return jsonify(ok=False, errore="Un'operazione è già in corso."), 409
    data = _cfg["data"]
    lavoro = data / ".ripristino_tmp"
    try:
        shutil.rmtree(lavoro, ignore_errors=True)
        lavoro.mkdir(parents=True)
        percorso = lavoro / "caricato.zip"
        f.save(percorso)
        _valida_zip(percorso, pw)
    except ValueError as e:
        shutil.rmtree(lavoro, ignore_errors=True)
        _lock_dati.release()
        return jsonify(ok=False, errore=str(e)), 400
    except Exception as e:
        shutil.rmtree(lavoro, ignore_errors=True)
        _lock_dati.release()
        return jsonify(ok=False, errore="Caricamento non riuscito: " + _pulisci(str(e))[:200]), 500
    _job.update(attivo=True, passi=[], esito=None)
    utente = g.user["username"] if g.get("user") else None
    auth.audit("ripristino_avviato", utente, f.filename[:80])
    threading.Thread(target=_esegui_ripristino, args=(utente, percorso, pw), daemon=True).start()
    return jsonify(ok=True)


@bp.route("/admin/sistema/controlla", methods=["POST"])
def api_controlla():
    return jsonify(controlla())


@bp.route("/admin/sistema/aggiorna", methods=["POST"])
def api_aggiorna():
    if not repo_collegato():
        return jsonify(ok=False, errore="La cartella non è collegata a GitHub."), 400
    with _lock:
        if _job["attivo"] or _lock_dati.locked():
            return jsonify(ok=False, errore="Un'operazione (aggiornamento, backup o ripristino) è già in corso."), 409
        _job.update(attivo=True, passi=[], esito=None)
    utente = g.user["username"] if g.get("user") else None
    auth.audit("aggiornamento_avviato", utente)
    threading.Thread(target=_esegui_aggiornamento, args=(utente,), daemon=True).start()
    return jsonify(ok=True)


@bp.route("/admin/sistema/stato")
def api_stato():
    return jsonify(attivo=_job["attivo"], passi=_job["passi"], esito=_job["esito"], versione=versione())


@bp.route("/admin/sistema/riavvia", methods=["POST"])
def api_riavvia():
    if not sotto_systemd():
        return jsonify(ok=False, errore="Il riavvio funziona solo quando l'app gira come servizio sulla Raspberry."), 400
    auth.audit("riavvio_servizio", g.user["username"] if g.get("user") else None)
    _esci_per_riavvio()
    return jsonify(ok=True)
