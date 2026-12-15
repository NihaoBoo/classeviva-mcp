from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import shutil
import sys
import webbrowser
from pathlib import Path

from classeviva_mcp import __version__, server
from classeviva_mcp.classroom_auth import ClassroomAuthError, connect, disconnect
from classeviva_mcp.classroom_ical import validate_ical_url
from classeviva_mcp.client import ClasseVivaAuthError, ClasseVivaError, SpaggiariClient
from classeviva_mcp.credentials import CredentialStore, StoredCredentials, find_google_desktop_secret_files
from classeviva_mcp.network import detected_proxy, tls_backend_label
from classeviva_mcp.server import _normalize_class_code, mcp

CLIENT_FORMATS = ("generic", "opencode", "vscode", "codex", "claude-code")


def _looks_ephemeral(path: Path) -> bool:
    """True when ``path`` lives inside uv's cache (e.g. an ``uvx`` throwaway env).

    ``uvx classeviva-mcp login`` runs from ``<uv cache>/archive-v0/<hash>/`` and
    puts that folder's ``Scripts``/``bin`` first on PATH. Pointing an MCP
    client at that executable works once, then breaks as soon as uv prunes or
    refreshes its cache (``uv cache clean``, a new release, a school PC that
    wipes AppData at logoff...).
    """
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    parts = [p.lower() for p in resolved.parts]
    if any(p.startswith(("archive-v", "builds-v", "environments-v")) for p in parts):
        return True
    for first, second in zip(parts, parts[1:], strict=False):
        if (first, second) in {("uv", "cache"), (".cache", "uv")}:
            return True
    cache_dir = os.environ.get("UV_CACHE_DIR", "").strip()
    if cache_dir:
        try:
            resolved.relative_to(Path(cache_dir).resolve())
            return True
        except (ValueError, OSError):
            pass
    return False


def _running_from_ephemeral_env() -> bool:
    return _looks_ephemeral(Path(sys.prefix)) or _looks_ephemeral(Path(sys.executable))


def _find_uvx() -> str:
    uvx = shutil.which("uvx")
    if uvx:
        return uvx
    uv = shutil.which("uv")
    if uv:
        sibling = Path(uv).with_name("uvx.exe" if sys.platform == "win32" else "uvx")
        if sibling.exists():
            return str(sibling)
    return "uvx"


def _resolve_launch_command() -> tuple[str, list[str], str]:
    """Returns ``(command, args, kind)`` for a stable way to start the server.

    ``kind`` is ``dev`` (local checkout), ``installed`` (``uv tool install`` /
    pip, stable path) or ``uvx`` (run on demand, survives cache cleanups).
    """
    pkg_dir = Path(__file__).resolve().parent.parent.parent
    if (pkg_dir / "pyproject.toml").exists() and not _looks_ephemeral(pkg_dir):
        uv_bin = shutil.which("uv") or "uv"
        return uv_bin, ["run", "--directory", str(pkg_dir), "classeviva-mcp"], "dev"

    installed_bin = shutil.which("classeviva-mcp")
    if installed_bin and not _running_from_ephemeral_env() and not _looks_ephemeral(Path(installed_bin)):
        return str(Path(installed_bin).absolute()), [], "installed"

    return _find_uvx(), ["classeviva-mcp"], "uvx"


def _build_ready_mcp_config(client: str = "generic") -> str:
    """Builds a copy-pasteable MCP config with absolute paths for ``client``.

    GUI clients that spawn the server directly cannot resolve bare command names,
    so we always point to a concrete executable (``classeviva-mcp``, ``uv`` or
    ``uvx``) and never to a file inside uv's cache.
    """
    command, args, _kind = _resolve_launch_command()
    if client == "opencode":
        return json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "mcp": {
                    "classeviva": {
                        "type": "local",
                        "command": [command, *args],
                        "enabled": True,
                    }
                },
            },
            indent=2,
        )
    if client == "vscode":
        return json.dumps(
            {"servers": {"classeviva": {"type": "stdio", "command": command, "args": args}}},
            indent=2,
        )
    if client == "codex":
        toml_args = ", ".join(json.dumps(a) for a in args)
        return f"[mcp_servers.classeviva]\ncommand = {json.dumps(command)}\nargs = [{toml_args}]"
    if client == "claude-code":
        quoted = " ".join(json.dumps(part) for part in [command, *args])
        return f"claude mcp add --scope user classeviva -- {quoted}"
    return json.dumps({"mcpServers": {"classeviva": {"command": command, "args": args}}}, indent=2)


def _launch_advice() -> list[str]:
    """Human hints about the chosen launch method (printed by login/config/doctor)."""
    _command, _args, kind = _resolve_launch_command()
    if kind == "uvx":
        return [
            "Stai usando `uvx`: il JSON avvia il server tramite uvx e non punta alla",
            "cache di uv (che viene svuotata e cambierebbe percorso). Il primo avvio",
            "dal client AI può richiedere ~30 secondi per scaricare le dipendenze.",
            "Per un avvio istantaneo e un percorso fisso installalo una volta con:",
            "    uv tool install classeviva-mcp",
            "e rigenera il JSON con `classeviva-mcp config`.",
        ]
    return []


def _credential_backend_label(backend: str) -> tuple[str, str]:
    """Returns a friendly name and a short description for the storage backend."""
    if backend == "keyring":
        return (
            "Keyring di sistema",
            "Gestione Credenziali Windows / Portachiavi macOS / Secret Service Linux",
        )
    if backend == "dpapi":
        return ("Archivio cifrato Windows (DPAPI)", "Protezione legata al tuo account utente")
    return ("File locale (fallback)", "Attivato esplicitamente con --allow-insecure-plaintext")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _stored_username(store: CredentialStore) -> str:
    """Username of the credentials currently stored (env excluded), or ''."""
    try:
        creds = store.load()
    except Exception:  # noqa: BLE001 - nothing stored
        return ""
    return creds.username if creds.source != "env" else ""


def _env_overrides_active() -> bool:
    return bool(os.getenv("CLASSEVIVA_USER", "").strip() and os.getenv("CLASSEVIVA_PASSWORD", "").strip())


async def _cmd_login(args: argparse.Namespace) -> int:
    store = CredentialStore(allow_insecure_plaintext=args.allow_insecure_plaintext)
    if not sys.stdin.isatty():
        print(
            "Errore: `login` va eseguito in un terminale interattivo (PowerShell, Terminale),\n"
            "non dalla chat o dagli strumenti dell'agente AI: la password non deve passare\n"
            "dalla conversazione. In alternativa imposta CLASSEVIVA_USER e CLASSEVIVA_PASSWORD\n"
            "nell'ambiente del client MCP.",
            file=sys.stderr,
        )
        return 1
    print()
    print("=" * 64)
    print("  ClasseViva MCP - Login sicuro")
    print("=" * 64)
    print()
    print("  Inserisci la tua email personale oppure il codice Studente (S...)")
    print("  o Genitore (G...). Le credenziali restano sul tuo computer.")
    print()

    # Fail fast if there is no secure place to store the credentials: better
    # to know before typing the password than after.
    try:
        backend = store.probe_storage()
    except RuntimeError as exc:
        print(f"Errore: {exc}", file=sys.stderr)
        return 1

    username = input("1. Email o Codice Utente ClasseViva: ").strip()
    if not username:
        print("Errore: utente vuoto.", file=sys.stderr)
        return 1
    if any(ch.isspace() for ch in username) or _has_control_chars(username):
        print("Errore: l'utente non può contenere spazi o caratteri invisibili.", file=sys.stderr)
        return 1

    previous = _stored_username(store)
    if previous and previous.casefold() != username.casefold():
        print("Per cambiare account, arresta il server e usa prima `classeviva-mcp logout --purge`.", file=sys.stderr)
        return 1
    retained = any(path.exists() for path in (store.context_file, store.attachments_dir, store.didactics_dir))
    if not previous and retained and not args.keep_local_data:
        print(
            "Esistono dati conservati da un login precedente. Per un altro account usa `logout --purge`; "
            "per lo stesso account usa `login --keep-local-data`.",
            file=sys.stderr,
        )
        return 1
    password = getpass.getpass("2. Password ClasseViva (nascosta mentre scrivi): ")
    # Pasting can append a newline/CR; never strip regular spaces, they may be real.
    password = password.rstrip("\r\n")
    if not password:
        print("Errore: password vuota.", file=sys.stderr)
        return 1
    if _has_control_chars(password):
        print(
            "Errore: la password contiene caratteri di controllo (es. ^V). Succede incollando\n"
            "con Ctrl+V in alcune console Windows: incolla col tasto destro del mouse,\n"
            "usa Windows Terminal oppure digitala a mano.",
            file=sys.stderr,
        )
        return 1
    if password != password.strip():
        print(
            "Attenzione: la password inizia o finisce con uno spazio. Se non è voluto,\n"
            "rilancia `login` e ricopiala senza spazi.",
            file=sys.stderr,
        )

    school_class = input("3. La tua Classe e Sezione [es. 5AI, premi Invio per configurarla dopo]: ").strip()
    if school_class:
        try:
            school_class = _normalize_class_code(school_class)
        except ValueError as exc:
            print(f"Errore classe: {exc}", file=sys.stderr)
            return 1
    course_name = input("4. Indirizzo di studio [es. Informatica, premi Invio per saltare]: ").strip()
    # Validate the credentials against Spaggiari BEFORE storing them: a wrong
    # password must never end up in the Keyring or in the fallback file.
    candidate = StoredCredentials(
        username=username,
        password=password,
        source="login",
    )

    probe_client = SpaggiariClient(store=store, credentials=candidate, persist_session=False)
    try:
        profile = await probe_client.get_profile()
    except ClasseVivaAuthError as exc:
        print(f"\n[ERRORE LOGIN] {exc}", file=sys.stderr)
        print("Nessuna nuova credenziale e' stata salvata.", file=sys.stderr)
        previous = _stored_username(store)
        if previous:
            print(
                "Restano salvate le credenziali precedenti: il server MCP\n"
                "e `doctor` continueranno a usarle. Per rimuoverle: `classeviva-mcp logout`.",
                file=sys.stderr,
            )
        return 1
    except ClasseVivaError as exc:
        print(f"\n[ERRORE CONNESSIONE] {exc}", file=sys.stderr)
        print("Nessuna credenziale e' stata salvata (password non verificata).", file=sys.stderr)
        return 1
    finally:
        await probe_client.aclose()

    try:
        backend = store.save(username=username, password=password)
    except (RuntimeError, OSError):
        print("Errore durante il salvataggio locale delle credenziali.", file=sys.stderr)
        return 1

    if school_class or course_name:
        ctx = store.load_student_context()
        if school_class:
            ctx.school_class = school_class
        if course_name:
            ctx.course_name = course_name
        store.save_student_context(ctx)

    backend_label, backend_detail = _credential_backend_label(backend)
    print()
    print("=" * 64)
    print("  LOGIN COMPLETATO")
    print("=" * 64)
    print()
    print(f"  Account    : {profile.account_type.upper()}")
    print(f"  Sicurezza  : {backend_label}")
    print(f"               {backend_detail}")
    print("  Google Classroom è separato: `classeviva-mcp classroom login --help`.")
    print()
    print("-" * 64)
    print("  CONFIGURAZIONE MCP")
    print("-" * 64)
    print()
    print("  1. Copia il blocco JSON qui sotto.")
    print("  2. Incollalo nella configurazione MCP del tuo client,")
    print("     oppure nella chat del tuo agente AI chiedendo di")
    print("     configurare il server.")
    print()
    print("  Il JSON è specifico di questo computer: su un'altra")
    print("  macchina esegui di nuovo `login` per ottenerne uno valido.")
    print("  Formati per altri client: `classeviva-mcp config --client")
    print("  opencode|vscode|codex|claude-code`.")
    print()
    print("-" * 64)
    for line in _build_ready_mcp_config(getattr(args, "client", "generic")).splitlines():
        print("  " + line)
    print("-" * 64)
    for line in _launch_advice():
        print("  " + line)
    if _env_overrides_active():
        print()
        print("  ATTENZIONE: CLASSEVIVA_USER/CLASSEVIVA_PASSWORD sono impostate e hanno")
        print("  la precedenza sulle credenziali appena salvate.")
    print()
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    """Prints only the MCP configuration (no credentials needed)."""
    print(_build_ready_mcp_config(args.client))
    advice = _launch_advice()
    if advice:
        print(file=sys.stderr)
        for line in advice:
            print(line, file=sys.stderr)
    return 0


async def _cmd_doctor(args: argparse.Namespace) -> int:
    """Runs a privacy-safe diagnostic check (never prints names, grades, or passwords)."""
    store = CredentialStore(allow_insecure_plaintext=args.allow_insecure_plaintext)
    print("=== ClasseViva MCP - Diagnostica (Privacy-Safe) ===")
    command, cmd_args, kind = _resolve_launch_command()
    print(f"[i]  Versione {__version__}, Python {sys.version.split()[0]}, {sys.platform}")
    print(f"[i]  Avvio consigliato  : {kind} -> {' '.join([command, *cmd_args])}")
    if _running_from_ephemeral_env():
        print("[i]  In esecuzione dalla cache di uv (uvx): non usare questo percorso nel JSON MCP.")
    print(f"[i]  Rete               : proxy {detected_proxy()}; TLS {tls_backend_label()}")
    try:
        creds = store.load()
        ident_kind = "email" if "@" in creds.username else "codice utente"
        print(f"[OK] Credenziali trovate (sorgente: {creds.source}, {ident_kind})")
        print(f"     Cartella dati      : {store.data_dir}")
        print(f"     Sessione in cache  : {'presente' if store.session_file.exists() else 'assente'}")
        if creds.source == "env":
            print("[i]  CLASSEVIVA_USER/CLASSEVIVA_PASSWORD hanno la precedenza sul Keyring.")
    except Exception:
        print("[FAIL] Credenziali ClasseViva non disponibili: esegui `classeviva-mcp login`.")
        return 1

    client = SpaggiariClient(store=store)
    try:
        profile = await client.get_profile()
        print(f"[OK] Login Spaggiari riuscito (tipo account: {profile.account_type})")
    except ClasseVivaAuthError as exc:
        print(f"[FAIL] Login Spaggiari fallito: {exc}")
        print("       Le credenziali salvate non sono valide: esegui `classeviva-mcp login`")
        print("       (le vecchie vengono sostituite solo se la nuova password è corretta).")
        await client.aclose()
        return 1
    except Exception:
        print("[FAIL] Login Spaggiari fallito. Controlla la connessione e riprova.")
        await client.aclose()
        return 1

    try:
        await client.get_subjects()
        print("[OK] Endpoint Materie raggiungibile.")
    except Exception:
        print("[WARN] Endpoint Materie non raggiungibile.")
        return 1
    finally:
        await client.aclose()

    print("\nTUTTI I CONTROLLI SUPERATI! Il server MCP è pronto per i tuoi agent.")
    return 0


def _cmd_set_classroom_url(args: argparse.Namespace) -> int:
    url = (args.url or "").strip()
    if url:
        print(
            "Attenzione: passare il link come argomento puo' lasciarlo nella cronologia del terminale.",
            file=sys.stderr,
        )
    else:
        url = getpass.getpass(
            "Link segreto .ics di Google Classroom (input nascosto): "
        ).strip()
    if not url:
        print("Errore: URL vuoto.", file=sys.stderr)
        return 1
    try:
        clean = validate_ical_url(url)
    except ValueError as exc:
        print(f"Errore link iCal: {exc}", file=sys.stderr)
        return 1
    store = CredentialStore(allow_insecure_plaintext=args.allow_insecure_plaintext)
    try:
        store.save_classroom_ical_url(clean)
    except RuntimeError as exc:
        print(f"Errore salvataggio URL iCal: {exc}", file=sys.stderr)
        return 1
    print("[OK] URL iCal salvato nel Keyring o nell'archivio cifrato.")
    return 0


def _warn_google_revocation(revoked: bool) -> None:
    if not revoked:
        print(
            "Revoca Google non confermata. Rimuovi l'accesso dell'app da https://myaccount.google.com/permissions.",
            file=sys.stderr,
        )


async def _cmd_classroom(args: argparse.Namespace) -> int:
    store = CredentialStore()
    if args.classroom_command == "setup":
        urls = (
            "https://console.cloud.google.com/apis/library/classroom.googleapis.com",
            "https://console.cloud.google.com/auth/overview",
        )
        print("Configurazione rapida Google Classroom (1 sola volta):")
        print("1) Abilita 'Google Classroom API' in Google Cloud Console.")
        print("2) In 'Google Auth Platform -> Panoramica' scegli 'Interno' (se consentito) oppure 'Esterno' + il tuo account in 'Utenti di test'.")
        print("3) In 'Client -> Crea client' scegli 'App desktop' e clicca 'Scarica JSON'.")
        print("4) Poi esegui: classeviva-mcp classroom login --shred-file")
        if not getattr(args, "no_open", False):
            for u in urls:
                webbrowser.open(u)
        return 0
    if args.classroom_command == "login":
        if not sys.stdin.isatty():
            print("Esegui `classroom login` in un terminale sul PC con il browser.", file=sys.stderr)
            return 1
        secret_path: Path | None = args.client_secrets
        if secret_path is None:
            found = find_google_desktop_secret_files()
            if not found:
                print(
                    "[ERRORE] Nessun file client_secret*.json trovato in Download.\n"
                    "Esegui `classeviva-mcp classroom setup` per crearlo, oppure passa `--client-secrets <percorso>`.",
                    file=sys.stderr,
                )
                return 1
            secret_path = found[0]
            print(f"Trovato file OAuth nei Download: {secret_path.name}")
        print("Si apre Google nel browser: scegli il tuo account scolastico.")
        try:
            await connect(store, secret_path)
        except ClassroomAuthError as exc:
            print(f"[ERRORE] {exc}", file=sys.stderr)
            return 1
        except Exception:
            print("[ERRORE] Google non collegato: controlla il browser e l'archivio sicuro del sistema.", file=sys.stderr)
            return 1
        print("Google Classroom collegato in sola lettura (inclusi annunci dello Stream).")
        should_shred = bool(getattr(args, "shred_file", False))
        if not should_shred and not getattr(args, "keep_file", False):
            ans = input("Eliminare il file JSON dai Download ora che e salvato nel Keyring? [S/n]: ").strip().lower()
            should_shred = ans in ("", "s", "si", "y", "yes")
        if should_shred:
            try:
                secret_path.unlink(missing_ok=True)
                print(f"File locale rimosso: {secret_path.name}")
            except OSError:
                print(f"[AVVISO] Impossibile rimuovere {secret_path.name}; eliminalo manualmente.", file=sys.stderr)
        return 0
    try:
        revoked = await disconnect(store)
    except Exception:
        print("[ERRORE] Rimozione locale Google incompleta; verifica il Keyring e riprova.", file=sys.stderr)
        return 1
    print("Configurazione locale Classroom rimossa. ClasseViva resta collegato.")
    print("Rimuovi manualmente CLASSROOM_ICAL_URL e GOOGLE_ACCESS_TOKEN se configurate.")
    _warn_google_revocation(revoked)
    return 0 if revoked else 1


async def _cmd_wipe(args: argparse.Namespace) -> int:
    if not args.yes:
        if not sys.stdin.isatty():
            print("Usa `classeviva-mcp wipe --yes` in modalita non interattiva.", file=sys.stderr)
            return 2
        ans = input("Rimuovere TUTTE le credenziali, sessioni, cache locali e token Classroom da questo PC? [s/N]: ").strip().lower()
        if ans not in ("s", "si", "y", "yes"):
            print("Operazione annullata.")
            return 1
    store = CredentialStore()
    revoked = False
    try:
        revoked = await disconnect(store, purge_all=True)
    except Exception:
        revoked = False
    report = store.wipe_all()
    removed_dl = 0
    if args.remove_downloads:
        for f in find_google_desktop_secret_files():
            try:
                f.unlink(missing_ok=True)
                removed_dl += 1
            except OSError:
                report["errors"].append(f.name)
    set_env = [
        name for name in (
            "CLASSEVIVA_USER", "CLASSEVIVA_PASSWORD", "CLASSROOM_ICAL_URL",
            "GOOGLE_ACCESS_TOKEN", "CLASSEVIVA_MCP_TOKEN",
        )
        if os.environ.get(name, "").strip()
    ]
    rev_label = "ok" if revoked else "non confermata (controlla account Google)"
    print(
        f"[OK] Keyring: {report['keyring_remaining']} voci residue | "
        f"Cartella dati rimossa: {report['data_dir_removed']} | "
        f"Revoca Google: {rev_label}"
        + (f" | JSON Download rimossi: {removed_dl}" if args.remove_downloads else "")
    )
    if set_env:
        print(f"[AVVISO] Variabili d'ambiente ancora presenti nella shell (rimuovile a mano): {', '.join(set_env)}", file=sys.stderr)
    if report["errors"]:
        print(f"[ERRORE] Residui non rimossi: {', '.join(report['errors'])}", file=sys.stderr)
        return 1
    return 0 if report["keyring_remaining"] == 0 and report["data_dir_removed"] else 1


async def _cmd_cli_tool(args: argparse.Namespace) -> int:
    cmd = args.command
    if cmd == "today":
        data = await server.get_today_context(include_timetable=args.timetable)
    elif cmd == "agenda":
        data = await server.get_agenda(start_date=args.start, end_date=args.end, kind=args.kind)
    elif cmd == "homework":
        data = await server.get_homework(
            days_ahead=args.days, start_date=args.start, end_date=args.end,
            limit=args.limit, include_details=args.details,
        )
    elif cmd == "lessons":
        data = await server.get_lessons(start_date=args.start, end_date=args.end, subject=args.subject)
    elif cmd == "grades":
        data = await server.get_grades(subject=args.subject, period=args.period)
    elif cmd == "absences":
        data = await server.get_absences()
    elif cmd == "notices":
        data = await server.list_notices(query=args.query, unread_only=args.unread, limit=args.limit)
    elif cmd == "materials":
        data = await server.search_materials(query=args.query, source=args.source, limit=args.limit)
    elif cmd == "announcements":
        data = await server.get_classroom_announcements(query=args.query, limit=args.limit)
    elif cmd == "snapshot":
        data = await server.get_snapshot(days_ahead=args.days)
    else:
        print(f"Comando sconosciuto: {cmd}", file=sys.stderr)
        return 2
    if args.compact:
        print(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


async def _cmd_logout(args: argparse.Namespace) -> int:
    store = CredentialStore()
    try:
        revoked = await disconnect(store, purge_all=args.purge)
    except RuntimeError as exc:
        print(f"[ERRORE] {exc}", file=sys.stderr)
        return 1
    if args.purge:
        print("Credenziali, sessione, contesto, cache e configurazione remota gestita rimossi.")
    else:
        print("Credenziali e sessione rimosse. Orario e note conservati.")
        print("Usa `logout --purge` per rimuovere anche contesto, cache e configurazione remota gestita.")
    print("Arresta i processi MCP e i ponti collegati; Spaggiari non revoca la sessione lato server.")
    print("Nota: le variabili d'ambiente non vengono modificate; rimuovile a mano se le usi.")
    _warn_google_revocation(revoked)
    return 0 if revoked else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    """Starts the MCP server on the requested transport."""
    if args.transport == "stdio":
        mcp.run()
        return 0

    from classeviva_mcp.http_server import is_loopback, normalize_public_url, resolve_token, run_http_server

    store = CredentialStore()
    if not is_loopback(args.host) and not args.allow_lan:
        print(
            "Errore: --host diverso da 127.0.0.1 espone HTTP non cifrato sulla rete.\n"
            "Pubblica il server con un tunnel HTTPS (Tailscale Funnel, Cloudflare Tunnel) lasciando\n"
            "--host 127.0.0.1, oppure aggiungi --allow-lan se sai cosa stai facendo (es. Docker).",
            file=sys.stderr,
        )
        return 2

    public_url: str | None = None
    if args.public_url:
        try:
            public_url = normalize_public_url(args.public_url)
        except ValueError as exc:
            print(f"Errore: {exc}", file=sys.stderr)
            return 2

    auth_mode = args.auth or ("oauth" if public_url else "token")
    if auth_mode == "oauth":
        from classeviva_mcp.oauth import LocalOAuthProvider

        if not public_url:
            print("Errore: --auth oauth richiede --public-url (l'indirizzo HTTPS del tunnel).", file=sys.stderr)
            return 2
        provider = LocalOAuthProvider(
            read_state=store.load_oauth_state,
            write_state=store.save_oauth_state,
            public_url=public_url,
            resource_url=f"{public_url}{args.mcp_path}",
        )
        if not provider.has_owner():
            print("Errore: esegui prima `classeviva-mcp remote-setup` per creare la passphrase.", file=sys.stderr)
            return 2
        run_http_server(
            mcp,
            host=args.host,
            port=args.port,
            path=args.mcp_path,
            public_url=public_url,
            oauth_provider=provider,
        )
        return 0

    token, source = resolve_token(args.token_file or None, store.data_dir, store.load_mcp_token())
    if source == "generato automaticamente":
        store.save_mcp_token(token)
        print(f"Token generato e salvato in: {store.mcp_token_file}", file=sys.stderr)
    if args.print_token:
        print(token, flush=True)
    run_http_server(mcp, host=args.host, port=args.port, token=token, path=args.mcp_path, public_url=public_url)
    return 0


def _cmd_remote_setup(args: argparse.Namespace) -> int:
    """Creates (or rotates) the owner passphrase used to approve remote connectors."""
    from classeviva_mcp.oauth import (
        MIN_OWNER_PHRASE_CHARS,
        OWNER_PHRASE_MESSAGES,
        owner_passphrase_problem,
        set_owner_passphrase,
    )

    store = CredentialStore()
    try:
        existing = bool(store.load_oauth_state().get("owner"))
    except Exception:  # noqa: BLE001 - unreadable state is replaced
        existing = False
    if existing and not args.rotate:
        print("Accesso remoto già configurato. Usa `remote-setup --rotate` per una nuova passphrase")
        print("(scollega anche tutte le app già collegate).")
        return 0
    if not sys.stdin.isatty():
        print("Errore: `remote-setup` va eseguito in un terminale interattivo.", file=sys.stderr)
        return 1
    print("Scegli la passphrase del proprietario: la userai per approvare ogni app collegata.")
    print(f"Almeno {MIN_OWNER_PHRASE_CHARS} caratteri; una frase di 4-5 parole è facile da digitare sul telefono.")
    passphrase = getpass.getpass("Passphrase (nascosta): ")
    problem = owner_passphrase_problem(passphrase)
    if problem:
        # Fixed text looked up by code: nothing derived from the secret is printed.
        print("Errore: " + OWNER_PHRASE_MESSAGES[problem], file=sys.stderr)
        return 1
    if getpass.getpass("Ripeti la passphrase: ") != passphrase:
        print("Errore: le due passphrase non coincidono.", file=sys.stderr)
        return 1
    set_owner_passphrase(store.load_oauth_state, store.save_oauth_state, passphrase)
    port = args.port
    print()
    print("=" * 64)
    print("  ACCESSO REMOTO (OAuth) CONFIGURATO")
    print("=" * 64)
    print()
    print("  Salva la passphrase nel tuo gestore di password: qui ne resta solo un hash.")
    print()
    print("  1. Pubblica il server in HTTPS con un tunnel gratuito, ad esempio:")
    print(f"       tailscale funnel --bg {port}")
    print("     (oppure un Cloudflare Tunnel con il tuo dominio).")
    print("  2. Avvia il server con l'URL HTTPS del tunnel:")
    print(f"       classeviva-mcp serve --transport streamable-http --port {port} \\")
    print("         --public-url https://<nome-pc>.<tailnet>.ts.net")
    print("  3. Nell'app (Claude: Impostazioni > Connettori > Aggiungi connettore")
    print("     personalizzato; ChatGPT: Connettori in modalità sviluppatore)")
    print("     incolla l'URL  https://<...>/mcp  e approva con la passphrase.")
    print()
    print("  Revoca tutte le app collegate: classeviva-mcp remote-revoke")
    print()
    return 0


def _cmd_remote_revoke(args: argparse.Namespace) -> int:
    from classeviva_mcp.oauth import revoke_all

    store = CredentialStore()
    count = revoke_all(store.load_oauth_state, store.save_oauth_state)
    store.mcp_token_file.unlink(missing_ok=True)
    print(f"Revocate {count} sessioni OAuth e il token bearer salvato. Le app dovranno ricollegarsi.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="classeviva-mcp",
        description="Server MCP e CLI per Spaggiari ClasseViva e Google Classroom",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    login = sub.add_parser(
        "login", help="Salva le credenziali nel Keyring di sistema e stampa il JSON MCP pronto"
    )
    login.add_argument(
        "--allow-insecure-plaintext",
        action="store_true",
        help="Consenti il fallback in chiaro se Keyring e DPAPI non sono disponibili",
    )
    login.add_argument("--verbose", action="store_true", help=argparse.SUPPRESS)
    login.add_argument("--keep-local-data", action="store_true", help="Riusa i dati locali conservati per lo stesso account")
    login.add_argument(
        "--client",
        choices=CLIENT_FORMATS,
        default="generic",
        help="Formato della configurazione MCP stampata (default: generic / mcpServers)",
    )

    config = sub.add_parser("config", help="Stampa la configurazione MCP per questo computer (nessun login richiesto)")
    config.add_argument(
        "--client",
        choices=CLIENT_FORMATS,
        default="generic",
        help="generic (Claude Desktop, Cursor, Antigravity...), opencode, vscode, codex, claude-code",
    )

    doctor = sub.add_parser(
        "doctor", help="Verifica la connessione a Spaggiari senza stampare dati personali"
    )
    doctor.add_argument(
        "--allow-insecure-plaintext",
        action="store_true",
        help="Consenti la lettura del fallback in chiaro",
    )
    doctor.add_argument("--verbose", action="store_true", help=argparse.SUPPRESS)

    set_url = sub.add_parser(
        "set-classroom-url", help="Salva il link segreto .ics di Google Classroom senza passare dalla chat"
    )
    set_url.add_argument(
        "url",
        nargs="?",
        help="URL .ics (sconsigliato: resta nella cronologia; se omesso viene chiesto con input nascosto)",
    )
    set_url.add_argument(
        "--allow-insecure-plaintext",
        action="store_true",
        help="Consenti il fallback in chiaro se Keyring e DPAPI non sono disponibili",
    )

    logout = sub.add_parser("logout", help="Rimuove le credenziali e la sessione salvata")
    logout.add_argument(
        "--purge",
        action="store_true",
        help="Rimuovi anche contesto, cache di file e configurazione remota gestita",
    )

    wipe = sub.add_parser("wipe", help="Cancella OGNI traccia locale e voce Keyring (ideale per PC pubblici)")
    wipe.add_argument("--yes", "-y", action="store_true", help="Non chiedere conferma")
    wipe.add_argument("--remove-downloads", action="store_true", help="Elimina anche i file client_secret*.json dai Download")

    classroom = sub.add_parser("classroom", help="Collega o scollega Google Classroom")
    classroom_sub = classroom.add_subparsers(dest="classroom_command", required=True)
    classroom_setup = classroom_sub.add_parser("setup", help="Istruzioni rapide e apertura Cloud Console per creare il JSON Desktop")
    classroom_setup.add_argument("--no-open", action="store_true", help="Stampa solo i passi senza aprire il browser")
    classroom_login = classroom_sub.add_parser("login", help="Autorizza Google nel browser locale con OAuth e PKCE")
    classroom_login.add_argument("--client-secrets", required=False, default=None, type=Path, help="Percorso al JSON Google Desktop app (opzionale: auto-cerca in Download)")
    classroom_login.add_argument("--shred-file", action="store_true", help="Elimina automaticamente il file JSON dopo aver salvato il grant nel Keyring")
    classroom_login.add_argument("--keep-file", action="store_true", help="Conserva il file JSON senza chiedere")
    classroom_sub.add_parser("logout", help="Rimuove le credenziali Classroom e revoca l'autorizzazione Google gestita")

    # Agent & Human CLI commands (JSON output; zero bloat)
    p_today = sub.add_parser("today", help="Contesto odierno, materie e orario scolastico")
    p_today.add_argument("--timetable", action="store_true", help="Includi l'orario settimanale completo")
    p_today.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_agenda = sub.add_parser("agenda", help="Eventi agenda (compiti, verifiche, annotazioni)")
    p_agenda.add_argument("--start", default="", help="Data inizio YYYY-MM-DD")
    p_agenda.add_argument("--end", default="", help="Data fine YYYY-MM-DD")
    p_agenda.add_argument("--kind", default="all", help="all, exam, homework, note")
    p_agenda.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_hw = sub.add_parser("homework", help="Compiti e verifiche ClasseViva + Classroom")
    p_hw.add_argument("--days", type=int, default=7, help="Giorni futuri (default 7)")
    p_hw.add_argument("--start", default="", help="Data inizio YYYY-MM-DD")
    p_hw.add_argument("--end", default="", help="Data fine YYYY-MM-DD")
    p_hw.add_argument("--limit", type=int, default=20, help="Numero massimo risultati")
    p_hw.add_argument("--details", action="store_true", help="Includi istruzioni complete")
    p_hw.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_les = sub.add_parser("lessons", help="Lezioni svolte e argomenti spiegati")
    p_les.add_argument("--subject", default="", help="Filtro materia")
    p_les.add_argument("--start", default="", help="Data inizio YYYY-MM-DD")
    p_les.add_argument("--end", default="", help="Data fine YYYY-MM-DD")
    p_les.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_gr = sub.add_parser("grades", help="Voti e medie per materia")
    p_gr.add_argument("--subject", default="", help="Filtro materia")
    p_gr.add_argument("--period", default="", help="Filtro periodo")
    p_gr.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_abs = sub.add_parser("absences", help="Assenze, ritardi e uscite")
    p_abs.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_not = sub.add_parser("notices", help="Circolari in bacheca (sola lettura)")
    p_not.add_argument("--query", default="", help="Filtro testo/classe")
    p_not.add_argument("--unread", action="store_true", help="Solo circolari non viste")
    p_not.add_argument("--limit", type=int, default=10, help="Numero massimo risultati")
    p_not.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_mat = sub.add_parser("materials", help="Materiali didattici ClasseViva e Classroom")
    p_mat.add_argument("--query", default="", help="Filtro titolo/materia")
    p_mat.add_argument("--source", default="all", choices=("all", "classeviva", "classroom"), help="Origine")
    p_mat.add_argument("--limit", type=int, default=10, help="Numero massimo risultati")
    p_mat.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_ann = sub.add_parser("announcements", help="Annunci testuali nello Stream di Google Classroom")
    p_ann.add_argument("--query", default="", help="Filtro testo/materia")
    p_ann.add_argument("--limit", type=int, default=10, help="Numero massimo risultati")
    p_ann.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    p_snap = sub.add_parser("snapshot", help="Snapshot completo dello studente")
    p_snap.add_argument("--days", type=int, default=7, help="Giorni futuri (default 7)")
    p_snap.add_argument("--compact", action="store_true", help="Output JSON compatto su una riga")

    serve = sub.add_parser(
        "serve", help="Avvia il server MCP su trasporto stdio (default) o streamable-http"
    )
    serve.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="Trasporto MCP: stdio (default, locale) oppure streamable-http (richiede un token)",
    )
    serve.add_argument(
        "--host",
        default="127.0.0.1",
        help="Indirizzo di ascolto per streamable-http (default: 127.0.0.1, solo locale)",
    )
    serve.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Porta di ascolto per streamable-http (default: 8765)",
    )
    serve.add_argument(
        "--mcp-path",
        default="/mcp",
        help="Percorso HTTP del server MCP (default: /mcp)",
    )
    serve.add_argument(
        "--token-file",
        default="",
        help="File con il bearer token (altrimenti CLASSEVIVA_MCP_TOKEN o token generato)",
    )
    serve.add_argument(
        "--print-token",
        action="store_true",
        help="Stampa il token bearer usato per streamable-http",
    )
    serve.add_argument(
        "--public-url",
        default="",
        help="Indirizzo HTTPS pubblico del tunnel (es. https://pc.tail1234.ts.net); attiva OAuth",
    )
    serve.add_argument(
        "--auth",
        choices=("oauth", "token"),
        default=None,
        help="oauth (default con --public-url: app Claude/ChatGPT) oppure token (header Bearer)",
    )
    serve.add_argument(
        "--allow-lan",
        action="store_true",
        help="Consenti --host diverso da 127.0.0.1 (HTTP non cifrato: solo reti fidate o Docker)",
    )

    remote_setup = sub.add_parser(
        "remote-setup", help="Configura l'accesso remoto OAuth (app mobile) con una passphrase nascosta"
    )
    remote_setup.add_argument("--rotate", action="store_true", help="Genera una nuova passphrase e scollega tutto")
    remote_setup.add_argument("--port", type=int, default=8765, help="Porta usata negli esempi (default 8765)")

    sub.add_parser("remote-revoke", help="Scollega tutte le app remote (OAuth e token bearer)")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command not in (None, "serve"):
        # Windows consoles/pipes may use a legacy code page: never crash on output.
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(errors="replace")  # type: ignore[union-attr]
            except (AttributeError, ValueError):
                pass

    cli_tools = {
        "today", "agenda", "homework", "lessons", "grades",
        "absences", "notices", "materials", "announcements", "snapshot",
    }

    if args.command == "login":
        sys.exit(asyncio.run(_cmd_login(args)))
    elif args.command == "config":
        sys.exit(_cmd_config(args))
    elif args.command == "doctor":
        sys.exit(asyncio.run(_cmd_doctor(args)))
    elif args.command == "set-classroom-url":
        sys.exit(_cmd_set_classroom_url(args))
    elif args.command == "logout":
        sys.exit(asyncio.run(_cmd_logout(args)))
    elif args.command == "wipe":
        sys.exit(asyncio.run(_cmd_wipe(args)))
    elif args.command == "classroom":
        sys.exit(asyncio.run(_cmd_classroom(args)))
    elif args.command in cli_tools:
        sys.exit(asyncio.run(_cmd_cli_tool(args)))
    elif args.command == "serve":
        sys.exit(_cmd_serve(args))
    elif args.command == "remote-setup":
        sys.exit(_cmd_remote_setup(args))
    elif args.command == "remote-revoke":
        sys.exit(_cmd_remote_revoke(args))
    else:
        mcp.run()


if __name__ == "__main__":
    main()
