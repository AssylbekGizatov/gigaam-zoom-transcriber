import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from gigaam_zoom.exports import EXPORT_FORMATS, INFERRED_NAME_NOTE, _pdf_turns, export_transcript, format_time


class FakeStore:
    def __init__(self, count=3):
        self.count = count
        self.calls = 0

    def iter_segments(self):
        self.calls += 1
        for index in range(self.count):
            yield {"id": str(index), "speaker_id": f"zoom:{index % 2}",
                   "display_name": "Асылбек" if index % 2 else "Same [name]",
                   "start": index + 0.125, "end": index + 0.9,
                   "text": "Қазақ тілі Ә Ғ Қ Ң Ө Ұ Ү Һ І. Русский. English <xml> & **text**.",
                   "status": "interim" if index == 0 else "final", "source_epoch": "epoch1"}

    def get_metadata(self):
        return {"meeting_id": "public-test", "secret": "DO_NOT_EXPORT",
                "nested": {"access_token": "DO_NOT_EXPORT", "allowed": "yes"}}

    def iter_events(self):
        yield {"kind": "audio_gap", "start": 3, "end": 5,
               "reason": "reconnect", "authorization": "DO_NOT_EXPORT"}


class ProvenanceStore(FakeStore):
    def get_metadata(self):
        return {"capture_mode": "desktop_loopback", "time_basis": "local_capture"}

    def iter_segments(self):
        rows = (("ПрямоеИмя", "zoom_ocr_hint", "confirmed"),
                ("ВосстановленноеИмя", "inferred_gap_fill", "no_observations"),
                ("ИсправленноеИмя", "manual", "manual_correction"),
                ("АрхивноеИмя", None, None))
        for index, (name, attribution, reason) in enumerate(rows):
            row = {"id": str(index), "speaker_id": "local:zoom-ocr:source", "display_name": name,
                   "start": index, "end": index + .5, "text": f"Реплика {index} сохранена.",
                   "status": "final", "source_epoch": "desktop"}
            if attribution is not None:
                row.update(attribution=attribution, attribution_reason=reason)
            yield row


class PdfStore:
    def __init__(self, rows, metadata=None, events=()):
        self.rows, self.metadata, self.events = rows, metadata or {}, events
        self.calls = 0

    def get_metadata(self):
        return self.metadata

    def iter_segments(self):
        self.calls += 1
        if self.calls != 1:
            raise AssertionError("PDF read the transcript more than once")
        yield from self.rows

    def iter_events(self):
        yield from self.events


def pdf_row(index, text, **changes):
    return {"id": "INTERNAL_SEGMENT_" + str(index), "speaker_id": "INTERNAL_SOURCE",
            "display_name": "Алия", "start": index, "end": index + .8, "text": text,
            "status": "final", "source_epoch": "INTERNAL_EPOCH", "attribution": "zoom_ocr_hint",
            "attribution_reason": "INTERNAL_REASON", **changes}


class ExportTests(unittest.TestCase):
    def test_pdf_groups_word_fragments_and_omits_technical_metadata(self):
        from pypdf import PdfReader

        words = ["Қазақ", "тілі.", "Русский.", "English <xml> & **text**."]
        rows = [pdf_row(index, word, attribution_reason=f"reason_{index}") for index, word in enumerate(words)]
        store = PdfStore(rows, {
            "started_at_utc": "2026-11-23T09:45:00+05:30", "time_basis": "local_capture",
            "debug_data": "SHOULD_NOT_APPEAR" * 4000, "secret": "PRIVATE_SECRET",
        }, [{"kind": "participant_event", "event": "PRIVATE_EVENT", "display_name": "PRIVATE_EVENT_NAME"}])
        with tempfile.TemporaryDirectory() as directory:
            path = export_transcript(store, Path(directory) / "readable.pdf", "PDF")
            reader = PdfReader(path)
            text = " ".join(" ".join(page.extract_text() for page in reader.pages).split())
        self.assertEqual(len(reader.pages), 1)
        self.assertEqual(text.count("Алия"), 1)
        self.assertIn(" ".join(words), text)
        self.assertIn("23.11.2026 · 09:45 (UTC+05:30)", text)
        self.assertIn("00:00:00", text)
        for marker in ("INTERNAL_", "SHOULD_NOT_APPEAR", "PRIVATE_", "Метаданные:", "[ID",
                       "epoch", "zoom_ocr_hint", "reason_", "События и пропуски"):
            self.assertNotIn(marker, text)
        self.assertEqual(store.calls, 1)

    def test_pdf_grouping_respects_source_epoch_name_provenance_status_and_long_gaps(self):
        rows = [pdf_row(0, "один"), pdf_row(1, "два", attribution_reason="different_reason"),
                pdf_row(2, "три", source_epoch="next_epoch"),
                pdf_row(3, "четыре", source_epoch="next_epoch", speaker_id="another_source"),
                pdf_row(4, "пять", source_epoch="next_epoch", speaker_id="another_source", display_name="Ерлан"),
                pdf_row(5, "шесть", source_epoch="next_epoch", speaker_id="another_source", display_name="Ерлан", attribution="manual"),
                pdf_row(6, "семь", source_epoch="next_epoch", speaker_id="another_source", display_name="Ерлан", attribution="manual", status="preliminary"),
                pdf_row(10, "восемь", source_epoch="next_epoch", speaker_id="another_source", display_name="Ерлан", attribution="manual", status="preliminary")]
        self.assertEqual([row["text"] for row in _pdf_turns(PdfStore(rows))],
                         ["один два", "три", "четыре", "пять", "шесть", "семь", "восемь"])

    def test_pdf_grouping_starts_output_before_consuming_an_entire_speaker_turn(self):
        visited = []
        def rows():
            for index in range(100_000):
                visited.append(index)
                if len(visited) > 10:
                    raise AssertionError("The renderer materialized a complete speaker turn")
                yield pdf_row(index, "слово")
        with patch("gigaam_zoom.exports.MAX_PDF_GROUP_CHARACTERS", 32):
            first = next(iter(_pdf_turns(PdfStore(rows()))))
        self.assertLessEqual(len(first["text"]), 32)
        self.assertEqual(len(visited), 6)

    def test_pdf_dates_do_not_invent_a_timezone_or_time_of_day(self):
        from pypdf import PdfReader

        cases = (("2026-11-23T09:45:00", "09:45 (часовой пояс не указан)"),
                 ("2026-11-23", "Дата захвата: 23.11.2026 (время не указано)"),
                 ("not-a-date-private-value", None))
        with tempfile.TemporaryDirectory() as directory:
            for index, (date, expected) in enumerate(cases):
                with self.subTest(date=date):
                    store = PdfStore([pdf_row(1, "Текст.")], {"started_at_utc": date})
                    path = export_transcript(store, Path(directory) / f"date-{index}.pdf", "PDF")
                    text = " ".join(PdfReader(path).pages[0].extract_text().split())
                    if expected:
                        self.assertIn(expected, text)
                    else:
                        self.assertNotIn("Начало захвата:", text)
                    self.assertNotIn("UTC", text)
                    self.assertNotIn("private-value", text)

    def test_pdf_incomplete_and_gap_notes_are_human_readable_without_raw_errors(self):
        from pypdf import PdfReader

        store = PdfStore([pdf_row(0, "Сохранённый текст.")],
                         {"partial_transcript": True, "session_error": "PRIVATE_EXCEPTION_TRACEBACK"},
                         [{"kind": "audio_gap", "start": 3.2, "end": 5.9, "reason": "PRIVATE_BACKEND_CODE"},
                          {"kind": "audio_gap", "start": "PRIVATE_BROKEN_TIME"}])
        with tempfile.TemporaryDirectory() as directory:
            path = export_transcript(store, Path(directory) / "partial.pdf", "PDF")
            text = " ".join(PdfReader(path).pages[0].extract_text().split())
        self.assertIn("Транскрипция неполная", text)
        self.assertIn("Пропуски аудио", text)
        self.assertIn("00:00:03 — 00:00:05", text)
        self.assertIn("Интервал не установлен", text)
        self.assertNotIn("PRIVATE_", text)

    def test_pdf_long_paragraph_paginates_without_clipping_or_losing_unicode(self):
        from pypdf import PdfReader
        from reportlab.pdfbase import pdfmetrics

        words = [f"слово{index:04}" for index in range(1100)]
        body = "Қазақ тілі Ә Ғ Қ Ң Ө Ұ Ү Һ І. " + " ".join(words) + " " + "Ж" * 900
        store = PdfStore([pdf_row(0, body, end=120)])
        with tempfile.TemporaryDirectory() as directory:
            path = export_transcript(store, Path(directory) / "long.pdf", "PDF")
            reader = PdfReader(path)
            self.assertGreater(len(reader.pages), 2)
            pages = []
            for page in reader.pages:
                def check_bounds(text, cm, tm, font, size):
                    if not text.strip():
                        return
                    self.assertGreaterEqual(tm[5], 25)
                    self.assertLessEqual(tm[5], float(page.mediabox.height) - 20)
                    for line in text.splitlines():
                        self.assertLessEqual(tm[4] + pdfmetrics.stringWidth(line, "GigaAMZoomDejaVu", size),
                                             float(page.mediabox.width) - 40 + .1)
                pages.append(page.extract_text(visitor_text=check_bounds))
            text = " ".join(pages)
        for word in words:
            self.assertIn(word, text)
        self.assertIn("Қазақ тілі Ә Ғ Қ Ң Ө Ұ Ү Һ І.", text)
        self.assertEqual(text.count("Ж"), 900)
        self.assertEqual(store.calls, 1)

    def test_inferred_names_are_marked_in_human_exports_without_relabelling_other_rows(self):
        from docx import Document
        from pypdf import PdfReader

        with tempfile.TemporaryDirectory() as directory:
            for kind in ("TXT", "DOCX", "PDF"):
                with self.subTest(kind=kind):
                    path = export_transcript(ProvenanceStore(), Path(directory) / f"provenance.{kind.lower()}", kind)
                    if kind == "DOCX":
                        text = " ".join(p.text for p in Document(path).paragraphs)
                    elif kind == "PDF":
                        text = " ".join(page.extract_text() for page in PdfReader(path).pages)
                    else:
                        text = path.read_text(encoding="utf-8")
                    text = " ".join(text.split())
                    if kind == "PDF":
                        self.assertIn("ВосстановленноеИмя " + INFERRED_NAME_NOTE.capitalize(), text)
                        self.assertIn("Имя исправлено вручную", text)
                        self.assertNotIn("[ID", text)
                        self.assertNotIn("inferred_gap_fill", text)
                    else:
                        self.assertIn(f"ВосстановленноеИмя ({INFERRED_NAME_NOTE}) [ID", text)
                        self.assertIn("inferred_gap_fill", text)
                        self.assertIn("ID локальные, это не Zoom ID", text)
                        self.assertIn("имя с экрана", text)
                        self.assertIn("имя предположено по соседним подтверждённым репликам", text)
                    self.assertEqual(text.casefold().count(INFERRED_NAME_NOTE), 1)
                    for name in ("ПрямоеИмя", "ИсправленноеИмя", "АрхивноеИмя"):
                        self.assertIn(name + (" [ID" if kind != "PDF" else ""), text)
                    for index in range(4):
                        self.assertIn(f"Реплика {index} сохранена.", text)
                    self.assertNotIn("Участник определяется по идентификатору источника Zoom", text)
                    self.assertNotIn("RTMS", text)

    def test_local_capture_clock_uses_desktop_note_even_without_capture_mode(self):
        class LegacyDesktop(ProvenanceStore):
            def get_metadata(self):
                return {"time_basis": "local_capture"}

        with tempfile.TemporaryDirectory() as directory:
            path = export_transcript(LegacyDesktop(), Path(directory) / "desktop.txt", "TXT")
            text = path.read_text(encoding="utf-8")
        self.assertIn("ID локальные, это не Zoom ID", text)
        self.assertNotIn("Участник определяется по идентификатору источника Zoom", text)
        self.assertNotIn("RTMS", text)

    def test_json_keeps_provenance_and_unmodified_names_for_new_and_legacy_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = export_transcript(ProvenanceStore(), Path(directory) / "provenance.json", "JSON")
            rows = json.loads(path.read_text(encoding="utf-8"))["segments"]
        self.assertEqual(rows[1]["display_name"], "ВосстановленноеИмя")
        self.assertEqual(rows[1]["attribution"], "inferred_gap_fill")
        self.assertEqual(rows[1]["attribution_reason"], "no_observations")
        self.assertEqual(rows[2]["display_name"], "ИсправленноеИмя")
        self.assertEqual(rows[2]["attribution_reason"], "manual_correction")
        self.assertEqual(rows[3]["display_name"], "АрхивноеИмя")
        self.assertIsNone(rows[3]["attribution_reason"])

    def test_text_formats_and_json_preserve_ids_times_status_and_gap(self):
        with tempfile.TemporaryDirectory() as directory:
            for kind in ("TXT", "MD", "JSON"):
                with self.subTest(kind=kind):
                    store = FakeStore()
                    path = export_transcript(store, Path(directory) / ("meeting." + kind.lower()), kind)
                    text = path.read_text(encoding="utf-8")
                    for value in ("Қазақ", "Русский", "English", "zoom:1", "epoch1", "interim", "final"):
                        self.assertIn(value, text)
                    self.assertIn(r"audio\_gap" if kind == "MD" else "audio_gap", text)
                    self.assertNotIn("DO_NOT_EXPORT", text)
                    self.assertEqual(store.calls, 1)
                    if kind == "JSON":
                        data = json.loads(text)
                        self.assertEqual(data["segments"][0]["start"], 0.125)
                        self.assertEqual(data["segments"][0]["end"], 0.9)
                        self.assertEqual(data["metadata"]["nested"], {"allowed": "yes"})
                        self.assertEqual(data["events"][0]["kind"], "audio_gap")
                    elif kind == "MD":
                        self.assertIn(r"\<xml\>", text)
                        self.assertIn(r"\[name\]", text)

    def test_never_overwrite_any_export_format(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "existing"
            path.write_bytes(b"original")
            for kind in EXPORT_FORMATS:
                with self.subTest(kind=kind), self.assertRaises(FileExistsError):
                    export_transcript(FakeStore(), path, kind)
                self.assertEqual(path.read_bytes(), b"original")

    def test_failed_export_removes_own_partial_file(self):
        class Broken(FakeStore):
            def iter_segments(self):
                yield next(super().iter_segments())
                raise RuntimeError("simulated disk/reader error")
        with tempfile.TemporaryDirectory() as directory:
            for kind in ("TXT", "MD", "JSON"):
                path = Path(directory) / kind
                with self.assertRaises(RuntimeError):
                    export_transcript(Broken(), path, kind)
                self.assertFalse(path.exists())

    def test_invalid_times_are_not_silently_exported(self):
        class Broken(FakeStore):
            def iter_segments(self):
                row = next(super().iter_segments())
                row["end"] = float("nan")
                yield row
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            with self.assertRaises(ValueError):
                export_transcript(Broken(), path, "JSON")
            self.assertFalse(path.exists())

    def test_large_text_export_does_not_materialize_transcript(self):
        # Generator raises if treated as a sequence; one pass is required.
        class SinglePass(FakeStore):
            def iter_segments(self):
                if self.calls:
                    raise AssertionError("second transcript read")
                return super().iter_segments()
        with tempfile.TemporaryDirectory() as directory:
            store = SinglePass(20000)
            path = export_transcript(store, Path(directory) / "large.json", "JSON")
            self.assertGreater(path.stat().st_size, 1_000_000)
            self.assertEqual(store.calls, 1)

    def test_local_destinations_and_kind(self):
        for path in (r"\\server\share\meeting.txt", "https://example.com/test", "//server/share/test"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                export_transcript(FakeStore(), path, "TXT")
        with self.assertRaises(ValueError):
            export_transcript(FakeStore(), "unsupported", "HTML")
        with self.assertRaises(FileNotFoundError):
            export_transcript(FakeStore(), "missing-export-folder/test.txt", "TXT")

    def test_millisecond_rounding_and_long_meeting(self):
        self.assertEqual(format_time(59.9996), "00:01:00.000")
        self.assertEqual(format_time(360061.123), "100:01:01.123")

    def test_actual_store_gap_and_default_rtms_clock(self):
        from gigaam_zoom.store import Store
        from gigaam_zoom.models import Segment
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "public-test.sqlite3")
            store.append(Segment("1", "zoom-source", "Participant", 1, 2, "test"))
            store.gap("zoom-source", 2, 3, "reconnect", "epoch2")
            store.participant_event("zoom-source", "Participant", "join", "epoch2", 1000)
            store.participant_event("zoom-source", "Renamed", "rename", "epoch2", 2000)
            path = export_transcript(store, Path(directory) / "export.json", "JSON")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["timing"], "rtms_session_seconds")
            self.assertEqual(data["events"][0]["reason"], "reconnect")
            self.assertEqual(data["participants"][0]["speaker_id"], "zoom-source")
            participant_events = [event for event in data["events"] if event["kind"] == "participant_event"]
            self.assertEqual(len(participant_events), 2)
            self.assertEqual(participant_events[-1]["display_name"], "Renamed")
            store.set_metadata("time_basis", "meeting")
            path = export_transcript(store, Path(directory) / "meeting-time.json", "JSON")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["timing"], "meeting_seconds")
            store.set_metadata("time_basis", "first_audio")
            path = export_transcript(store, Path(directory) / "first-audio.json", "JSON")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["timing"], "first_audio_seconds")
            self.assertIn("первого полученного аудиопакета", data["note"])
            store.close()

    def test_docx_contains_unicode_and_ids(self):
        try:
            import docx  # noqa: F401
        except ImportError:
            self.skipTest("python-docx is not installed")
        with tempfile.TemporaryDirectory() as directory:
            path = export_transcript(FakeStore(), Path(directory) / "meeting.docx", "DOCX")
            with zipfile.ZipFile(path) as archive:
                xml = archive.read("word/document.xml").decode("utf-8")
            self.assertIn("Қазақ тілі", xml)
            self.assertIn("zoom:1", xml)
            self.assertNotIn("DO_NOT_EXPORT", xml)

    def test_document_export_limits_clean_up_partial_files(self):
        try:
            import docx  # noqa: F401
            import reportlab  # noqa: F401
        except ImportError:
            self.skipTest("Document export dependencies unavailable")
        with tempfile.TemporaryDirectory() as directory:
            for kind, constant in (("DOCX", "MAX_DOCX_CHARACTERS"), ("PDF", "MAX_PDF_PAGES")):
                path = Path(directory) / ("bounded." + kind.lower())
                with patch("gigaam_zoom.exports." + constant, 1):
                    with self.assertRaises(ValueError):
                        export_transcript(FakeStore(30), path, kind)
                self.assertFalse(path.exists())

    def test_pdf_contains_embedded_unicode_font_and_multiple_pages(self):
        try:
            import reportlab  # noqa: F401
        except ImportError:
            self.skipTest("ReportLab is not installed")
        with tempfile.TemporaryDirectory() as directory:
            path = export_transcript(FakeStore(30), Path(directory) / "meeting.pdf", "PDF")
            payload = path.read_bytes()
            self.assertTrue(payload.startswith(b"%PDF-"))
            self.assertIn(b"DejaVuSans", payload)
            self.assertIn(b"/ToUnicode", payload)
            self.assertGreater(payload.count(b"/Type /Page\n"), 1)


if __name__ == "__main__":
    unittest.main()
