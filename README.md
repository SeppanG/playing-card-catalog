# Playing Card Catalog

Catalogo web (Python/Flask, interfaccia in italiano) per una collezione di carte da gioco collezionabili: ritaglia le carte dalle scansioni, le riconosce e ne stima il valore in euro. Al momento supporta le carte di Yu-Gi-Oh!, con dati e prezzi forniti da [YGOPRODeck](https://ygoprodeck.com).

## Avvio sul proprio computer
Servono Python 3.10 o successivo e, per leggere i codici dalle scansioni, [Tesseract OCR](https://github.com/tesseract-ocr/tesseract).

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
YGO_AUTH=off .venv/bin/python app.py
```

Poi apri http://127.0.0.1:5050. Con `YGO_AUTH=off` non c'è login: è ammesso solo in locale (127.0.0.1).

Flusso: **Importa** le scansioni, anche con più carte per pagina → l'app ritaglia le carte e legge i codici → confermi o correggi → **Collezione** con il valore in €.

Prezzi: `cardmarket_price` di YGOPRODeck (€, il più basso tra le versioni). Sono stime, non quotazioni. I dati restano nella cartella `data/`, che non viene mai pubblicata.

## Installazione su Raspberry Pi
Gli script in `raspberry/` vanno letti prima di essere eseguiti, perché modificano servizi di sistema.

| Script | Cosa fa |
|---|---|
| `01_installa.sh` | Tesseract, ambiente Python e librerie |
| `02_servizio.sh` | servizio systemd `playing-card-catalog` sulla porta 5051 |
| `03_sudoers.sh` | facoltativo: gestione del servizio senza password |
| `04_internet.sh` | accesso da internet con DuckDNS, nginx e HTTPS |
| `05_fail2ban.sh` | blocco degli indirizzi con troppi accessi falliti |
| `06_nginx_immagini.sh` | solo per installazioni nginx precedenti: toglie il limite sulle immagini |
| `10_collega_github.sh` | collega la cartella a GitHub per gli aggiornamenti dal sito |

## Accesso e sicurezza
- In rete il login è sempre attivo: utenti in `data/utenti.db` (password Argon2), ruoli **utente** (consulta), **appassionato** (gestisce la collezione) e **admin** (utenti, cancellazioni, backup).
- 2FA (app di autenticazione o passkey) obbligatoria per appassionato e admin, facoltativa per l'utente. Le passkey richiedono HTTPS e un nome di dominio.
- Blocco dopo 5 errori (15 min), limite per indirizzo, sessioni con scadenza per inattività (30 min), registro eventi.
- Primo amministratore: `python manage.py crea-admin NOME`. Altri comandi: `python manage.py`.
- Le pagine non elencate in `auth.POLICY` sono riservate all'admin.

Variabili d'ambiente: `YGO_HOST` (0.0.0.0 per la rete), `PORT`, `YGO_DATA` (cartella dati), `YGO_SECURE_COOKIE=1` (con HTTPS), `YGO_PROXY=1` (dietro nginx).

## Aggiornamenti e backup
Dal menu **Sistema** (solo admin) si aggiorna il codice, si riavvia il servizio e si scarica un backup di `data/` cifrato AES-256. La password del backup non viene salvata: se la perdi, il backup non si apre. «Ripristina da backup» salva prima una copia dello stato attuale. Dietro nginx i file grandi richiedono un `client_max_body_size` adeguato.

## Contribuire
Il progetto è libero di crescere: idee, segnalazioni di errori e miglioramenti sono benvenuti.

- **Suggerimenti ed errori:** apri una [issue](https://github.com/SeppanG/playing-card-catalog/issues) e descrivi cosa vorresti o cosa non funziona. Non serve saper programmare.
- **Modifiche al codice:** apri una pull request, meglio se piccola e con una breve spiegazione. Per i cambiamenti grandi conviene parlarne prima in una issue.
- Non allegare la cartella `data/`, password, chiavi o indirizzi del tuo server.

## Licenza
Il codice è distribuito con [licenza MIT](LICENSE): puoi usarlo, modificarlo e ridistribuirlo mantenendo la nota di copyright. È stato scritto con l'aiuto di Claude (Anthropic), da un'idea di SeppanG.

## Note
Progetto amatoriale non ufficiale, non affiliato né approvato da Konami, YGOPRODeck, Cardmarket o dagli altri siti citati. Yu-Gi-Oh! e i nomi e le immagini delle carte appartengono ai rispettivi titolari. Il repository non contiene immagini di carte.
