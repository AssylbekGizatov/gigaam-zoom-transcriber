"""Explicit local transcript exports, without network calls or overwriting files.

TXT, Markdown and JSON iterate the SQLite store. PDF paginates each line as it
arrives (ReportLab still retains its PDF page objects). python-docx retains the
document tree, so large meetings should use TXT or JSON on small computers.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Iterable

EXPORT_FORMATS = ("TXT", "MD", "DOCX", "PDF", "JSON")
MAX_DOCX_CHARACTERS = 2_000_000
MAX_PDF_PAGES = 1000
PDF_GROUP_GAP_SECONDS = 2.0
MAX_PDF_GROUP_CHARACTERS = 6000
TITLE = "Транскрипция встречи Zoom"
INFERRED_NAME_NOTE = "имя восстановлено по соседним репликам"
# Retained for archived RTMS sessions; desktop capture has its own note below.
TIMING_NOTE = (
    "Метки реплик приблизительные. "
    "Участник определяется по идентификатору источника Zoom; общий микрофон не разделяется на людей. "
    "Предварительный текст может измениться. Пропуски аудио перечислены отдельно."
)
_SENSITIVE = re.compile(r"secret|token|password|authorization|credential|signature|passcode|join_url|meeting_url", re.I)
_SEGMENT_FIELDS = ("id", "speaker_id", "display_name", "start", "end", "text", "status", "source_epoch", "attribution", "attribution_reason")


def format_time(seconds: float) -> str:
    if not math.isfinite(float(seconds)):
        raise ValueError("Некорректная метка времени")
    value = max(0, round(float(seconds) * 1000))
    hours, value = divmod(value, 3_600_000)
    minutes, value = divmod(value, 60_000)
    whole, millis = divmod(value, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole:02d}.{millis:03d}"


def _mapping(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if is_dataclass(value):
        return asdict(value)
    try:
        return dict(value)
    except (TypeError, ValueError):
        return {key: getattr(value, key) for key in _SEGMENT_FIELDS if hasattr(value, key)}


def _safe_metadata(value: Any) -> Any:
    """Allow JSON values and remove authentication fields, including nested ones.

    This is defense in depth: the store must never contain credentials in the
    first place. Recognized speech itself is user data and is not redacted.
    """
    if isinstance(value, dict):
        return {str(k): _safe_metadata(v) for k, v in value.items() if not _SENSITIVE.search(str(k))}
    if isinstance(value, (list, tuple)):
        return [_safe_metadata(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return str(value)


def _record(segment: Any) -> dict:
    values = _mapping(segment)
    result = {key: values.get(key) for key in _SEGMENT_FIELDS}
    result["display_name"] = str(result["display_name"] or "Неизвестный участник")
    result["speaker_id"] = str(result["speaker_id"] or "unknown")
    result["status"] = str(result["status"] or "final")
    result["text"] = str(result["text"] or "")
    for key in ("start", "end"):
        result[key] = float(result[key] or 0)
        if not math.isfinite(result[key]) or result[key] < 0:
            raise ValueError("Некорректные метки времени в хранилище")
    if result["end"] < result["start"]:
        raise ValueError("Конец реплики предшествует началу")
    return result


def _label(record: dict) -> str:
    name = record["display_name"]
    if record.get("attribution") == "inferred_gap_fill":
        name += f" ({INFERRED_NAME_NOTE})"
    return (f"[{format_time(record['start'])} - {format_time(record['end'])}] "
            f"{name} [ID {record['speaker_id']}; "
            f"epoch {record['source_epoch']}; {record['status']}; {record.get('attribution') or 'zoom_source_id'}; segment {record['id']}]")


def _events(store: Any) -> Iterable[dict]:
    if hasattr(store, "iter_events"):
        for event in store.iter_events():
            yield _safe_metadata(_mapping(event))
        return  # A unified event stream already owns participant/gap events.
    elif hasattr(store, "iter_gaps"):
        for event in store.iter_gaps():
            yield {"kind": "audio_gap", **_safe_metadata(_mapping(event))}
    if hasattr(store, "iter_participant_events"):
        for event in store.iter_participant_events():
            yield {"kind": "participant_event", **_safe_metadata(_mapping(event))}


def _timing_note(metadata: dict) -> str:
    if metadata.get("capture_mode") == "desktop_loopback" or metadata.get("time_basis") == "local_capture":
        return ("Время от включения локального захвата; более ранняя речь недоступна. "
                "Звук выбранного выхода Windows смешанный. ID локальные, это не Zoom ID. "
                "zoom_ocr_hint — имя с экрана в настроенной области Speaker View (OCR, возможны ошибки), "
                "inferred_gap_fill — имя предположено по соседним подтверждённым репликам, "
                "local_microphone — ваш микрофон, unattributed_mix — имя неизвестно, "
                "manual — имя исправлено пользователем. Одновременная речь не разделяется. "
                "Аудио и видео не сохранялись; распознавание выполнялось на этом компьютере.")
    if metadata.get("time_basis") == "track":
        return ("Время от начала каждой дорожки. Общая шкала встречи не установлена. "
                "Имена взяты из названий файлов Zoom, ID обозначают дорожки, а не участников Zoom.")
    if metadata.get("time_basis") == "meeting":
        origin = "Время отсчитывается от подтверждённого начала встречи Zoom. "
    elif metadata.get("time_basis") == "first_audio":
        origin = "Время отсчитывается от первого полученного аудиопакета; начало сессии RTMS и встречи неизвестно. "
    else:
        origin = "Время отсчитывается от начала локально получаемой сессии RTMS, а не от начала всей встречи. "
    return origin + TIMING_NOTE


def _md(value: str) -> str:
    return re.sub(r"([\\`*_{}\[\]<>#!|])", r"\\\1", value)


def _text(store: Any, stream: Any, markdown: bool, metadata: dict) -> None:
    escape = _md if markdown else str
    stream.write(("# " if markdown else "") + TITLE + "\n\n" + _timing_note(metadata) + "\n\n")
    if metadata:
        stream.write(escape("Метаданные: " + json.dumps(metadata, ensure_ascii=False)) + "\n\n")
    for value in store.iter_segments():
        record = _record(value)
        label = escape(_label(record))
        stream.write((f"**{label}**" if markdown else label) + "\n\n")
        stream.write(escape(record["text"]) + "\n\n")
    stream.write(("## " if markdown else "") + "События и пропуски\n\n")
    found = False
    for event in _events(store):
        found = True
        stream.write(escape(json.dumps(event, ensure_ascii=False)) + "\n\n")
    if not found:
        stream.write("Нет зарегистрированных событий.\n")


def _json(store: Any, stream: Any, metadata: dict) -> None:
    stream.write('{"schema_version":2,"timing":')
    json.dump({"meeting": "meeting_seconds", "first_audio": "first_audio_seconds",
               "track": "track_seconds", "local_capture": "local_capture_seconds"}.get(
        metadata.get("time_basis"), "rtms_session_seconds"), stream)
    stream.write(',"note":')
    json.dump(_timing_note(metadata), stream, ensure_ascii=False)
    stream.write(',"metadata":')
    json.dump(metadata, stream, ensure_ascii=False, allow_nan=False)
    stream.write(',"segments":[')
    first = True
    for value in store.iter_segments():
        if not first:
            stream.write(",")
        first = False
        json.dump(_record(value), stream, ensure_ascii=False, allow_nan=False)
    stream.write('],"participants":[')
    first = True
    if hasattr(store, "iter_participants"):
        for participant in store.iter_participants():
            if not first:
                stream.write(",")
            first = False
            json.dump(_safe_metadata(_mapping(participant)), stream, ensure_ascii=False, allow_nan=False)
    stream.write('],"events":[')
    first = True
    for event in _events(store):
        if not first:
            stream.write(",")
        first = False
        json.dump(event, stream, ensure_ascii=False, allow_nan=False)
    stream.write("]}\n")


def _font_path() -> Path:
    roots = [Path(__file__).resolve().parents[1]]
    if getattr(sys, "frozen", False):
        roots.insert(0, Path(sys.executable).resolve().parent)
    if getattr(sys, "_MEIPASS", None):
        roots.insert(0, Path(sys._MEIPASS))
    for root in roots:
        for path in (root / "fonts" / "DejaVuSans.ttf", root / "gigaam_zoom" / "fonts" / "DejaVuSans.ttf"):
            if path.is_file():
                return path
    raise FileNotFoundError("Не найден локальный шрифт fonts/DejaVuSans.ttf для PDF")


def _lines(store: Any, metadata: dict) -> Iterable[tuple[str, int]]:
    yield TITLE, 17
    yield _timing_note(metadata), 9
    if metadata:
        yield "Метаданные: " + json.dumps(metadata, ensure_ascii=False), 9
    for value in store.iter_segments():
        record = _record(value)
        yield _label(record), 9
        yield record["text"], 11
    yield "События и пропуски", 14
    found = False
    for event in _events(store):
        found = True
        yield json.dumps(event, ensure_ascii=False), 9
    if not found:
        yield "Нет зарегистрированных событий.", 10


def _wrapped(text: str, width: float, font: str, size: int) -> Iterable[str]:
    """Wrap incrementally, including unbroken IDs and Unicode strings."""
    from reportlab.pdfbase import pdfmetrics
    for paragraph in text.replace("\r", "").split("\n"):
        line = ""
        for match in re.finditer(r"\S+|\s+", paragraph):
            token = match.group()
            if line and pdfmetrics.stringWidth(line + token, font, size) > width:
                yield line.rstrip()
                line = ""
            if not line:
                token = token.lstrip()
            # Very long source IDs must still fit the physical page width.
            for char in token:
                if line and pdfmetrics.stringWidth(line + char, font, size) > width:
                    yield line
                    line = ""
                line += char
        yield line.rstrip()


def _pdf_time(seconds: float) -> str:
    """Whole elapsed seconds, independent of the exporting computer's timezone."""
    value = max(0, math.floor(seconds))
    hours, value = divmod(value, 3600)
    minutes, whole = divmod(value, 60)
    return f"{hours:02d}:{minutes:02d}:{whole:02d}"


def _pdf_date(metadata: dict) -> str | None:
    value = metadata.get("started_at_utc")
    if not isinstance(value, str):
        return None
    try:
        started = datetime.fromisoformat(value)
    except ValueError:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return f"Дата захвата: {started:%d.%m.%Y} (время не указано)"
    # Do not silently reinterpret a UTC timestamp as the exporter machine's local time.
    offset = started.utcoffset()
    if offset is None:
        zone = "часовой пояс не указан"
    elif offset.total_seconds() == 0:
        zone = "UTC"
    else:
        total = int(offset.total_seconds())
        sign = "+" if total >= 0 else "−"
        hours, remainder = divmod(abs(total), 3600)
        minutes, seconds = divmod(remainder, 60)
        zone = f"UTC{sign}{hours:02d}:{minutes:02d}"
        if seconds:
            zone += f":{seconds:02d}"
    return f"Начало захвата: {started:%d.%m.%Y · %H:%M} ({zone})"


def _pdf_clock_note(metadata: dict) -> str:
    if metadata.get("time_basis") == "track":
        return "Время от начала каждой дорожки; единой шкалы встречи нет."
    if metadata.get("time_basis") == "meeting":
        return "Время от начала встречи."
    return "Время от начала захвата. Более ранняя речь не включена."


def _pdf_turns(store: Any) -> Iterable[dict]:
    """Group nearby pieces in one pass; keep at most one bounded group in memory.

    A source, epoch, exact name, attribution or status change starts a new turn.
    Diagnostic reasons do not split the same speaker's sentence. A single input
    segment may exceed the group cap and is passed through without an extra copy.
    """
    current = None
    key = None
    for value in store.iter_segments():
        record = _record(value)
        candidate_key = tuple(record.get(field) for field in (
            "speaker_id", "display_name", "source_epoch", "attribution", "status"))
        text = record["text"].strip()
        if not text:
            if current is not None:
                yield current
                current = None
            key = None
            continue
        if (current is not None and key == candidate_key
                and 0 <= record["start"] - current["end"] <= PDF_GROUP_GAP_SECONDS
                and len(current["text"]) + 1 + len(text) <= MAX_PDF_GROUP_CHARACTERS):
            current["text"] += " " + text
            current["end"] = record["end"]
        else:
            if current is not None:
                yield current
            current = {**record, "text": text}
            key = candidate_key
    if current is not None:
        yield current


def _pdf_incomplete(metadata: dict) -> bool:
    if metadata.get("partial_transcript") is True or metadata.get("session_error"):
        return True
    for group in ("capture_metrics", "pipeline_metrics"):
        values = metadata.get(group, {})
        if not isinstance(values, dict):
            continue
        for field in ("dropped_seconds", "hardware_overflows", "clock_discontinuities"):
            value = values.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
                return True
    return False


def _pdf(store: Any, stream: Any, metadata: dict) -> None:
    """Reader-facing PDF. Technical metadata remains in the other export formats."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen.canvas import Canvas
    font = "GigaAMZoomDejaVu"
    if font not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font, str(_font_path())))
    canvas = Canvas(stream, pagesize=A4, pageCompression=1)
    canvas.setTitle(TITLE)
    canvas.setAuthor("")
    canvas.setCreator("GigaAM Zoom Transcriber")
    width, height = A4
    margin, bottom, y, page = 48, 50, height - 52, 1
    body_x = margin + 86
    body_width = width - margin - body_x
    ink, muted, accent = "#26323B", "#697782", "#294C60"

    def footer():
        canvas.setFillColor(muted)
        canvas.setFont(font, 8)
        canvas.drawRightString(width - margin, 27, str(page))

    def new_page():
        nonlocal y, page
        footer()
        if page >= MAX_PDF_PAGES:
            raise ValueError("PDF превышает 1000 страниц. Экспортируйте длинную встречу в TXT или JSON.")
        canvas.showPage()
        page += 1
        canvas.setFillColor(muted)
        canvas.setFont(font, 8)
        canvas.drawString(margin, height - 33, TITLE)
        canvas.setStrokeColor("#DCE2E6")
        canvas.line(margin, height - 42, width - margin, height - 42)
        y = height - 64

    def reserve(points):
        if y - points < bottom:
            new_page()

    def line(text, x, size=10.5, color=ink, leading=15.5):
        nonlocal y
        reserve(leading)
        canvas.setFillColor(color)
        canvas.setFont(font, size)
        canvas.drawString(x, y, text)
        y -= leading

    def paragraph(text, x, available, size=10.5, color=ink, leading=15.5):
        for part in _wrapped(text, available, font, size):
            line(part, x, size, color, leading)

    paragraph(TITLE, margin, width - 2 * margin, size=21, color=accent, leading=28)
    date = _pdf_date(metadata)
    if date:
        paragraph(date, margin, width - 2 * margin, size=9, color=muted, leading=14)
    paragraph(_pdf_clock_note(metadata), margin, width - 2 * margin, size=9, color=muted, leading=14)
    y -= 8
    canvas.setStrokeColor("#DCE2E6")
    canvas.line(margin, y, width - margin, y)
    y -= 22
    if _pdf_incomplete(metadata):
        paragraph("Транскрипция неполная: часть речи могла не сохраниться.",
                  margin, width - 2 * margin, size=9, color="#805A28", leading=14)
        y -= 12

    found = False
    for turn in _pdf_turns(store):
        found = True
        name_lines = list(_wrapped(turn["display_name"], body_width, font, 11))
        notes = []
        if turn.get("attribution") == "inferred_gap_fill":
            notes.append(INFERRED_NAME_NOTE.capitalize() + ".")
        elif turn.get("attribution") == "manual":
            notes.append("Имя исправлено вручную.")
        if turn["status"] != "final":
            notes.append("Предварительный текст; возможны изменения.")
        # Keep an ordinary heading with its first two lines of text.
        reserve(min(100, len(name_lines) * 15 + len(notes) * 15 + 32))
        canvas.setFillColor(muted)
        canvas.setFont(font, 8.5)
        canvas.drawString(margin, y, _pdf_time(turn["start"]))
        if math.floor(turn["end"]) > math.floor(turn["start"]):
            canvas.drawString(margin, y - 13, "— " + _pdf_time(turn["end"]))
        for name_line in name_lines:
            line(name_line, body_x, size=11, color=accent, leading=15)
        for note in notes:
            paragraph(note, body_x, body_width, size=8.5, color=muted, leading=12)
        y -= 4
        paragraph(turn["text"], body_x, body_width)
        y -= 16
    if not found:
        paragraph("В этом сеансе нет сохранённого текста.", margin, width - 2 * margin)

    gaps_found = False
    for event in _events(store):
        if event.get("kind") != "audio_gap":
            continue
        try:
            start, end = float(event["start"]), float(event["end"])
            valid = math.isfinite(start) and math.isfinite(end) and 0 <= start <= end
        except (KeyError, TypeError, ValueError):
            valid = False
        if not gaps_found:
            reserve(65)
            y -= 5
            paragraph("Пропуски аудио", margin, width - 2 * margin, size=12, color=accent, leading=19)
            paragraph("В этих интервалах часть речи могла не попасть в текст.",
                      margin, width - 2 * margin, size=9, color=muted, leading=14)
            gaps_found = True
        text = f"{_pdf_time(start)} — {_pdf_time(end)}" if valid else "Интервал не установлен."
        paragraph(text, margin, width - 2 * margin, size=9, color=muted, leading=14)
    footer()
    canvas.save()


def _docx(store: Any, stream: Any, metadata: dict) -> None:
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor
    document = Document()
    section = document.sections[0]
    section.top_margin = section.bottom_margin = Inches(0.7)
    section.left_margin = section.right_margin = Inches(0.75)
    normal = document.styles["Normal"]
    normal.font.name = "Arial"
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(7)
    title = document.styles["Title"]
    title.font.name = "Arial"
    title.font.size = Pt(20)
    title.font.color.rgb = RGBColor(0, 0, 0)
    document.core_properties.title = TITLE
    document.core_properties.author = ""
    document.core_properties.last_modified_by = ""
    document.core_properties.comments = ""
    first = True
    characters = 0
    for text, size in _lines(store, metadata):
        characters += len(text)
        if characters > MAX_DOCX_CHARACTERS:
            raise ValueError("DOCX превышает 2 миллиона символов. Экспортируйте длинную встречу в TXT или JSON.")
        if first:
            document.add_paragraph(text, style="Title")
            first = False
        else:
            paragraph = document.add_paragraph(text)
            paragraph.paragraph_format.keep_with_next = size in (14,) or text.startswith("[")
            for run in paragraph.runs:
                run.font.size = Pt(size)
                run.bold = size == 14
    document.save(stream)


def _destination(path: Path | str) -> Path:
    text = str(path)
    if text.startswith(("\\\\", "//")) or "://" in text:
        raise ValueError("Выберите локальную папку компьютера")
    target = Path(path).expanduser().absolute()
    if not target.parent.is_dir():
        raise FileNotFoundError("Папка экспорта не существует")
    from .config import local_directory
    local_directory(str(target.parent))
    # Reject a symlinked network destination too, when detectable by the OS.
    resolved = str(target.parent.resolve())
    if resolved.startswith(("\\\\", "//")):
        raise ValueError("Сетевая папка экспорта не поддерживается")
    return target


def export_transcript(store: Any, path: Path | str, format: str) -> Path:
    """Create a selected local file; failures remove only this new partial file."""
    kind = format.upper().lstrip(".")
    if kind not in EXPORT_FORMATS:
        raise ValueError("Поддерживаются TXT, MD, JSON, DOCX и PDF")
    target = _destination(path)
    metadata = _safe_metadata(store.get_metadata())
    created = False
    try:
        if kind in ("TXT", "MD", "JSON"):
            with target.open("x", encoding="utf-8", newline="\n") as stream:
                created = True
                if kind == "JSON":
                    _json(store, stream, metadata)
                else:
                    _text(store, stream, kind == "MD", metadata)
        else:
            with target.open("xb") as stream:
                created = True
                (_pdf if kind == "PDF" else _docx)(store, stream, metadata)
    except BaseException:
        if created:
            target.unlink(missing_ok=True)
        raise
    return target


def default_export_name(format: str) -> str:
    return "Транскрипция_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f") + "." + format.lower().lstrip(".")
