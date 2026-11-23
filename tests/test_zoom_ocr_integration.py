"""OCR provenance through settings, timed attribution and persisted exports."""
from dataclasses import replace
import json

import pytest

from gigaam_zoom.desktop import DesktopSettings
from gigaam_zoom.desktop_attribution import DesktopSegmenter, Timeline, UNKNOWN
from gigaam_zoom.exports import export_transcript
from gigaam_zoom.models import Word
from gigaam_zoom.store import Store
from gigaam_zoom.speaker_observer import SpeakerObservation


def observation(at, name="Алия", source="a", evidence="ocr_speaker_view_hint"):
    return SpeakerObservation(at, "local:zoom-ocr:" + source, name, evidence)


def test_ocr_names_follow_audio_clock_not_transcription_completion(tmp_path):
    timeline = Timeline()
    import numpy as np
    timeline.add_audio("remote", 10000, np.full(80000, 1600), 16000)
    timeline.add(observation(10000))
    timeline.add(observation(10750))
    # First actual OCR reading of the new name before repeated confirmation.
    timeline.add(SpeakerObservation(12450, "local:zoom-ocr:b", None, "ocr_confirming",
                                    recognized_name="Bob"))
    timeline.add(observation(13000, "Bob", "b"))
    timeline.add(observation(13750, None, "unknown", "ocr_region_occluded"))
    # Transcription completes after a different name is already on screen.
    timeline.add(observation(42000, "Later", "c"))
    segmenter = DesktopSegmenter(timeline)
    segments = segmenter("local:remote", "session", "Do not use", [
        Word(.4, .7, "Первая"), Word(1.4, 1.6, "переход"),
        Word(2.6, 2.8, "Second"), Word(4.1, 4.3, "unknown"),
    ], 10000)
    expected = [
        ("Алия", "Первая", "local:zoom-ocr:a", "zoom_ocr_hint", "nearest_ocr"),
        ("Bob", "переход Second", "local:zoom-ocr:b", "zoom_ocr_hint", "nearest_ocr"),
        ("Неизвестно", "unknown", "local:remote", "unattributed_mix", "ocr_unavailable_interval"),
    ]
    assert [(s.display_name, s.text, s.speaker_id, s.attribution, s.attribution_reason)
            for s in segments] == expected
    store = Store(tmp_path / "session.sqlite")
    try:
        store.set_metadata("capture_mode", "desktop_loopback")
        for segment in segments:
            store.upsert(segment)
        export_transcript(store, tmp_path / "session.json", "JSON")
        exported = json.loads((tmp_path / "session.json").read_text(encoding="utf-8"))
        assert [(s["display_name"], s["text"], s["speaker_id"], s["attribution"], s["attribution_reason"])
                for s in exported["segments"]] == expected
    finally:
        store.close()


@pytest.mark.parametrize("source,evidence", [
    ("local:remote", "ocr_speaker_view_hint"),
    ("local:zoom-ocr:a", "wrong_method"),
    ("local:zoom-ocr:unknown", "ocr_speaker_view_hint"),
    ("local:zoom-ocr:a", "ocr_confirming"),
    ("local:zoom-ocr:a", "ocr_unavailable"),
])
def test_failure_and_mismatched_evidence_never_become_names(source, evidence):
    timeline = Timeline()
    timeline.add(SpeakerObservation(1000, source, "Alice", evidence))
    assert timeline.resolve(1400, 1600) == UNKNOWN


def test_ocr_settings_roundtrip_and_legacy_defaults(tmp_path):
    settings = DesktopSettings(model_dir=str(tmp_path), export_dir=str(tmp_path),
        zoom_ocr_region="0.1,0.8,0.4,0.1", zoom_ocr_language="ru",
        zoom_ocr_client_size="1280,720")
    path = tmp_path / "settings.json"
    settings.save(path)
    assert DesktopSettings.load(path) == settings
    assert settings.visual_config().region == (.1, .8, .4, .1)
    assert settings.visual_config().client_size == (1280, 720)
    path.write_text(json.dumps({"model_dir": str(tmp_path), "export_dir": str(tmp_path)}))
    assert DesktopSettings.load(path).zoom_ocr_region == ""
    for region in ("0,0,1,1", "NaN,0,1,1", "0,0,-1,1", "0,0,1.1,1", "0,1,2"):
        with pytest.raises(ValueError):
            replace(settings, zoom_ocr_region=region).validate()


def _ocr_process_fixture(connection, session_id, config, verbose):
    from gigaam_zoom.zoom_visual import VisualFrame
    from gigaam_zoom.speaker_observer import monotonic_ms
    try:
        while connection.recv() == "sample":
            connection.send(VisualFrame(observation(monotonic_ms(), config.language)))
    except EOFError:
        pass
    finally:
        connection.close()


def test_observer_passes_visual_config_to_spawned_worker_and_clears_on_stop():
    import time
    from gigaam_zoom.speaker_observer import ZoomSpeakerObserver
    from gigaam_zoom.zoom_visual import VisualSpeakerConfig
    observer = ZoomSpeakerObserver(visual_config=VisualSpeakerConfig((0, .8, .5, .1), "ru"),
                                   _worker=_ocr_process_fixture, probe_timeout=4)
    assert observer.latest().evidence == "ocr_not_started"
    observer.start()
    try:
        deadline = time.monotonic() + 6
        while observer.latest().display_name is None and time.monotonic() < deadline:
            time.sleep(.02)
        result = observer.latest()
        assert result.display_name == "ru"
        assert observer.latest(result.observed_at_ms + 2001).evidence == "ocr_stale"
    finally:
        observer.stop()
    assert not observer._thread.is_alive()
    assert observer.latest().evidence == "ocr_stopped"
