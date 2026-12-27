#!/usr/bin/env python3
"""Gestione utenti da terminale (serve per creare il primo amministratore e per i recuperi).

  python manage.py crea-admin NOME          crea il primo amministratore (chiede la password)
  python manage.py crea NOME RUOLO          RUOLO = utente | appassionato | admin
  python manage.py password NOME            imposta una nuova password
  python manage.py azzera-2fa NOME          azzera la verifica in due passaggi (app di autenticazione e passkey)
  python manage.py sblocca NOME             toglie il blocco da troppi tentativi
  python manage.py elenco                   elenca gli utenti
La cartella dati è quella di YGO_DATA (se impostata) oppure ./data
Password Temporantea = "Crea1NuovaPassword"
"""
import getpass, os, sys
from pathlib import Path
import auth

DATA = Path(os.environ.get("YGO_DATA") or Path(__file__).parent / "data")
auth.init(DATA)


def ask_password(name):
    while True:
        p1 = getpass.getpass("Password (almeno 12 caratteri): ")
        err = auth.check_password(p1, name)
        if err:
            print(err); continue
        if p1 != getpass.getpass("Ripeti la password: "):
            print("Le password non coincidono."); continue
        return p1


def main(a):
    if not a:
        print(__doc__); return 1
    cmd = a[0]
    if cmd in ("crea-admin", "crea") and len(a) >= 2:
        role = "admin" if cmd == "crea-admin" else (a[2] if len(a) > 2 else "")
        try:
            auth.create_user(a[1], ask_password(a[1]), role)
        except ValueError as e:
            print("Errore:", e); return 1
        print(f"Utente «{a[1]}» creato ({auth.ROLE_LABEL[role]}). Al primo accesso configurerà la verifica in due passaggi."
              if role in auth.TOTP_REQUIRED else f"Utente «{a[1]}» creato.")
    elif cmd == "elenco":
        with auth._db() as c:
            for r in c.execute("SELECT username,role,active,totp_enabled,last_login,"
                               "(SELECT COUNT(*) FROM passkeys WHERE uid=users.id) AS npk FROM users ORDER BY username"):
                print(f"{r['username']:20} {r['role']:13} {'attivo' if r['active'] else 'DISATTIVO':9} "
                      f"app={'sì' if r['totp_enabled'] else 'no'} passkey={r['npk']}  ultimo accesso: {r['last_login'] or '—'}")
    elif cmd in ("password", "azzera-2fa", "sblocca") and len(a) == 2:
        u = auth._by_name(a[1])
        if not u:
            print("Utente non trovato."); return 1
        if cmd == "password":
            auth.set_password(u["id"], ask_password(a[1]))
        elif cmd == "azzera-2fa":
            with auth._db() as c:
                c.execute("UPDATE users SET totp_enabled=0, totp_secret=NULL, totp_last=0, sess_ver=sess_ver+1 WHERE id=?", (u["id"],))
                c.execute("DELETE FROM passkeys WHERE uid=?", (u["id"],))
        else:
            with auth._db() as c:
                c.execute("UPDATE users SET fails=0, locked_until=0 WHERE id=?", (u["id"],))
        auth.audit(f"cli_{cmd}", a[1], "da terminale")
        print("Fatto.")
    else:
        print(__doc__); return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
