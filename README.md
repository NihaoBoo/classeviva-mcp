# ClasseViva MCP

Connettore locale open source (**server MCP + CLI**) per consultare **Spaggiari ClasseViva** e **Google Classroom** dal tuo client AI o direttamente da terminale. Funziona sul tuo computer, con un solo account per fonte.

*Independent local MCP server and CLI for Italy's Spaggiari ClasseViva school register and Google Classroom.*

## Cosa fa (e cosa non fa)

- **Spaggiari ClasseViva:** orario e materie, compiti, agenda, lezioni svolte, voti con calcolo obiettivo (`calculate_grade_target`), assenze/ritardi, circolari, materiali in Didattica, calendario festività/ponti, note disciplinari, pagelle e libri di testo.
- **Google Classroom (opzionale):** corsi attivi, compiti e scadenze, materiali pubblicati (con link originali Google Drive) e annunci testuali dello Stream. Se la scuola blocca OAuth, puoi usare il solo feed `.ics` per le scadenze.
- **Limiti espliciti:**
  - **Sola lettura sul registro:** non giustifica assenze, non consegna compiti, non invia messaggi né modifica dati remoti (l'unica azione con effetto lato Spaggiari è segnare come letta una circolare non ancora aperta, e solo dopo conferma esplicita).
  - **Niente download da Google Drive:** di Classroom legge testi, date e link originali senza accedere a Google Drive.
  - **Un account per fonte:** pensato per uso personale locale, non come servizio multi-utente su Internet pubblico.
  - Non è affiliato né approvato da Spaggiari o Google.

## Installazione rapida

Con [uv](https://docs.astral.sh/uv/getting-started/installation/) installato:

```bash
uv tool install classeviva-mcp
classeviva-mcp login
```

Esegui `login` nel terminale, non in chat: verifica la password su Spaggiari prima di salvarla nel portachiavi di sistema e stampa il blocco JSON pronto (senza credenziali). Puoi poi generare la configurazione per il tuo client preferito:

```bash
classeviva-mcp config --client opencode   # oppure: generic, vscode, codex, claude-code
```

Incorpora il blocco stampato nella configurazione del client e riavvialo. Per VS Code, Codex, Claude Code, Claude Desktop e accesso remoto da telefono vedi la [guida ai client](docs/clients.md). `classeviva-mcp doctor` diagnostica problemi di login, proxy scolastici o certificati TLS.

## Due modi per usarlo

### 1. Da client AI (MCP)

- **«Che compiti e verifiche ho domani?»** — interroga solo l'intervallo richiesto unendo ClasseViva e Classroom; se una fonte non risponde, lo segnala.
- **«Trova la dispensa sulle reti.»** — restituisce i primi 5 risultati paginati con fonte e data, così puoi leggere il testo estratto o salvare il file.
- **«Mostrami solo la pagina 2 della circolare.»** — prepara il singolo foglio come PNG; se la circolare non è mai stata aperta, chiede prima conferma perché aprirla la segna come letta su ClasseViva.

### 2. Da terminale (CLI)

Il pacchetto installa sia `classeviva-mcp` sia l'alias breve `classeviva`. I comandi stampano JSON compatto pensato per script, terminale o agenti:

```bash
classeviva-mcp today --compact          # data, materie e lezioni di oggi / prossimo giorno
classeviva-mcp homework --days 7        # compiti e verifiche ClasseViva + Classroom
classeviva-mcp grades --subject Matematica
classeviva-mcp announcements --limit 5  # annunci testuali dallo Stream di Classroom
classeviva-mcp wipe                     # cancella ogni credenziale e cache su PC condivisi
```

## Google Classroom (opzionale)

Se hai un account Google con accesso a Classroom, puoi collegarlo con OAuth in sola lettura:

```bash
classeviva-mcp classroom setup                # apre Google Cloud Console con i passi guidati
classeviva-mcp classroom login --shred-file   # cerca client_secret*.json in Download e lo elimina dopo il login
```

Gli scope richiesti sono solo di lettura su corsi, compiti, materiali e annunci Stream. Se l'istituto blocca le app OAuth esterne, usa `classeviva-mcp set-classroom-url` per le scadenze via `.ics`. Tutti i dettagli in [guida Classroom](docs/classroom.md).

## Dettagli interni (tool, CLI e sicurezza)

<details>
<summary>Tutti i 22 tool MCP e i 6 prompt pronti</summary>

In modalità personale sono registrati **22 tool**, **6 prompt** e **8 risorse** (più risorse temporanee per gli allegati). Con `CLASSEVIVA_READ_ONLY_MODE=true` restano attivi solo `get_today_context`, `list_notices`, `read_notice_pdf` e il prompt `notices_brief`.

| Categoria | Tool MCP | Note |
| --------- | -------- | ---- |
| Contesto e orario | `get_today_context`, `update_student_context`, `save_class_timetable`, `get_snapshot` | `get_today_context` restituisce data/ora `Europe/Rome`, materie, lezioni di oggi e del prossimo giorno scolastico senza caricare l'intero orario se non richiesto. |
| Studio quotidiano | `get_homework`, `get_agenda`, `get_lessons` | `get_homework` unisce Agenda ClasseViva e Google Classroom con segnalazione di copertura parziale. |
| Valutazioni e presenze | `get_grades`, `calculate_grade_target`, `get_absences`, `get_notes` | Calcolo media ponderata, voto necessario nella prossima verifica, assenze/ritardi da giustificare e note disciplinari. |
| Materiali e Classroom | `list_didactics`, `search_materials`, `get_classroom_announcements`, `read_didactics_item`, `download_didactics_item`, `prepare_attachment` | Risultati paginati; `read_didactics_item` estrae testo senza salvare file; `prepare_attachment` espone una risorsa MCP temporanea (anche singola pagina PDF come PNG). |
| Bacheca e scuola | `list_notices`, `read_notice_pdf`, `get_calendar`, `get_documents`, `get_schoolbooks` | `read_notice_pdf` richiede `allow_mark_as_read=True` esplicito se la circolare non è mai stata aperta. |

**Prompt MCP integrati:** `setup`, `daily_brief`, `recovery_plan`, `notices_brief`, `recap-settimanale`, `piano-recupero-materie`.

Codice sorgente dei tool: [src/classeviva_mcp/server.py](src/classeviva_mcp/server.py).

</details>

<details>
<summary>Tutti i comandi CLI disponibili</summary>

| Gruppo | Comandi | Descrizione |
| ------ | ------- | ----------- |
| Account e diagnostica | `login`, `config`, `doctor`, `logout [--purge]`, `wipe [--remove-downloads]` | Gestione credenziali nel portachiavi OS, generazione config client, controllo rete/proxy e pulizia completa. |
| Google Classroom | `classroom setup`, `classroom login`, `classroom logout`, `set-classroom-url` | Configurazione guidata OAuth PKCE in sola lettura, revoca grant Google o feed `.ics`. |
| Consultazione (`--compact`) | `today`, `agenda`, `homework`, `lessons`, `grades`, `absences`, `notices`, `materials`, `announcements`, `snapshot` | Output JSON diretto sul terminale con filtri (`--subject`, `--days`, `--query`, `--limit`, `--unread`). |
| Server MCP | `serve`, `remote-setup`, `remote-revoke` | Trasporto `stdio` locale (default) o `streamable-http` dietro tunnel HTTPS con OAuth 2.1 + passphrase o bearer token. |

Implementazione CLI: [src/classeviva_mcp/__main__.py](src/classeviva_mcp/__main__.py).

</details>

<details>
<summary>Come funziona sotto il cofano: credenziali, rete e privacy</summary>

- **Archiviazione credenziali:** password ClasseViva e refresh grant Google vivono nel portachiavi del sistema operativo (Windows Credential Manager, macOS Keychain, Linux Secret Service) o nel fallback Windows cifrato con DPAPI. Nessuna credenziale viene passata nei messaggi del modello AI.
- **OAuth Google sicuro:** Authorization Code con PKCE S256, `state` monouso e callback effimero solo su `127.0.0.1` in [src/classeviva_mcp/classroom_auth.py](src/classeviva_mcp/classroom_auth.py).
- **Rete e limiti SSRF:** validazione degli host consentiti per iCal e allegati Spaggiari (`*.spaggiari.eu`), rispetto dei proxy scolastici e del trust store TLS di sistema (`truststore`), nessuna telemetria né server centrale.
- **Anti-bloat e controllo letture:** paginazione sui listati lunghi, limiti di dimensione sugli scaricamenti (20 MB per allegato, 5 MB iCal) e fail-closed sulle circolari non viste in [src/classeviva_mcp/credentials.py](src/classeviva_mcp/credentials.py) e [src/classeviva_mcp/spaggiari.py](src/classeviva_mcp/spaggiari.py).

Documentazione completa: [PRIVACY.md](PRIVACY.md) · [SECURITY.md](SECURITY.md).

</details>

## File e Discord

Il MCP distingue tra lettura del testo (`read_didactics_item`), salvataggio sul PC (`download_didactics_item`) e preparazione di un allegato temporaneo (`prepare_attachment`). Per Discord serve un ponte esterno che legga la risorsa MCP e carichi il file come allegato nativo **solo nella DM del proprietario**: il pacchetto non include un bot né invia messaggi. Vedi [contratto per il ponte](docs/clients.md#discord).

## Privacy, logout e PC condivisi

- Le credenziali restano nel portachiavi OS o nel fallback Windows DPAPI; i risultati dei tool passano al client AI scelto dall'utente.
- Chiudi server e ponti prima di scollegarti. `classeviva-mcp logout` scollega i servizi conservando i dati locali; `logout --purge` rimuove anche cache, orario e configurazione remota.
- **`classeviva-mcp wipe`** elimina in un colpo solo tutte le voci nel Keyring e l'intera cartella locale dei dati (con `--remove-downloads` cancella anche i `client_secret*.json` dai Download): utile se lo usi da un PC scolastico.
- Prima di cambiare account esegui `logout --purge`. Dettagli in [Privacy](PRIVACY.md) e [Sicurezza](SECURITY.md).

## Sviluppo

```bash
uv sync --extra dev
uv run pytest -q
```

[Changelog](CHANGELOG.md) · [Contribuire](CONTRIBUTING.md) · [Licenza MIT](LICENSE) · [Crediti e avvisi](NOTICE.md) · [llms.txt](llms.txt)
