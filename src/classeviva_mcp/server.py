from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ResourceError
from mcp.types import ResourceLink, TextContent

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[attr-defined,no-redef]

from classeviva_mcp.attachments import MIME_TYPES, AttachmentHandoff, render_pdf_page, safe_filename
from classeviva_mcp.classroom_auth import ClassroomAuthError, ClassroomTokens
from classeviva_mcp.classroom_ical import (
    ClassroomFetchResult,
    fetch_classroom_announcements,
    fetch_classroom_materials,
    fetch_classroom_tasks,
)
from classeviva_mcp.client import ClasseVivaError, SpaggiariClient, validate_file_id
from classeviva_mcp.credentials import CredentialStore
from classeviva_mcp.models import (
    AgendaItem,
    ClassTimetable,
    DidacticsFile,
    DidacticsFolder,
    ProfileOut,
    PublicProfileOut,
    PublicStudentContextOut,
    StudentContextOut,
    TimetableSlot,
    current_school_year_str,
    now_rome,
    today_rome_str,
)
from classeviva_mcp.pdf_utils import (
    _prune_attachments_dir,
    _write_private_bytes,
    extract_attachment_text,
    extract_pdf_text,
    render_scanned_pdf_pages,
    save_attachment_file,
)

# Ensure all logs go to stderr so stdio JSON-RPC is never corrupted
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
logger = logging.getLogger(__name__)


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


# CLASSEVIVA_PUBLIC_MODE is kept as a backward-compatible alias.
READ_ONLY_MODE = _env_flag("CLASSEVIVA_READ_ONLY_MODE") or _env_flag("CLASSEVIVA_PUBLIC_MODE")

if READ_ONLY_MODE:
    AGENT_INSTRUCTIONS = (
        "Best practice per l'uso di classeviva-mcp in modalità READ-ONLY:\n"
        "1. Per una domanda mirata usa solo il tool pertinente. Usa `get_today_context()` per data e orario. "
        "In questa modalità il profilo è minimizzato e non contiene dati anagrafici.\n"
        "2. Per le circolari non lette `read_notice_pdf()` restituisce solo metadati e non può segnarle come lette.\n"
        "3. Non tentare di modificare il contesto studente: i tool di scrittura e i dati personali sono disabilitati."
    )
else:
    AGENT_INSTRUCTIONS = (
        "Best practice per l'uso di classeviva-mcp:\n"
        "1. Per una domanda mirata usa solo il tool pertinente. Usa `get_today_context()` se servono orario, "
        "materie o contesto studente; l'orario completo solo con `include_timetable=True`. "
        "Per compiti di un giorno usa `get_homework(start_date=..., end_date=...)`.\n"
        "2. Sei TU (l'AI) a interpretare il significato delle sigle della scuola dello studente (es. '5AI' = 5A Informatica, "
        "'5AC' = Chimica, '5AM' = Meccanica, '5AL' = Logistica). Quando apri una circolare o un tabellone orario lungo "
        "con `read_notice_pdf`, passa in `filter_keyword` i termini separati da virgola adatti a quella scuola "
        "(es. `filter_keyword='5AI, Informatica'`). Se la circolare è nuova, chiedi conferma allo studente "
        "prima di usare `allow_mark_as_read=True`, perché l'apertura la segna come letta sul registro.\n"
        "3. Se l'utente ti spiega la sua classe, il significato delle sigle del suo istituto, il numero sul registro o un "
        "nuovo orario scolastico, salvali subito con `update_student_context` o `save_class_timetable`. "
        "L'orario e le note personali restano **solo in locale** sul dispositivo: non vengono mai inviati al registro "
        "scolastico. Non aggiungere mai lingue o caratteri non richiesti (es. cinese/giapponese).\n"
        "4. Il link segreto .ics di Google Classroom NON va incollato nella chat: l'utente deve eseguire "
        "`classeviva-mcp set-classroom-url` nel terminale, così il segreto non passa dal provider AI.\n"
        "5. Non inventare numeri: per le assenze da giustificare usa `unjustified_count` (0 = nessuna), "
        "non `total_events` che conta anche ritardi, uscite e assenze già giustificate. "
        "Se un tool restituisce `warnings`, riportali allo studente invece di ignorarli.\n"
        "6. Cerca file con `search_materials`; leggi, salva o prepara l'allegato solo su richiesta. "
        "Per festività e ponti usa `get_calendar`. Per documenti e pagelle usa `get_documents`. "
        "Per libri di testo usa `get_schoolbooks`. Le note disciplinari (`get_notes`) sono escluse dallo snapshot."
    )

mcp = MCPServer("classeviva-mcp", instructions=AGENT_INSTRUCTIONS)

_store = CredentialStore()
_client = SpaggiariClient(store=_store)
_classroom_tokens = ClassroomTokens()
_handoff = AttachmentHandoff()


def set_client_for_testing(client: SpaggiariClient, store: CredentialStore | None = None) -> None:
    global _client, _store
    _client = client
    if store is not None:
        _store = store


def _ensure_writable() -> None:
    if READ_ONLY_MODE:
        raise PermissionError(
            "Operazione non consentita: il server è configurato in CLASSEVIVA_READ_ONLY_MODE."
        )


_IT_DAYS = {
    1: "Lunedì",
    2: "Martedì",
    3: "Mercoledì",
    4: "Giovedì",
    5: "Venerdì",
    6: "Sabato",
    7: "Domenica",
}


_AGENDA_KIND_ALIASES = {
    "all": "all",
    "tutto": "all",
    "tutti": "all",
    "homework": "homework",
    "compito": "homework",
    "compiti": "homework",
    "consegna": "homework",
    "consegne": "homework",
    "exam": "exam",
    "esame": "exam",
    "esami": "exam",
    "verifica": "exam",
    "verifiche": "exam",
    "interrogazione": "exam",
    "interrogazioni": "exam",
    "note": "note",
    "nota": "note",
    "annotazione": "note",
    "annotazioni": "note",
    "assignment": "assignment",
}


def _normalize_kind(kind: str) -> tuple[str, str | None]:
    """Maps Italian/English synonyms to a valid kind, returning a warning if unknown."""
    clean = (kind or "all").strip().lower()
    mapped = _AGENDA_KIND_ALIASES.get(clean)
    if mapped is None:
        allowed = "all, homework, exam, note"
        return "all", (
            f"Valore `kind='{kind}'` non riconosciuto: uso 'all'. Valori ammessi: {allowed} "
            "(in italiano: verifiche/interrogazioni -> exam, compiti -> homework)."
        )
    return mapped, None


def _validated_date(value: str, fallback: str, field_name: str) -> tuple[str, str | None]:
    """Validates a YYYY-MM-DD argument; falls back with a warning instead of a raw HTTP error."""
    clean = (value or "").strip()
    if not clean:
        return fallback, None
    try:
        return date.fromisoformat(clean).isoformat(), None
    except ValueError:
        return fallback, (
            f"`{field_name}='{clean}'` non è una data valida: uso {fallback}. "
            "Il formato richiesto è YYYY-MM-DD."
        )


def _clean_local_text(value: str, max_len: int) -> str:
    """Strips control characters and bounds a locally stored free-text field."""
    cleaned = "".join(ch for ch in (value or "") if ch.isprintable() or ch == " ")
    return " ".join(cleaned.split())[:max_len]


def _looks_like_cjk(value: str) -> bool:
    return any(
        "\u3040" <= ch <= "\u30ff"  # Hiragana/Katakana
        or "\u3400" <= ch <= "\u4dbf"  # CJK Extension A
        or "\u4e00" <= ch <= "\u9fff"  # CJK Unified Ideographs
        for ch in value
    )


_DAY_ALIASES = {
    "lunedi": "Lunedi",
    "lun": "Lunedi",
    "monday": "Lunedi",
    "martedi": "Martedi",
    "mar": "Martedi",
    "tuesday": "Martedi",
    "mercoledi": "Mercoledi",
    "mer": "Mercoledi",
    "wednesday": "Mercoledi",
    "giovedi": "Giovedi",
    "gio": "Giovedi",
    "thursday": "Giovedi",
    "venerdi": "Venerdi",
    "ven": "Venerdi",
    "friday": "Venerdi",
    "sabato": "Sabato",
    "sab": "Sabato",
    "saturday": "Sabato",
}
# Timetable keys indexed by date.weekday() (Sunday has no lessons).
_SCHEDULE_DAYS = ("Lunedi", "Martedi", "Mercoledi", "Giovedi", "Venerdi", "Sabato")
_WEEKDAY_IT = ("Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica")
_CLASS_CODE_RE = re.compile(r"^\d{1,2}[A-Z]{1,3}$")
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _strip_accents(value: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", value) if not unicodedata.combining(ch)
    )


def _normalize_class_code(value: str) -> str:
    """Normalizes '5 ai', '5ª AI', '5-AI' to the canonical '5AI'."""
    if _looks_like_cjk(value):
        raise ValueError(
            f"Classe '{value}' non valida: contiene caratteri CJK non ammessi."
        )
    cleaned = _strip_accents(_clean_local_text(value, 20).replace("ª", " ").replace("º", " ")).upper()
    compact = "".join(ch for ch in cleaned if ch.isascii() and ch.isalnum())
    if not compact:
        raise ValueError("La classe non può essere vuota: usa la sigla, es. '5AI'.")
    if not _CLASS_CODE_RE.fullmatch(compact):
        raise ValueError(
            f"Classe '{value}' non valida: usa la sigla compatta senza spazi, "
            "es. '5AI' (classe 5, sezione AI)."
        )
    return compact


def _classes_compatible(saved: str, incoming: str) -> bool:
    """Treats '5A' and '5AI' as the same class section, but not '5AI' and '5AL'."""
    return saved == incoming or saved.startswith(incoming) or incoming.startswith(saved)


def _normalize_day(value: str) -> str:
    key = _strip_accents(_clean_local_text(value, 20)).lower().replace(" ", "")
    day = _DAY_ALIASES.get(key)
    if day is None:
        raise ValueError(
            f"Giorno '{value}' non valido: usa Lunedi, Martedi, Mercoledi, "
            "Giovedi, Venerdi o Sabato."
        )
    return day


def _validate_hhmm(value: str, field_name: str) -> str:
    clean = (value or "").strip()
    if not clean:
        return ""
    if not _TIME_RE.fullmatch(clean):
        raise ValueError(
            f"`{field_name}` = '{value}' non è un orario valido: usa HH:MM (es. '08:00')."
        )
    return clean


def _reject_cjk(value: str, field_name: str) -> None:
    """Blocks hallucinated Chinese/Japanese characters in locally saved fields."""
    if _looks_like_cjk(value):
        raise ValueError(
            f"`{field_name}` contiene caratteri CJK (cinesi/giapponesi) non ammessi: "
            "probabile errore di generazione. Riscrivi il valore in italiano."
        )


def _profile_out(profile: Any) -> dict[str, Any]:
    if READ_ONLY_MODE:
        return PublicProfileOut(
            school_class=profile.school_class,
            school_name=profile.school_name,
        ).model_dump()
    return ProfileOut(
        ident=profile.ident,
        student_id=profile.student_id,
        account_type=profile.account_type,
        first_name=profile.first_name,
        last_name=profile.last_name,
        school_class=profile.school_class,
        school_name=profile.school_name,
    ).model_dump()


def _ordered_timetable(timetable: Any) -> dict[str, Any]:
    """Full timetable with days in week order (storage order is not guaranteed)."""
    data = timetable.model_dump()
    schedule = data.get("schedule") or {}
    order = {day: i for i, day in enumerate(_SCHEDULE_DAYS)}
    data["schedule"] = {day: schedule[day] for day in sorted(schedule, key=lambda d: order.get(d, 99))}
    return data


def _timetable_summary(timetable: Any) -> dict[str, Any]:
    if timetable is None or not timetable.schedule:
        return {"saved": False}
    return {
        "saved": True,
        "school_class": timetable.school_class,
        "valid_from": timetable.valid_from,
        "days": [day for day in _SCHEDULE_DAYS if day in timetable.schedule],
        "hint": "Orario completo: get_today_context(include_timetable=True).",
    }


def _lessons_on(timetable: Any, day: date) -> dict[str, Any]:
    """Lessons of the saved timetable on ``day`` (holidays are not considered)."""
    key = _SCHEDULE_DAYS[day.weekday()] if day.weekday() < len(_SCHEDULE_DAYS) else ""
    slots = (timetable.schedule.get(key) or []) if key else []
    return {
        "date": day.isoformat(),
        "weekday": _WEEKDAY_IT[day.weekday()],
        "lessons": [
            {k: v for k, v in slot.model_dump().items() if v not in ("", None)}
            for slot in sorted(slots, key=lambda slot: slot.hour)
        ],
    }


def _next_school_day(timetable: Any, today: date) -> date | None:
    for offset in range(1, 8):
        candidate = today + timedelta(days=offset)
        weekday = candidate.weekday()
        if weekday < len(_SCHEDULE_DAYS) and timetable.schedule.get(_SCHEDULE_DAYS[weekday]):
            return candidate
    return None


def _context_out(ctx: Any, *, full_timetable: bool = True) -> dict[str, Any]:
    """Student context for the agent.

    Internal bookkeeping (``seen_notice_ids``) is never returned. With
    ``full_timetable=False`` the weekly timetable is replaced by a short summary.
    """
    configured = _store.has_classroom_ical_url()
    if READ_ONLY_MODE:
        out = PublicStudentContextOut(
            school_class=ctx.school_class,
            course_name=ctx.course_name,
            school_year=ctx.school_year,
            classroom_ical_configured=configured,
        ).model_dump()
    else:
        out = StudentContextOut(
            school_class=ctx.school_class,
            course_name=ctx.course_name,
            register_number=ctx.register_number,
            custom_notes=ctx.custom_notes,
            school_year=ctx.school_year,
            classroom_ical_configured=configured,
            updated_at=ctx.updated_at,
        ).model_dump()
    if full_timetable:
        out["timetable"] = _ordered_timetable(ctx.timetable) if ctx.timetable else None
    else:
        out["timetable_summary"] = _timetable_summary(ctx.timetable)
    return out


@mcp.tool()
async def get_today_context(include_timetable: bool = False) -> dict[str, Any]:
    """Restituisce la data/ora corrente in Italia (Europe/Rome), l'anno scolastico corrente, il profilo scuola,
    l'elenco materie/professori e il contesto persistente salvato in locale (classe es. '5AI', indirizzo).
    Se è salvato un orario, `lessons_today` e `lessons_next_school_day` riportano le lezioni di oggi e del
    prossimo giorno con lezioni, prese dall'orario salvato: festività e sostituzioni non sono considerate
    (per quelle usa `get_calendar` e `get_lessons`). L'orario settimanale completo si ottiene con
    `include_timetable=True`.
    Verifica inoltre in automatico se è cambiato l'anno scolastico o la classe sul registro elettronico (es. passaggio da 3AI a 4AI).
    In modalità read-only il profilo è minimizzato e non contiene dati anagrafici né segreti.
    """
    now = now_rome()
    current_sy = current_school_year_str(now)
    profile = await _client.get_profile()
    student_ctx = _store.load_student_context()

    register_class = (profile.school_class or "").strip().upper()
    saved_class = (student_ctx.school_class or "").strip().upper()
    saved_sy = student_ctx.school_year or current_sy

    # Detect school-year rollover or register promotion (e.g. 3AI -> 4AI)
    year_changed = bool(student_ctx.school_year and student_ctx.school_year != current_sy)
    class_mismatch = bool(
        register_class
        and saved_class
        and register_class[:1].isdigit()
        and saved_class[:1].isdigit()
        and register_class[:1] != saved_class[:1]
    )
    needs_review = year_changed or class_mismatch

    if not profile.school_class and saved_class:
        profile.school_class = saved_class

    subjects_list: list[dict[str, Any]] = []
    warnings: list[str] = []
    try:
        subjects = await _client.get_subjects()
        subjects_list = [s.model_dump() for s in subjects]
    except Exception as exc:  # noqa: BLE001 - keep the rest of the context usable
        logger.warning("Elenco materie non disponibile: %s", type(exc).__name__)
        warnings.append(
            "Elenco materie/professori non disponibile in questo momento (errore API): "
            "`subjects_and_teachers` è vuoto, non significa che non ci siano materie."
        )

    review_hint = None
    if needs_review:
        if READ_ONLY_MODE:
            review_hint = (
                f"Rilevato possibile cambio di anno scolastico ({saved_sy} -> {current_sy}) "
                f"o di classe sul registro (salvata='{saved_class}', registro='{register_class}'). "
                "In modalità read-only non è possibile aggiornare il contesto: chiedi allo studente di verificare."
            )
        else:
            review_hint = (
                f"Rilevato possibile cambio di anno scolastico ({saved_sy} -> {current_sy}) "
                f"o di classe sul registro ( salvata='{saved_class}', registro='{register_class}' ). "
                "Chiedi allo studente se è passato alla nuova classe e aggiorna con `update_student_context`."
            )

    timetable = student_ctx.timetable if student_ctx.timetable and student_ctx.timetable.schedule else None
    today_date = now.date()
    next_day = _next_school_day(timetable, today_date) if timetable else None

    return {
        "today": now.strftime("%Y-%m-%d"),
        "weekday": _WEEKDAY_IT[today_date.weekday()],
        "current_time_rome": now.strftime("%H:%M"),
        "school_year": current_sy,
        "school_year_status": {
            "current_school_year": current_sy,
            "saved_school_year": saved_sy,
            # Internal code returned by the register (e.g. ALTF080003): it is NOT
            # the class label shown to the student (e.g. 5AI).
            "register_class_code": register_class or None,
            "needs_class_review": needs_review,
            "agent_hint": review_hint,
        },
        "read_only_mode": READ_ONLY_MODE,
        "public_mode_active": READ_ONLY_MODE,  # backward-compatible field
        "profile": _profile_out(profile),
        "student_context": _context_out(student_ctx, full_timetable=include_timetable),
        "lessons_today": _lessons_on(timetable, today_date) if timetable else None,
        "lessons_next_school_day": _lessons_on(timetable, next_day) if next_day else None,
        "subjects_and_teachers": subjects_list,
        "warnings": warnings,
    }


async def update_student_context(
    school_class: str = "",
    course_name: str = "",
    register_number: int | None = None,
    custom_notes: str = "",
) -> dict[str, Any]:
    """Salva in modo persistente sul dispositivo le informazioni dello studente che non sempre compaiono su Spaggiari:
    - `school_class`: sigla classe e sezione (es. '5AI')
    - `course_name`: indirizzo di studio (es. 'Informatica')
    - `register_number`: numero sull'elenco del registro di classe (utile per interrogazioni/sorteggi)
    - `custom_notes`: preferenze o note aggiuntive (max 1500 caratteri)
    I campi lasciati vuoti mantengono il valore precedente. Il link iCal segreto non si inserisce da qui:
    usa il comando `classeviva-mcp set-classroom-url` nel terminale.
    """
    _ensure_writable()
    ctx = _store.load_student_context()
    if school_class.strip():
        ctx.school_class = _normalize_class_code(school_class)
    if course_name.strip():
        cleaned_course = _clean_local_text(course_name, 80)
        _reject_cjk(cleaned_course, "course_name")
        ctx.course_name = cleaned_course
    if register_number is not None:
        if not 1 <= register_number <= 60:
            raise ValueError(
                f"`register_number` = {register_number} non valido: usa il numero "
                "di elenco reale tra 1 e 60."
            )
        ctx.register_number = register_number
    if custom_notes.strip():
        ctx.custom_notes = _clean_local_text(custom_notes, 1500)
    ctx.school_year = current_school_year_str()

    saved = _store.save_student_context(ctx)
    return {
        "status": "saved",
        "student_context": _context_out(saved, full_timetable=False),
    }


async def save_class_timetable(
    school_class: str,
    schedule: dict[str, list[dict[str, Any]]],
    valid_from: str = "",
) -> dict[str, Any]:
    """Valida e salva **solo in locale** l'orario settimanale della classe (`school_class`, es. '5AI'),
    così non è necessario rileggere il PDF/Excel dell'orario a ogni sessione.
    L'orario resta un file privato sul dispositivo: non viene mai inviato al registro scolastico.
    `schedule` deve essere un dizionario: giorno ('Lunedi'..'Sabato') -> lista di slot
    `{"hour": 1, "start_time": "08:00", "end_time": "09:00", "subject": "Informatica", "room": "Lab 2", "teacher": "Rossi"}`.
    """
    _ensure_writable()
    normalized_class = _normalize_class_code(school_class)
    ctx = _store.load_student_context()
    if ctx.school_class and not _classes_compatible(ctx.school_class, normalized_class):
        raise ValueError(
            f"Stai salvando l'orario di '{normalized_class}' ma la classe salvata è "
            f"'{ctx.school_class}'. Se hai davvero cambiato classe, chiama prima "
            "`update_student_context(school_class=...)`, poi riprova."
        )

    parsed_schedule: dict[str, list[TimetableSlot]] = {}
    for raw_day, slots in schedule.items():
        day = _normalize_day(raw_day)
        if day in parsed_schedule:
            raise ValueError(f"Giorno duplicato: '{raw_day}' compare più volte nell'orario.")
        parsed_slots: list[TimetableSlot] = []
        seen_hours: set[int] = set()
        for raw_slot in slots:
            slot = TimetableSlot.model_validate(raw_slot)
            slot.subject = _clean_local_text(slot.subject, 120)
            slot.room = _clean_local_text(slot.room, 80)
            slot.teacher = _clean_local_text(slot.teacher, 80)
            _reject_cjk(slot.subject, f"{day}.subject")
            _reject_cjk(slot.room, f"{day}.room")
            _reject_cjk(slot.teacher, f"{day}.teacher")
            if not slot.subject:
                raise ValueError(f"Materia mancante o vuota in {day}, ora {slot.hour}.")
            if slot.hour in seen_hours:
                raise ValueError(
                    f"Ora {slot.hour} duplicata in {day}: ogni ora può comparire una sola volta."
                )
            seen_hours.add(slot.hour)
            slot.start_time = _validate_hhmm(slot.start_time, f"{day}.start_time")
            slot.end_time = _validate_hhmm(slot.end_time, f"{day}.end_time")
            if slot.start_time and slot.end_time and slot.start_time >= slot.end_time:
                raise ValueError(
                    f"In {day}, ora {slot.hour}: start_time ({slot.start_time}) deve essere "
                    f"precedente a end_time ({slot.end_time})."
                )
            parsed_slots.append(slot)
        if parsed_slots:
            parsed_schedule[day] = sorted(parsed_slots, key=lambda s: s.hour)

    if not parsed_schedule:
        raise ValueError("L'orario è vuoto: passa almeno un giorno con una materia.")

    clean_valid_from = _clean_local_text(valid_from, 40)
    if clean_valid_from:
        try:
            clean_valid_from = date.fromisoformat(clean_valid_from).isoformat()
        except ValueError:
            _reject_cjk(clean_valid_from, "valid_from")
    else:
        clean_valid_from = today_rome_str()

    timetable = ClassTimetable(
        school_class=normalized_class,
        valid_from=clean_valid_from,
        schedule=parsed_schedule,
    )
    if not ctx.school_class or len(timetable.school_class) > len(ctx.school_class):
        ctx.school_class = timetable.school_class
    ctx.timetable = timetable
    _store.save_student_context(ctx)
    return {
        "status": "timetable_saved",
        "storage": "local_only",
        "note": (
            "Orario salvato solo sul dispositivo: non viene inviato al registro "
            "scolastico né a Spaggiari."
        ),
        "timetable": timetable.model_dump(),
    }


async def _classeviva_agenda(start: str, end: str) -> tuple[list[AgendaItem], list[str]]:
    try:
        return await _client.get_agenda(start, end), []
    except Exception as exc:
        logger.warning("Agenda ClasseViva non disponibile: %s", type(exc).__name__)
        return [], ["ClasseViva: agenda non disponibile; compiti e verifiche non sono stati verificati."]


async def _classroom_homework(start: str, end: str) -> ClassroomFetchResult:
    generation = _store.classroom_generation()
    warnings: list[str] = []
    try:
        ical, legacy_token = _store.load_classroom_sources()
    except Exception:
        ical, legacy_token = "", ""
        warnings.append("Google Classroom: configurazione iCal/token precedente non leggibile.")
    try:
        token = await _classroom_tokens.access_token(_store) or legacy_token
    except ClassroomAuthError as exc:
        token = ""
        warnings.append(str(exc))
    except Exception:
        token = ""
        warnings.append("Google Classroom: archivio delle autorizzazioni non leggibile.")
    result = await fetch_classroom_tasks(
        ical_url=ical, google_access_token=token, start_date=start, end_date=end,
    ) if ical or token else ClassroomFetchResult()
    if generation != _store.classroom_generation():
        return ClassroomFetchResult(warnings=["Google Classroom: configurazione cambiata; ripeti la ricerca."])
    result.warnings[:0] = warnings
    return result


async def _schoolwork(start: str, end: str) -> tuple[list[AgendaItem], list[str], ClassroomFetchResult]:
    (agenda, warnings), classroom = await asyncio.gather(_classeviva_agenda(start, end), _classroom_homework(start, end))
    return agenda, warnings, classroom


def _homework_response(
    start: str, end: str, agenda: list[AgendaItem], classroom: ClassroomFetchResult, warnings: list[str],
    *, cursor: str = "", limit: int = 20, include_details: bool = False,
) -> dict[str, Any]:
    homework = sorted(
        [it for it in agenda if it.kind in ("homework", "exam")] + classroom.items,
        key=lambda it: (it.date, it.time or "", it.id),
    )
    breakdown = {"homework": 0, "exam": 0, "assignment": 0, "note": 0}
    for item in homework:
        breakdown[item.kind] = breakdown.get(item.kind, 0) + 1
    page, more = _page(homework, cursor, limit)
    all_warnings = warnings + classroom.warnings
    return {
        "range": {"start_date": start, "end_date": end},
        "count": len(homework),
        "breakdown": breakdown,
        "items": [it.model_dump(
            exclude_none=True, exclude_defaults=True,
            exclude=set() if include_details else {"description"},
        ) for it in page],
        **more,
        **({"warnings": all_warnings} if all_warnings else {}),
    }


async def get_homework(
    days_ahead: int = 7, start_date: str = "", end_date: str = "",
    cursor: str = "", limit: int = 20, include_details: bool = False,
) -> dict[str, Any]:
    """Compiti e verifiche da ClasseViva e Classroom. Per un giorno preciso indica entrambe le date (YYYY-MM-DD).
    Se omesse, da oggi a `days_ahead` giorni (max 60). Se `warnings` è presente, la verifica è parziale.
    Usa `next_cursor` con le stesse date per continuare; `include_details=True` include le istruzioni.
    """
    _ensure_writable()
    today = now_rome().date()
    days = max(1, min(60, days_ahead))
    start, warn_start = _validated_date(start_date, today.isoformat(), "start_date")
    end, warn_end = _validated_date(end_date, (date.fromisoformat(start) + timedelta(days=days)).isoformat(), "end_date")
    if not 0 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 60:
        raise ValueError("Intervallo non valido: scegli fino a 60 giorni tra inizio e fine.")
    agenda, cv_warnings, classroom = await _schoolwork(start, end)
    return _homework_response(
        start, end, agenda, classroom, [w for w in (warn_start, warn_end) if w] + cv_warnings,
        cursor=cursor, limit=limit, include_details=include_details,
    )


async def get_agenda(
    start_date: str = "",
    end_date: str = "",
    kind: str = "all",
) -> dict[str, Any]:
    """Restituisce tutti gli eventi dell'agenda scolastica (compiti, verifiche, interrogazioni, annotazioni)
    tra `start_date` e `end_date` (YYYY-MM-DD). Se omessi, copre i prossimi 14 giorni.
    `kind` può essere: 'all', 'homework', 'exam', 'note' (accetta anche 'verifiche', 'compiti', 'interrogazioni').
    `events[].subject` può essere vuoto se Spaggiari non lo fornisce: in quel caso il docente è in `author`.
    """
    _ensure_writable()
    default_end = (now_rome() + timedelta(days=14)).strftime("%Y-%m-%d")
    start, warn_start = _validated_date(start_date, today_rome_str(), "start_date")
    end, warn_end = _validated_date(end_date, default_end, "end_date")
    normalized_kind, warn_kind = _normalize_kind(kind)
    warnings = [w for w in (warn_start, warn_end, warn_kind) if w]

    items = await _client.get_agenda(start, end)
    if normalized_kind != "all":
        items = [it for it in items if it.kind == normalized_kind]

    return {
        "today": today_rome_str(),
        "range": {"start_date": start, "end_date": end},
        "kind_filter": normalized_kind,
        "count": len(items),
        "events": [it.model_dump() for it in items],
        "warnings": warnings,
    }


async def get_lessons(
    start_date: str = "",
    end_date: str = "",
    subject: str = "",
) -> dict[str, Any]:
    """Restituisce le lezioni svolte e gli ARGOMENTI spiegati dai professori in classe.
    Utile per capire cosa ripassare prima di una verifica o cosa era stato spiegato prima di un voto insufficiente.
    Se `start_date` e `end_date` sono vuoti, mostra gli ultimi 14 giorni.
    """
    _ensure_writable()
    default_start = (now_rome() - timedelta(days=14)).strftime("%Y-%m-%d")
    start, warn_start = _validated_date(start_date, default_start, "start_date")
    end, warn_end = _validated_date(end_date, today_rome_str(), "end_date")
    warnings = [w for w in (warn_start, warn_end) if w]

    lessons = await _client.get_lessons(start, end, subject_filter=subject.strip() or None)
    if subject.strip() and not lessons:
        warnings.append(
            f"Nessuna lezione trovata per il filtro '{subject}' nel periodo indicato: "
            "controlla il nome della materia o allarga le date."
        )
    return {
        "today": today_rome_str(),
        "range": {"start_date": start, "end_date": end},
        "subject_filter": subject or None,
        "count": len(lessons),
        "lessons": [ls.model_dump() for ls in lessons],
        "warnings": warnings,
    }


async def get_grades(subject: str = "", period: str = "") -> dict[str, Any]:
    """[DATI PERSONALI] Restituisce i voti dello studente, la media ponderata per ciascuna materia
    e l'elenco delle materie attualmente insufficienti (< 6.0).
    `overall_average` è la media ponderata su TUTTI i voti (non la media delle medie) e vale `null`
    se non ci sono voti: non interpretarlo come 0.
    `subject` filtra per nome materia (sottostringa, case-insensitive); `period` per etichetta del periodo.
    Disabilitato automaticamente se CLASSEVIVA_READ_ONLY_MODE=true.
    """
    _ensure_writable()

    grades = await _client.get_grades(subject_filter=subject.strip() or None)
    if period.strip():
        grades = [g for g in grades if period.lower() in g.period.lower()]

    warnings: list[str] = []
    if not grades:
        if subject.strip():
            warnings.append(f"Nessun voto trovato per la materia '{subject}'.")
        elif period.strip():
            warnings.append(f"Nessun voto trovato per il periodo '{period}'.")
        else:
            warnings.append("Nessun voto disponibile sul registro.")

    by_subject: dict[str, list[tuple[float, float]]] = {}
    for g in grades:
        if g.value is not None and g.weight > 0:
            by_subject.setdefault(g.subject, []).append((g.value, g.weight))

    subject_averages: dict[str, float] = {}
    insufficiencies: list[dict[str, Any]] = []
    for subj, pairs in sorted(by_subject.items()):
        w_sum = sum(v * w for v, w in pairs)
        w_tot = sum(w for _, w in pairs)
        avg = round(w_sum / w_tot, 2) if w_tot > 0 else 0.0
        subject_averages[subj] = avg
        if avg < 6.0:
            insufficiencies.append({"subject": subj, "average": avg, "grades_count": len(pairs)})

    all_pairs = [p for pairs in by_subject.values() for p in pairs]
    overall_avg = (
        round(sum(v * w for v, w in all_pairs) / sum(w for _, w in all_pairs), 2)
        if all_pairs
        else None
    )

    if overall_avg is None:
        summary = "Nessun voto numerico disponibile."
    else:
        summary = (
            f"Media ponderata {overall_avg} su {len(grades)} voti; "
            f"{len(insufficiencies)} materie insufficienti."
        )
    if warnings:
        summary += " " + " ".join(warnings)

    return {
        "today": today_rome_str(),
        "overall_average": overall_avg,
        "average_method": "media ponderata su tutti i voti (weight), non media delle medie per materia",
        "subject_averages": subject_averages,
        "insufficiencies": insufficiencies,
        "grades_count": len(grades),
        "summary": summary,
        "grades": [g.model_dump() for g in grades],
        "warnings": warnings,
    }


async def calculate_grade_target(subject: str, target_average: float = 6.0) -> dict[str, Any]:
    """[DATI PERSONALI] Calcola matematicamente quale voto serve nella prossima verifica di `subject`
    per raggiungere la media `target_average` (default 6.0).
    Se la materia non ha voti numerici, `required_next_grade` vale `null` e `found` è `false`:
    non è un voto richiesto, è l'assenza di dati.
    """
    _ensure_writable()

    grades = await _client.get_grades(subject_filter=subject.strip())
    numeric = [g for g in grades if g.value is not None and g.weight > 0]
    if not numeric:
        return {
            "subject": subject,
            "found": False,
            "grades_count": 0,
            "current_average": None,
            "target_average": target_average,
            "required_next_grade": None,
            "required_across_two_exams": None,
            "achievable_with_one_exam": None,
            "advice": f"Nessun voto numerico presente in {subject}: impossibile calcolare il voto necessario.",
        }

    w_sum = sum((g.value or 0.0) * g.weight for g in numeric)
    w_tot = sum(g.weight for g in numeric)
    current_avg = round(w_sum / w_tot, 2)
    needed_1 = round(target_average * (w_tot + 1.0) - w_sum, 2)
    needed_2 = round((target_average * (w_tot + 2.0) - w_sum) / 2.0, 2)

    if needed_1 <= 0:
        advice = f"Obiettivo {target_average} già superato (media attuale: {current_avg})."
    elif needed_1 > 10.0:
        advice = (
            f"Con 1 sola verifica servirebbe {needed_1} (impossibile). "
            f"Ti servono 2 verifiche con media di almeno {needed_2} ciascuna."
        )
    else:
        advice = f"Nella prossima verifica di {subject} ti serve almeno {needed_1} per arrivare a {target_average}."

    return {
        "subject": numeric[0].subject,
        "found": True,
        "grades_count": len(numeric),
        "current_average": current_avg,
        "target_average": target_average,
        "required_next_grade": max(0.0, needed_1),
        "required_across_two_exams": max(0.0, needed_2),
        "achievable_with_one_exam": needed_1 <= 10.0,
        "max_grade": 10.0,
        "advice": advice,
    }


async def get_absences() -> dict[str, Any]:
    """[DATI PERSONALI] Restituisce assenze, ritardi e uscite anticipate, evidenziando quelle da giustificare.
    `total_events` conta TUTTI gli eventi (giustificati e non): non usarlo come numero di assenze da giustificare.
    Il numero da giustificare è `unjustified_count` (0 = nessuna).
    """
    _ensure_writable()

    items = await _client.get_absences()
    unjustified = [it.model_dump() for it in items if not it.is_justified]
    breakdown: dict[str, int] = {}
    for item in items:
        breakdown[item.kind] = breakdown.get(item.kind, 0) + 1
    if not items:
        summary = "Nessun evento registrato (assenze, ritardi o uscite anticipate)."
    elif not unjustified:
        summary = f"Nessun evento da giustificare su {len(items)} eventi totali."
    else:
        summary = f"{len(unjustified)} eventi da giustificare su {len(items)} totali."
    return {
        "today": today_rome_str(),
        "total_events": len(items),
        "justified_count": len(items) - len(unjustified),
        "unjustified_count": len(unjustified),
        "breakdown_by_kind": breakdown,
        "summary": summary,
        "unjustified": unjustified,
        "events": [it.model_dump() for it in items],
    }





async def _didactics_folders() -> tuple[list[DidacticsFolder], list[str]]:
    try:
        return await _client.get_didactics(), []
    except Exception as exc:
        logger.warning("Materiali didattici non disponibili: %s", type(exc).__name__)
        return [], ["Materiali didattici non disponibili: la Didattica ClasseViva non è stata verificata."]


def _matches(query: str, *fields: str) -> bool:
    haystack = _strip_accents(" ".join(fields)).casefold()
    return all(word in haystack for word in _strip_accents(query[:200]).casefold().split())


def _didactics_item(folder: DidacticsFolder, file: DidacticsFile) -> dict[str, Any]:
    return {
        "id": file.content_id, "title": file.content_name[:240], "source": "classeviva",
        "date": file.share_date or folder.last_share_date, "subject": folder.folder_name[:160],
        **({"teacher": folder.teacher_name[:120]} if folder.teacher_name else {}),
    }


def _page(items: list[Any], cursor: str, limit: int) -> tuple[list[Any], dict[str, str]]:
    if cursor and not re.fullmatch(r"[1-9][0-9]{0,7}", cursor):
        raise ValueError("Cursore non valido: usa quello restituito dalla ricerca con gli stessi filtri.")
    start = int(cursor) if cursor else 0
    end = start + max(1, min(20, limit))
    return items[start:end], ({"next_cursor": str(end)} if end < len(items) else {})


async def list_didactics(
    subject: str = "", teacher: str = "", query: str = "", cursor: str = "", limit: int = 5,
    view: str = "items",
) -> dict[str, Any]:
    """Cerca file in Didattica ClasseViva per titolo, cartella o docente. Di default 5 risultati, max 20.
    Ripassa `next_cursor` con gli stessi filtri; usa l'ID in `read_didactics_item`, `download_didactics_item`
    o `prepare_attachment`. `view='folders'` è la vista compatibile per client precedenti, sempre paginata.
    """
    _ensure_writable()
    if view not in ("items", "folders"):
        raise ValueError("Scegli `items` oppure `folders`.")
    folders, warnings = await _didactics_folders()
    records = [
        (folder, file)
        for folder in folders if _matches(teacher, folder.teacher_name)
        for file in folder.files
        if _matches(subject, folder.folder_name, file.content_name)
        and _matches(query, file.content_name, folder.folder_name, folder.teacher_name)
    ]
    if view == "folders":
        batch, more = _page(records, cursor, limit)
        grouped: dict[tuple[int | str, int | str], dict[str, Any]] = {}
        for folder, file in batch:
            row = grouped.setdefault(
                (folder.teacher_id, folder.folder_id),
                {**folder.model_dump(exclude={"files"}), "files": []},
            )
            row["files"].append(file.model_dump())
        count = len({(folder.teacher_id, folder.folder_id) for folder, _ in records})
        summary = f"Trovate {count} cartelle e {len(records)} file nei materiali didattici."
        if not records:
            summary = (
                "Nessun materiale didattico trovato"
                + (f" per materia '{subject.strip()}'" if subject.strip() else "") + "."
            ) if not warnings else warnings[0]
        return {
            "folders": list(grouped.values()), "files_count": len(records), "folders_count": count,
            "subject_filter": subject.strip() or None, "teacher_filter": teacher.strip() or None,
            "summary": summary, "warnings": warnings, **more,
        }
    return _material_page([_didactics_item(folder, file) for folder, file in records], warnings, cursor, limit)


def _material_page(
    items: list[dict[str, Any]], warnings: list[str], cursor: str, limit: int,
) -> dict[str, Any]:
    items.sort(key=lambda it: (it["title"].casefold(), it["source"], str(it["id"])))
    items.sort(key=lambda it: it["date"], reverse=True)
    page, more = _page(items, cursor, limit)
    return {"items": page, **more, **({"warnings": warnings} if warnings else {})}


async def _classroom_materials(required: bool) -> tuple[list[dict[str, Any]], list[str]]:
    try:
        generation = _store.classroom_generation()
        token = await _classroom_tokens.access_token(_store)
        if not token:
            ical, token = _store.load_classroom_sources()
            if not token:
                return [], ([
                    "Google Classroom: i materiali richiedono `classeviva-mcp classroom login`; iCal non li contiene."
                ] if required or ical else [])
        result = await fetch_classroom_materials(token)
        if generation != _store.classroom_generation():
            return [], ["Google Classroom: configurazione cambiata; ripeti la ricerca."]
        return result
    except ClassroomAuthError as exc:
        return [], [str(exc)]
    except Exception:
        return [], ["Google Classroom: materiali non verificati."]


async def search_materials(
    query: str = "", source: str = "all", cursor: str = "", limit: int = 5,
) -> dict[str, Any]:
    """Cerca materiali per titolo o materia in ClasseViva e Classroom (`all`, `classeviva`, `classroom`).
    Restituisce solo metadati e, per Classroom, il link originale se disponibile. Non scarica file Drive.
    """
    _ensure_writable()
    if source not in ("all", "classeviva", "classroom"):
        raise ValueError("Fonte non valida: usa `all`, `classeviva` o `classroom`.")
    if source == "classeviva":
        return await list_didactics(query=query, cursor=cursor, limit=limit)
    if source == "classroom":
        items, warnings = await _classroom_materials(required=True)
    else:
        (folders, warnings), (items, google_warnings) = await asyncio.gather(
            _didactics_folders(), _classroom_materials(required=False),
        )
        warnings.extend(google_warnings)
        items.extend(_didactics_item(folder, file) for folder in folders for file in folder.files)
    matches = [it for it in items if _matches(query, it["title"], it["subject"], it.get("teacher", ""))]
    return _material_page(matches, warnings, cursor, limit)


async def get_classroom_announcements(
    query: str = "", limit: int = 10, cursor: str = "",
) -> dict[str, Any]:
    """Legge gli annunci testuali pubblicati dai docenti nello Stream di Google Classroom."""
    _ensure_writable()
    try:
        generation = _store.classroom_generation()
        token = await _classroom_tokens.access_token(_store)
        if not token:
            return {
                "items": [],
                "warnings": ["Google Classroom: gli annunci richiedono `classeviva-mcp classroom login`."],
            }
        items, warnings = await fetch_classroom_announcements(token, query=query)
        if generation != _store.classroom_generation():
            return {"items": [], "warnings": ["Google Classroom: configurazione cambiata; ripeti la richiesta."]}
    except ClassroomAuthError as exc:
        return {"items": [], "warnings": [str(exc)]}
    except Exception:
        return {"items": [], "warnings": ["Google Classroom: annunci non verificati."]}
    bounded = max(1, min(int(limit or 10), 20))
    page, more = _page(items, cursor, bounded)
    return {"items": page, **more, **({"warnings": warnings} if warnings else {})}


def _didactics_text(raw_bytes: bytes, filename: str) -> dict[str, Any]:
    try:
        text = extract_attachment_text(raw_bytes, file_name=filename)
    except Exception as exc:
        logger.warning("Estrazione testo Didattica fallita: %s", type(exc).__name__)
        return {"text": "", "is_text_truncated": False, "warnings": ["Testo non estraibile da questo file."]}
    max_chars = 10_000
    truncated = len(text) > max_chars
    return {
        "text": text[:max_chars] + (f"\n… [Testo troncato: {len(text)} caratteri totali]" if truncated else ""),
        "is_text_truncated": truncated,
    }


def _file_metadata(file_id: int | str, raw_bytes: bytes, file_name: str, content_type: str) -> dict[str, Any]:
    return {
        "file_id": file_id, "file_name": safe_filename(file_name, f"didattica_{file_id}.bin"),
        "content_type": content_type, "size_bytes": len(raw_bytes),
    }


async def read_didactics_item(file_id: int | str) -> dict[str, Any]:
    """Estrae fino a 10.000 caratteri da un singolo file ClasseViva senza salvarlo."""
    _ensure_writable()
    validate_file_id(file_id)
    raw, name, mime = await _client.download_didactics_file(file_id)
    return {**_file_metadata(file_id, raw, name, mime), **_didactics_text(raw, name)}


async def download_didactics_item(
    file_id: int | str, destination_folder: str = "", include_text: bool = False,
) -> dict[str, Any]:
    """Salva un file ClasseViva sul computer del server, senza leggerlo. Usa una cartella
    indicata dall'utente per una copia che sopravviva al purge. `include_text=True` è l'opzione compatibile.
    """
    _ensure_writable()
    safe_id = validate_file_id(file_id)
    raw, name, mime = await _client.download_didactics_file(file_id)
    result = _file_metadata(file_id, raw, name, mime)
    managed = _store.didactics_dir.resolve()
    out_dir = Path(destination_folder).expanduser().resolve() if destination_folder.strip() else managed
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = out_dir / f"{safe_id}_{result['file_name']}"
    if out_dir == managed:
        _write_private_bytes(target, raw)
        _prune_attachments_dir(out_dir)
    else:
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise ValueError("La copia esiste già; scegli un'altra cartella.") from None
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
    result["saved_path"] = str(target)
    if include_text:
        result.update(_didactics_text(raw, name))
    return result


async def prepare_attachment(
    file_id: int | str | None = None, notice_id: str = "", event_code: str = "CF",
    attachment_index: int = 0, page: int | None = None, allow_mark_as_read: bool = False,
) -> list[ResourceLink | TextContent]:
    """Prepara un file ClasseViva, o una sola pagina PDF (1-based) come PNG, da consegnare
    tramite un client MCP fidato. Non invia messaggi, non apre Drive e non estrae testo.
    Per una circolare, `attachment_index` parte da 0. Chiedi conferma prima di segnare come letta.
    """
    _ensure_writable()
    if (file_id is not None) == bool(notice_id):
        raise ValueError("Indica solo `file_id` oppure `notice_id`.")
    if page is not None and not 1 <= page <= 50:
        raise ValueError("La pagina deve essere compresa tra 1 e 50.")
    generation = _store.auth_generation()
    try:
        if file_id is not None:
            validate_file_id(file_id)
            raw, name, _ = await _client.download_didactics_file(file_id)
        else:
            if (
                not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", notice_id)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,16}", event_code)
                or attachment_index < 0
            ):
                raise ValueError("Identificativo circolare o indice dell'allegato non valido.")
            notice = await _client.read_notice_content(
                event_code=event_code, pub_id=notice_id, attachment_index=attachment_index,
                allow_mark_as_read=allow_mark_as_read,
            )
            if notice.get("skipped"):
                prompt = (
                    "Aprirla la segnerà come letta sul registro. Procedo?"
                    if notice.get("read_state_known")
                    else "Lo stato di lettura non è verificato. Riprovare o autorizzare l'apertura, che può segnarla come letta?"
                )
                return [TextContent(type="text", text=prompt)]
            files = notice.get("attachments") or []
            if len(files) != 1 or not files[0].get("bytes"):
                return [TextContent(type="text", text="Allegato non disponibile; controlla l'indice selezionato.")]
            raw = files[0]["bytes"]
            name = files[0].get("file_name") or ("circolare.pdf" if raw.startswith(b"%PDF") else "circolare.bin")
    except (httpx.HTTPError, ClasseVivaError):
        return [TextContent(type="text", text="Download non riuscito. Verifica l'accesso a ClasseViva o prova a salvare in locale.")]
    if generation != _store.auth_generation():
        raise ValueError("Account cambiato durante il download. Riprova.")
    if page is not None:
        raw = render_pdf_page(raw, page)
        name = f"{Path(safe_filename(name, 'allegato')).stem[:110]}-pagina-{page}.png"
    try:
        return [_handoff.offer(raw, name, generation)]
    except ValueError as exc:
        return [TextContent(type="text", text=str(exc))]


def _register_attachment_resource(kind: str, mime: str) -> None:
    @mcp.resource(f"classeviva://attachment/{kind}/{{key}}", name=f"attachment_{kind}", mime_type=mime)
    def attachment(key: str) -> bytes:
        """Risorsa binaria temporanea, valida per una sola lettura."""
        _ensure_writable()
        try:
            return _handoff.take(kind, key, _store.auth_generation())
        except ValueError as exc:
            raise ResourceError(str(exc)) from None


async def get_calendar(
    days_ahead: int = 30,
) -> dict[str, Any]:
    """Restituisce il calendario scolastico ufficiale estraendo i giorni di vacanza, ponti e festività
    (giorni con codice 'HD' = Holiday) da oggi fino a `days_ahead` giorni in avanti (1-180, default 30).
    Riconosce festività nazionali, patroni, ponti deliberati dal consiglio di istituto e periodi di vacanza.
    """
    _ensure_writable()
    days = max(1, min(180, days_ahead))
    today = now_rome().date()
    start_str = today.strftime("%Y-%m-%d")
    end_date = today + timedelta(days=days)
    end_str = end_date.strftime("%Y-%m-%d")

    warnings: list[str] = []
    try:
        if hasattr(_client, "get_calendar"):
            raw_days = await _client.get_calendar()
        else:
            raw_days = []
    except Exception as exc:  # noqa: BLE001 - resilient partial returns
        logger.warning("Calendario non disponibile: %s", type(exc).__name__)
        raw_days = []
        warnings.append(
            f"Calendario scolastico non disponibile in questo momento (errore API: {type(exc).__name__})."
        )

    holidays: list[dict[str, Any]] = []
    for d in raw_days:
        d_date = getattr(d, "date", "") or ""
        d_status = getattr(d, "status", "") or ""
        if start_str <= d_date <= end_str and d_status == "HD":
            dow = getattr(d, "day_of_week", 0)
            dow_name = _IT_DAYS.get(dow, "")
            desc = getattr(d, "description", "") or "Festività"
            holidays.append({
                "date": d_date,
                "day_of_week": dow_name,
                "status": d_status,
                "description": desc,
            })

    holidays.sort(key=lambda x: x["date"])

    if not holidays:
        summary = f"Nessun giorno festivo o vacanza nei prossimi {days} giorni."
    else:
        first = holidays[0]
        desc_part = f" ({first['description']})" if first.get("description") else ""
        first_info = f" (prossimo: {first['date']}{desc_part})"
        summary = f"Trovati {len(holidays)} giorni festivi/ponti nei prossimi {days} giorni{first_info}."

    return {
        "today": start_str,
        "range": {"start_date": start_str, "end_date": end_str},
        "days_ahead": days,
        "holidays_count": len(holidays),
        "holidays": holidays,
        "summary": summary,
        "warnings": warnings,
    }


async def get_notes(
    period: str = "",
) -> dict[str, Any]:
    """[DATI PERSONALI] Restituisce le note disciplinari, i richiami e le annotazioni sul registro,
    recuperando il corpo testuale completo e l'autore per ciascuna nota tramite la chiamata di lettura dedicata.
    Tipi di eventi supportati: NTTE (nota docente), NTCL (nota di classe), NTWN (avviso/richiamo), NTST (sanzione).
    `period` permette di filtrare per periodo o etichetta quadrimestre.
    ATTENZIONE: Le note disciplinari sono categoricamente ESCLUSE dallo snapshot automatico `get_snapshot` per tutela e serenità dello studente.
    """
    _ensure_writable()
    period_clean = period.strip()
    warnings: list[str] = []
    try:
        if hasattr(_client, "get_notes"):
            raw_notes = await _client.get_notes(period_filter=period_clean or None)
        else:
            raw_notes = []
    except Exception as exc:  # noqa: BLE001 - resilient partial returns
        logger.warning("Note disciplinari non disponibili: %s", type(exc).__name__)
        raw_notes = []
        warnings.append(
            f"Note disciplinari non disponibili in questo momento (errore API: {type(exc).__name__})."
        )

    breakdown = {
        "teacher_notes": 0,
        "class_notes": 0,
        "warnings": 0,
        "sanctions": 0,
    }

    notes_list: list[dict[str, Any]] = []
    for n in raw_notes:
        kind = getattr(n, "kind", "") or ""
        kind_upper = kind.upper()
        if kind_upper == "NTTE":
            breakdown["teacher_notes"] += 1
        elif kind_upper == "NTCL":
            breakdown["class_notes"] += 1
        elif kind_upper == "NTWN":
            breakdown["warnings"] += 1
        elif kind_upper == "NTST":
            breakdown["sanctions"] += 1

        notes_list.append({
            "id": getattr(n, "id", ""),
            "date": getattr(n, "date", ""),
            "author": getattr(n, "teacher", ""),
            "kind": kind,
            "kind_description": getattr(n, "kind_description", ""),
            "text": getattr(n, "text", ""),
            "is_read": bool(getattr(n, "is_read", False)),
        })

    notes_list.sort(key=lambda x: x["date"], reverse=True)

    if not notes_list:
        summary = "Nessuna nota disciplinare registrata."
    else:
        parts: list[str] = []
        if breakdown["teacher_notes"]:
            parts.append(f"{breakdown['teacher_notes']} del docente")
        if breakdown["class_notes"]:
            parts.append(f"{breakdown['class_notes']} di classe")
        if breakdown["warnings"]:
            parts.append(f"{breakdown['warnings']} richiami")
        if breakdown["sanctions"]:
            parts.append(f"{breakdown['sanctions']} sanzioni")
        breakdown_str = f" ({', '.join(parts)})" if parts else ""
        label = "nota disciplinare registrata" if len(notes_list) == 1 else "note disciplinari registrate"
        summary = f"{len(notes_list)} {label}{breakdown_str}."

    return {
        "today": today_rome_str(),
        "period_filter": period_clean or None,
        "count": len(notes_list),
        "breakdown": breakdown,
        "summary": summary,
        "notes": notes_list,
        "warnings": warnings,
    }


async def get_documents() -> dict[str, Any]:
    """[DATI PERSONALI] Restituisce l'elenco dei documenti ufficiali di scrutinio e della scuola
    (es. pagella 1° quadrimestre, pagella finale, schede di valutazione, certificati di frequenza)
    con i relativi identificativi, data di pubblicazione, tipologia e disponibilità del file.
    """
    _ensure_writable()
    warnings: list[str] = []
    try:
        if hasattr(_client, "get_documents"):
            raw_docs = await _client.get_documents()
        else:
            raw_docs = []
    except Exception as exc:  # noqa: BLE001 - resilient partial returns
        logger.warning("Documenti di scrutinio non disponibili: %s", type(exc).__name__)
        raw_docs = []
        warnings.append(
            f"Documenti di scrutinio non disponibili in questo momento (errore API: {type(exc).__name__})."
        )

    docs_list: list[dict[str, Any]] = []
    for d in raw_docs:
        h = getattr(d, "hash", "") or ""
        docs_list.append({
            "id": h,
            "title": getattr(d, "title", ""),
            "doc_type": getattr(d, "document_type", ""),
            "publish_date": getattr(d, "publish_date", ""),
            "file_hash": h,
        })

    docs_list.sort(key=lambda x: x["publish_date"], reverse=True)

    if not docs_list:
        summary = "Nessun documento ufficiale o pagella disponibile."
    else:
        label = (
            "documento ufficiale di scrutinio (pagelle/schede)"
            if len(docs_list) == 1
            else "documenti ufficiali di scrutinio (pagelle/schede)"
        )
        summary = f"Trovati {len(docs_list)} {label}."

    return {
        "today": today_rome_str(),
        "count": len(docs_list),
        "summary": summary,
        "documents": docs_list,
        "warnings": warnings,
    }


async def get_schoolbooks(
    subject: str = "",
) -> dict[str, Any]:
    """Restituisce l'elenco dei libri di testo adottati per la classe dello studente, con codice ISBN,
    titolo, autore, editore, volume, prezzo e indicazione se il libro è da acquistare (obbligatorio o consigliato).
    `subject` permette di filtrare per materia (sottostringa case-insensitive).
    """
    _ensure_writable()
    subj_clean = subject.strip()
    warnings: list[str] = []
    try:
        if hasattr(_client, "get_schoolbooks"):
            raw_books = await _client.get_schoolbooks(subject_filter=subj_clean or None)
        else:
            raw_books = []
    except Exception as exc:  # noqa: BLE001 - resilient partial returns
        logger.warning("Libri di testo non disponibili: %s", type(exc).__name__)
        raw_books = []
        warnings.append(
            f"Libri di testo non disponibili in questo momento (errore API: {type(exc).__name__})."
        )

    books_list: list[dict[str, Any]] = []
    to_buy_count = 0
    total_cost = 0.0

    for b in raw_books:
        is_to_buy = bool(getattr(b, "to_buy", True))
        is_rec = bool(getattr(b, "is_recommended", False))
        price = getattr(b, "price", None)
        if is_to_buy:
            to_buy_count += 1
            if price is not None:
                total_cost += float(price)

        books_list.append({
            "isbn": getattr(b, "isbn", ""),
            "title": getattr(b, "title", ""),
            "authors": getattr(b, "authors", ""),
            "publisher": getattr(b, "publisher", ""),
            "volume": getattr(b, "volume", ""),
            "price": price,
            "subject": getattr(b, "subject", ""),
            "is_to_buy": is_to_buy,
            "is_recommended": is_rec,
        })

    total_cost = round(total_cost, 2)

    if not books_list:
        summary = f"Nessun libro di testo trovato{' per ' + subj_clean if subj_clean else ''}."
    else:
        label = "libro di testo adottato" if len(books_list) == 1 else "libri di testo adottati"
        filter_str = f" per {subj_clean}" if subj_clean else ""
        summary = (
            f"Trovati {len(books_list)} {label}{filter_str} "
            f"({to_buy_count} da acquistare, spesa stimata: {total_cost:.2f} €)."
        )

    return {
        "today": today_rome_str(),
        "subject_filter": subj_clean or None,
        "count": len(books_list),
        "to_buy_count": to_buy_count,
        "total_cost_to_buy": total_cost,
        "summary": summary,
        "schoolbooks": books_list,
        "warnings": warnings,
    }


async def get_snapshot(days_ahead: int = 7) -> dict[str, Any]:
    """[DATI PERSONALI] Restituisce in **una sola chiamata** lo stato completo dello studente:
    profilo, contesto, materie, orario, voti con medie, assenze da giustificare, compiti, agenda,
    prossime festività/ponti e materiali didattici.

    Pensato per i workflow avanzati: invece di 8-10 chiamate separate (e altrettante
    richieste di rete) l'agente ne fa una sola, e le richieste HTTP partono in
    parallelo. `days_ahead` (1-60, default 7) delimita compiti, agenda e prossime festività.
    ATTENZIONE: Le note disciplinari sono categoricamente ESCLUSE dallo snapshot per rispetto della privacy dello studente.
    In modalità read-only il tool non viene registrato.
    """
    _ensure_writable()
    days = max(1, min(60, days_ahead))
    today = now_rome().date()
    start, end = today.isoformat(), (today + timedelta(days=days)).isoformat()

    context, grades, absences, (agenda_items, agenda_warnings, classroom), calendar, (folders, didactics_warnings) = await asyncio.gather(
        get_today_context(),
        get_grades(),
        get_absences(),
        _schoolwork(start, end),
        get_calendar(days_ahead=days),
        _didactics_folders(),
    )
    homework = _homework_response(start, end, agenda_items, classroom, agenda_warnings)
    agenda = [it.model_dump(exclude_none=True, exclude_defaults=True) for it in agenda_items if it.kind == "note"]
    all_warnings: list[str] = []
    for section in (context, grades, absences, homework, calendar, {"warnings": didactics_warnings}):
        for warning in section.get("warnings", []):
            if warning not in all_warnings:
                all_warnings.append(warning)

    upcoming_holidays = {
        "count": calendar.get("holidays_count", 0),
        "days_ahead": days,
        "holidays": calendar.get("holidays", []),
        "summary": calendar.get("summary", ""),
    }
    didactics_summary = {
        "folders_count": len(folders),
        "files_count": sum(len(folder.files) for folder in folders),
    }

    result = {
        "today": start,
        "range": {"start_date": start, "end_date": end},
        "profile": context.get("profile"),
        "student_context": context.get("student_context"),
        "subjects_and_teachers": context.get("subjects_and_teachers"),
        "grades": {
            "overall_average": grades["overall_average"],
            "average_method": grades["average_method"],
            "subject_averages": grades["subject_averages"],
            "insufficiencies": grades["insufficiencies"],
            "grades_count": grades["grades_count"],
            "summary": grades["summary"],
            "warnings": grades["warnings"],
            "grades": grades["grades"],
        },
        "absences": {
            "total_events": absences["total_events"],
            "justified_count": absences["justified_count"],
            "unjustified_count": absences["unjustified_count"],
            "breakdown_by_kind": absences["breakdown_by_kind"],
            "summary": absences["summary"],
            "unjustified": absences["unjustified"],
        },
        "homework": {
            "count": homework["count"],
            "breakdown": homework["breakdown"],
            **({"warnings": homework["warnings"]} if homework.get("warnings") else {}),
            **({"next_cursor": homework["next_cursor"]} if homework.get("next_cursor") else {}),
            "items": homework["items"],
        },
        "agenda": {
            "count": len(agenda),
            "includes_homework": False,
            "events": agenda,
        },
        "upcoming_holidays": upcoming_holidays,
        "didactics": didactics_summary,
        "warnings": all_warnings,
    }
    assert (
        "notes" not in result and "disciplinary_notes" not in result
    ), "Security violation: disciplinary notes found in snapshot"
    return result


@mcp.tool()
async def list_notices(
    query: str = "",
    unread_only: bool = False,
    limit: int = 15,
) -> dict[str, Any]:
    """Elenca e filtra le circolari della bacheca scolastica senza segnarle come lette su Spaggiari.
    Non nasconde le circolari già viste: le mostra tutte contrassegnandole con `status_label`:
    '🆕 NUOVA' (mai mostrata), '👀 GIÀ MOSTRATA ALL'AI' (vista in una lista precedente, non letta sul registro),
    '📌 GIÀ LETTA SUL REGISTRO' (aperta ufficialmente su Spaggiari).
    `count` è il numero restituito, non il totale: leggi `total_available` e `truncated` per sapere quante ce ne sono.
    Usa `query` per cercare parole chiave nel titolo/categoria (es. 'gita', 'orario', 'sciopero', '5AI').
    """
    notices = await _client.list_notices(
        query=query.strip() or None,
        unread_only=unread_only,
    )
    capped = notices[: max(1, min(50, limit))]

    ctx = _store.load_student_context()
    seen_set = set(ctx.seen_notice_ids)
    new_count = 0
    already_seen_count = 0
    read_count = 0
    for n in capped:
        n.seen_by_agent = (n.id in seen_set) or n.is_read
        if n.is_read:
            n.status_label = "📌 GIÀ LETTA SUL REGISTRO"
            read_count += 1
        elif n.seen_by_agent:
            n.status_label = "👀 GIÀ MOSTRATA ALL'AI"
            already_seen_count += 1
        else:
            n.status_label = "🆕 NUOVA"
            new_count += 1

    # Mark returned IDs as seen for future diffing (capped at max 200 FIFO).
    # In read-only mode we must not mutate local state.
    if not READ_ONLY_MODE:
        _store.mark_notices_seen([n.id for n in capped])

    total_available = len(notices)
    truncated = len(capped) < total_available
    unread_available = sum(1 for n in notices if not n.is_read)
    summary = (
        f"{unread_available} circolari non lette sul registro su {total_available} totali"
        + (f"; ne sono mostrate {len(capped)}" if truncated else "")
        + "."
    )
    return {
        "today": today_rome_str(),
        "query": query or None,
        "unread_only": unread_only,
        "count": len(capped),
        "total_available": total_available,
        "truncated": truncated,
        "unread_available": unread_available,
        "new_count": new_count,
        "already_seen_count": already_seen_count,
        "read_count": read_count,
        "summary": summary,
        "read_only_mode": READ_ONLY_MODE,
        "notices": [n.model_dump() for n in capped],
    }


@mcp.tool()
async def read_notice_pdf(
    notice_id: str,
    event_code: str = "CF",
    attach_num: int | None = None,
    attachment_index: int | None = None,
    filter_keyword: str = "",
    save_pdf: bool = False,
    allow_mark_as_read: bool = False,
) -> dict[str, Any]:
    """Scarica ed estrae il testo di una circolare e dei suoi allegati (.pdf, .docx, .xlsx, .zip) dalla bacheca:
    - Se `filter_keyword` è specificato (o se è salvata la classe dello studente in `student_context.json`, es. '5AI'),
      usa una regex tollerante (`5AI`, `5^AI`, `5 A INF`, `V AI`) per estrarre dai PDF multi-pagina o dai tabelloni Excel
      solo le pagine o le colonne della classe, riducendo il consumo di token fino al 90%.
      Nei tabelloni orario che impilano più classi nella stessa pagina ritaglia la sola griglia della classe
      richiesta (intestazione tipo `5 AI - Settimana …`), così non restituisce docenti e aule di altre classi.
    - Per una scansione usa `prepare_attachment` con `page` (una pagina PNG). `save_pdf=True` abilita
      il vecchio salvataggio locale dell'allegato e delle prime pagine PNG.
    - `attachment_index` (0-based) permette di selezionare un singolo allegato se la circolare ne ha più d'uno.
    - Sblocco automatico allegati (404): se un allegato restituisce 404 perché non ancora aperto sul registro,
      il client esegue automaticamente la richiesta di lettura per sbloccarlo e riprova il download,
      restituendo `notice_marked_as_read: True`.
    - ATTENZIONE: Il default è `allow_mark_as_read=False`: se la circolare è nuova il tool restituisce solo
      i metadati senza modificare lo stato remoto. Passa `allow_mark_as_read=True` solo dopo aver avvisato lo studente.
      In modalità read-only il valore viene forzato a False.
    """
    ctx = _store.load_student_context()
    effective_filter = filter_keyword.strip() or ctx.school_class
    effective_allow = allow_mark_as_read and not READ_ONLY_MODE
    effective_save = save_pdf and not READ_ONLY_MODE

    raw = await _client.read_notice_content(
        event_code=event_code.strip() or "CF",
        pub_id=str(notice_id).strip(),
        attach_num=attach_num,
        attachment_index=attachment_index,
        allow_mark_as_read=effective_allow,
    )

    base_result: dict[str, Any] = {
        "notice_id": str(notice_id),
        "event_code": event_code,
        "notice_title": raw.get("notice_title") or None,
        "attachments_total": int(raw.get("attachments_total", 0)),
        "filter_keyword_used": effective_filter or None,
        "read_only_mode": READ_ONLY_MODE,
        "notice_marked_as_read": bool(raw.get("marked_as_read", False) or raw.get("notice_marked_as_read", False)),
        "notice_was_unread": bool(raw.get("was_unread", False)),
        "notice_read_state_known": bool(raw.get("read_state_known", False)),
        "citation": f"Circolare ID #{notice_id} (Bacheca ClasseViva)",
    }

    if raw.get("skipped"):
        if READ_ONLY_MODE:
            skipped_text = "La modalità sola lettura non consente di aprire questa circolare."
        elif base_result["notice_read_state_known"]:
            skipped_text = (
                "Aprirla la segnerà come letta sul registro. Procedo? "
                "Usa `allow_mark_as_read=True` solo dopo la conferma."
            )
        else:
            skipped_text = (
                "Non è stato possibile verificare se la circolare è già stata letta (elenco della bacheca "
                "non raggiungibile o circolare non presente). Per sicurezza non è stato segnato nulla come "
                "letto: riprova, oppure richiama il tool con `allow_mark_as_read=True` dopo aver avvisato "
                "lo studente. In modalità read-only questa operazione non è consentita."
            )
        base_result.update(
            {
                "attachments_count": 0,
                "text": skipped_text,
                "is_scanned_image_pdf": False,
                "rendered_page_images": [],
                "saved_pdf_path": None,
                "saved_files": [],
            }
        )
        return base_result

    attachments: list[dict[str, Any]] = raw.get("attachments") or []
    if not attachments and raw.get("pdf_bytes"):
        attachments = [{"attach_num": attach_num or 1, "file_name": "", "bytes": raw["pdf_bytes"]}]

    extracted_parts: list[str] = []
    if raw.get("text_body"):
        extracted_parts.append(str(raw["text_body"]))

    saved_files: list[str] = []
    rendered_images: list[str] = []
    out_dir = _store.data_dir / "attachments"
    has_pdf_bytes = False
    pdf_text_len = 0

    for att in attachments:
        b: bytes = att.get("bytes") or b""
        fname: str = att.get("file_name") or ""
        if not b:
            continue

        if b.startswith(b"%PDF") or fname.lower().endswith(".pdf"):
            has_pdf_bytes = True
            txt, total_pages, included_pages = extract_pdf_text(b, filter_keyword=effective_filter)
            pdf_text_len += len(txt.strip())
            if len(txt.strip()) < 50 and total_pages > 0 and effective_save:
                imgs = render_scanned_pdf_pages(b, notice_id, out_dir)
                rendered_images.extend(imgs)
            if txt:
                filter_note = (
                    f" (Pagine estratte {included_pages} su {total_pages} per filtro '{effective_filter}')"
                    if effective_filter and len(included_pages) < total_pages
                    else ""
                )
                header = f"--- Allegato PDF: {fname or notice_id}{filter_note} ---\n"
                extracted_parts.append(f"{header}{txt}")
        else:
            txt = extract_attachment_text(b, file_name=fname, filter_keyword=effective_filter)
            if txt:
                header = f"--- Allegato: {fname} ---\n" if fname else ""
                extracted_parts.append(f"{header}{txt}")

        if effective_save:
            p = save_attachment_file(b, notice_id, out_dir, file_name=fname)
            saved_files.append(str(p))

    combined_text = "\n\n".join(extracted_parts).strip()
    is_scanned_image_pdf = bool(has_pdf_bytes and pdf_text_len < 50)
    if not READ_ONLY_MODE:
        _store.mark_notices_seen([str(notice_id)])

    first_pdf = next((p for p in saved_files if p.lower().endswith(".pdf")), None)
    base_result.update(
        {
            "attachments_count": len(attachments),
            "text": combined_text
            or (
                "PDF scansionato come immagine. Chiedi quale pagina serve e usa `prepare_attachment`."
            ),
            "is_scanned_image_pdf": is_scanned_image_pdf,
            "rendered_page_images": rendered_images,
            "saved_pdf_path": first_pdf,
            "saved_files": saved_files,
        }
    )
    return base_result


def setup() -> str:
    """Configura o aggiorna la classe frequentata (es. 5AI), l'indirizzo, il numero sul registro e l'orario."""
    return (
        "Aiutami a configurare il mio profilo studente su ClasseViva MCP:\n"
        "1) Chiama `get_today_context` per vedere cosa è già configurato.\n"
        "2) Chiedimi (se non te l'ho già scritto qui) la mia classe/sezione (es. 5AI), l'indirizzo di studio e il mio numero sul registro, "
        "e salvali con `update_student_context`.\n"
        "3) Cerca con `list_notices(query='orario')` l'ultima circolare dell'orario, estraila filtrando per la mia classe con `read_notice_pdf`, "
        "chiedendomi conferma prima di usare `allow_mark_as_read=True`, e salva il mio orario settimanale con `save_class_timetable`.\n"
        "4) Per Google Classroom indica `classeviva-mcp classroom login` nel terminale. "
        "In alternativa usa `set-classroom-url`: non chiedere mai il link iCal in chat."
    )


def daily_brief() -> str:
    """Genera un brief giornaliero completo di compiti, verifiche e circolari importanti."""
    return (
        "Chiama `get_today_context`, `get_homework(days_ahead=7)` e `list_notices(limit=10)`. "
        "Organizza un riepilogo diviso in: 1) Materie in orario e compiti/verifiche per domani e prossimi giorni in ordine di urgenza, "
        "2) Circolari importanti per la mia classe (citando l'ID della circolare)."
    )


def recovery_plan(subject: str = "") -> str:
    """Crea un piano strategico per recuperare le insufficienze incrociando voti, argomenti spiegati e prossime verifiche."""
    subj_hint = f" per la materia {subject}" if subject else " per tutte le materie insufficienti"
    return (
        f"Voglio preparare un piano di recupero{subj_hint}. "
        "1) Chiama `get_grades` per individuare i voti negativi e le date in cui li ho presi. "
        "2) Chiama `get_lessons` nelle settimane precedenti a quei voti e fino a oggi per leggere gli argomenti esatti spiegati dal prof. "
        "3) Chiama `get_agenda` per vedere quando c'è la prossima verifica o interrogazione fissata. "
        "4) Chiama `calculate_grade_target` e dammi una scaletta di studio giorno per giorno."
    )


def notices_brief() -> str:
    """Brief read-only delle circolari pubbliche della bacheca."""
    return (
        "Chiama `list_notices(limit=15)` e riassumi le circolari più importanti per la mia classe, "
        "citando l'ID. Se una circolare è nuova e servono gli allegati, chiedimi conferma prima di usare "
        "`read_notice_pdf(allow_mark_as_read=True)`: l'apertura la segna come letta sul registro."
    )


def recap_settimanale(days_ahead: int = 7) -> str:
    """Genera un riepilogo settimanale completo: orario, compiti, verifiche in programma, prossimi ponti/vacanze e circolari rilevanti."""
    return (
        f"Genera un riassunto settimanale strutturato e compatto per i prossimi {days_ahead} giorni:\n"
        "1) Chiama `get_today_context` per conoscere il giorno corrente, l'orario scolastico salvato e le materie.\n"
        f"2) Chiama `get_homework(days_ahead={days_ahead})` per elencare tutti i compiti a casa e le scadenze ordinate per data.\n"
        f"3) Chiama `get_calendar(days_ahead={days_ahead})` per evidenziare eventuali giorni di vacanza, ponti o festività in arrivo.\n"
        "4) Chiama `list_notices(limit=10)` per individuare eventuali circolari urgenti o rilevanti per la classe dello studente.\n"
        "Organizza la risposta con sezioni chiare: '📅 Tabella di Marcia', '📝 Compiti e Verifiche', '🎉 Vacanze e Ponti', '📌 Circolari da Sapere'."
    )


def piano_recupero_materie(subject: str = "") -> str:
    """Analizza le materie con voti insufficienti e predispone un piano di studio strategico giorno per giorno con target matematici."""
    subj_filter = f" per la materia '{subject}'" if subject else " per tutte le materie insufficienti (< 6.0)"
    return (
        f"Voglio impostare un piano di recupero intensivo{subj_filter}:\n"
        "1) Chiama `get_grades` per identificare le materie con media inferiore a 6.0, i voti negativi e i relativi pesi.\n"
        "2) Per ciascuna materia insufficiente:\n"
        "   - Chiama `calculate_grade_target(subject=..., target_average=6.0)` per stabilire il voto esatto necessario alla prossima verifica.\n"
        "   - Chiama `get_lessons(subject=...)` per rivedere gli argomenti spiegati dal professore nelle ultime settimane.\n"
        "   - Chiama `get_agenda(kind='exam')` per verificare se è già programmata la prossima data di verifica o interrogazione.\n"
        "3) Struttura un programma di studio operativo giorno per giorno, con priorità agli argomenti critici e simulazione dei voti obiettivo."
    )


# --- MCP resources ---------------------------------------------------------
# Resources are the read-only counterpart of tools: the client pulls a
# document addressed by URI, can cache it and reuse it without paying another
# tool call. Useful for the large, stable datasets (grades, lessons, agenda).


def _parse_days(value: str) -> int:
    """Parses a bounded integer path parameter (1-60)."""
    try:
        days = int(value)
    except (TypeError, ValueError):
        days = 7
    return max(1, min(60, days))


def _parse_date(value: str, fallback: str) -> str:
    """Validates a YYYY-MM-DD path parameter, falling back when malformed."""
    clean = (value or "").strip()
    try:
        return date.fromisoformat(clean).isoformat()
    except ValueError:
        return fallback


async def _resource_profile() -> dict[str, Any]:
    """Data/ora, profilo, contesto studente, materie e orario in un unico documento."""
    return await get_today_context()


async def _resource_subjects() -> dict[str, Any]:
    """Elenco completo delle materie con i relativi professori."""
    subjects = await _client.get_subjects()
    return {"count": len(subjects), "subjects": [s.model_dump() for s in subjects]}


async def _resource_notices() -> dict[str, Any]:
    """Elenco delle circolari (bacheca) senza segnarle come lette."""
    notices = await _client.list_notices()
    return {"count": len(notices), "notices": [n.model_dump() for n in notices]}


async def _resource_grades() -> dict[str, Any]:
    """Voti, medie per materia e materie insufficienti."""
    return await get_grades()


async def _resource_absences() -> dict[str, Any]:
    """Assenze, ritardi e uscite anticipate, con quelle da giustificare."""
    return await get_absences()


async def _resource_homework(days: str) -> dict[str, Any]:
    """Compiti e consegne dei prossimi `days` giorni (1-60, default 7)."""
    return await get_homework(days_ahead=_parse_days(days))


async def _resource_agenda(start_date: str, end_date: str) -> dict[str, Any]:
    """Eventi dell'agenda (compiti, verifiche, note) nel periodo indicato."""
    return await get_agenda(
        start_date=_parse_date(start_date, today_rome_str()),
        end_date=_parse_date(end_date, ""),
    )


async def _resource_lessons(start_date: str, end_date: str) -> dict[str, Any]:
    """Lezioni svolte e argomenti spiegati nel periodo indicato."""
    return await get_lessons(
        start_date=_parse_date(start_date, ""),
        end_date=_parse_date(end_date, today_rome_str()),
    )


mcp.resource(
    "classeviva://profile",
    name="profile",
    title="Profilo, contesto e orario",
    mime_type="application/json",
)(_resource_profile)
mcp.resource(
    "classeviva://subjects",
    name="subjects",
    title="Materie e professori",
    mime_type="application/json",
)(_resource_subjects)
mcp.resource(
    "classeviva://notices",
    name="notices",
    title="Circolari della bacheca",
    mime_type="application/json",
)(_resource_notices)

if not READ_ONLY_MODE:
    mcp.tool()(update_student_context)
    mcp.tool()(save_class_timetable)
    mcp.tool()(get_homework)
    mcp.tool()(get_agenda)
    mcp.tool()(get_lessons)
    mcp.tool()(get_grades)
    mcp.tool()(calculate_grade_target)
    mcp.tool()(get_absences)
    mcp.tool()(get_snapshot)
    mcp.tool()(list_didactics)
    mcp.tool()(search_materials)
    mcp.tool()(get_classroom_announcements)
    mcp.tool()(download_didactics_item)
    mcp.tool()(read_didactics_item)
    mcp.tool(structured_output=False)(prepare_attachment)
    for _kind, _mime in MIME_TYPES.items():
        _register_attachment_resource(_kind, _mime)
    mcp.tool()(get_calendar)
    mcp.tool()(get_notes)
    mcp.tool()(get_documents)
    mcp.tool()(get_schoolbooks)
    mcp.prompt()(setup)
    mcp.prompt()(daily_brief)
    mcp.prompt()(recovery_plan)
    mcp.prompt(name="recap-settimanale")(recap_settimanale)
    mcp.prompt(name="piano-recupero-materie")(piano_recupero_materie)
    # Personal resources follow the same rule as the personal tools.
    mcp.resource(
        "classeviva://grades",
        name="grades",
        title="Voti e medie",
        mime_type="application/json",
    )(_resource_grades)
    mcp.resource(
        "classeviva://absences",
        name="absences",
        title="Assenze e ritardi",
        mime_type="application/json",
    )(_resource_absences)
    mcp.resource(
        "classeviva://homework/{days}",
        name="homework",
        title="Compiti e consegne",
        mime_type="application/json",
    )(_resource_homework)
    mcp.resource(
        "classeviva://agenda/{start_date}/{end_date}",
        name="agenda",
        title="Agenda scolastica",
        mime_type="application/json",
    )(_resource_agenda)
    mcp.resource(
        "classeviva://lessons/{start_date}/{end_date}",
        name="lessons",
        title="Lezioni e argomenti",
        mime_type="application/json",
    )(_resource_lessons)
else:
    # In read-only mode only `notices_brief` makes sense: the other prompts
    # drive tools that are intentionally not registered here.
    mcp.prompt()(notices_brief)

# `notices_brief` is useful in personal mode too: it only uses `list_notices`
# and `read_notice_pdf` (always registered) and it is the prompt that asks for
# confirmation before marking a notice as read.
if not READ_ONLY_MODE:
    mcp.prompt()(notices_brief)
