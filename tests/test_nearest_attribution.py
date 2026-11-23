"""Capture-time nearest-name policy, independent of ASR timing and audio gates."""
import threading

import numpy as np
import pytest

from gigaam_zoom.desktop_attribution import DesktopSegmenter, Timeline, UNKNOWN
from gigaam_zoom.models import Word
from gigaam_zoom.speaker_observer import SpeakerObservation


def read(timeline, at, name="Alice", *, confirming=False, confidence=None):
    timeline.add(SpeakerObservation(
        at, "local:zoom-ocr:" + name, None if confirming else name,
        "ocr_confirming" if confirming else "ocr_speaker_view_hint",
        confidence=confidence, recognized_name=name if confirming else None))


def failure(timeline, at, code="ocr_name_missing"):
    timeline.add(SpeakerObservation(at, "local:zoom-ocr:unknown", None, code))


def test_single_read_names_short_fragments_silent_pcm_and_last_audio_tail():
    timeline = Timeline()
    timeline.add_audio("remote", 10000, np.zeros(16000, dtype="<i2"), 16000)
    read(timeline, 10500, confirming=True)
    segments = DesktopSegmenter(timeline, lookahead_timeout=10)(
        "local:remote", "session", "", [Word(.01, .02, "Да"), Word(.98, 1, "конечно")], 10000)
    assert len(segments) == 1
    assert segments[0].display_name == "Alice"
    assert segments[0].speaker_id == "local:zoom-ocr:Alice"
    assert segments[0].text == "Да конечно"
    assert segments[0].attribution_reason == "nearest_ocr"


def test_sparse_observations_and_microphone_overlap_do_not_veto_remote_name():
    timeline = Timeline()
    read(timeline, 10000)
    read(timeline, 14000)
    timeline.add_audio("microphone", 11000, np.full(48000, 500), 16000)
    assert timeline.resolve(11700, 11800).display_name == "Alice"
    assert timeline.resolve(14800, 15000).display_name == "Alice"
    assert DesktopSegmenter(timeline, "Я")("local:microphone", "s", "", [Word(1, 2, "Мой текст")], 10000)[0].display_name == "Я"


def test_original_midpoint_radius_is_inclusive_and_ties_prefer_later_read():
    timeline = Timeline()
    read(timeline, 5000, "Before")
    assert timeline.resolve(9990, 10010).display_name == "Before"
    assert timeline.resolve(9991, 10011) == UNKNOWN
    future = Timeline()
    read(future, 15000, "After")
    assert future.resolve(9990, 10010).display_name == "After"
    assert future.resolve(9989, 10009) == UNKNOWN
    tied = Timeline()
    read(tied, 10000, "Before")
    read(tied, 12000, "After")
    decision = tied.decide(9990, 10010)
    assert decision.identity.display_name == "After"
    assert dict(decision.candidates) == {"Before": 1000, "After": 1000}


def test_display_lag_ranks_but_does_not_require_future_confirmation():
    timeline = Timeline()
    # Actual A->B audio switch at 12s, first B text at 13s.
    for at in (10000, 10750, 11500, 12250):
        read(timeline, at)
    read(timeline, 13000, "Bob", confirming=True)
    assert timeline.resolve(11000, 11200).display_name == "Alice"
    assert timeline.resolve(12100, 12300).display_name == "Bob"
    assert timeline.decide(12100, 12300, require_lookahead=True).identity.display_name == "Bob"


@pytest.mark.parametrize("code", ["ocr_name_missing", "ocr_region_occluded", "ocr_capture_blank",
                                  "ocr_window_minimized", "zoom_window_not_found", "ocr_region_changed",
                                  "ocr_worker_crashed"])
def test_failure_blocks_original_audio_interval_and_cross_failure_borrowing(code):
    timeline = Timeline()
    read(timeline, 1000, "Alice")
    failure(timeline, 2000, code)
    read(timeline, 3000, "Bob", confirming=True)
    assert timeline.resolve(1700, 1900).display_name == "Alice"
    assert timeline.decide(2300, 2400).reason == "ocr_unavailable_interval"
    assert timeline.resolve(1900, 2100) == UNKNOWN
    assert timeline.resolve(2900, 3100) == UNKNOWN
    assert timeline.resolve(3000, 3100).display_name == "Bob"
    assert timeline.resolve(3200, 3400).display_name == "Bob"


def test_repeated_failures_recover_with_first_single_read():
    timeline = Timeline()
    for at in (0, 500, 1000):
        failure(timeline, at)
    read(timeline, 1500, confirming=True)
    assert timeline.resolve(1100, 1200) == UNKNOWN
    assert timeline.resolve(1500, 1600).display_name == "Alice"
    assert timeline.decide(7000, 7100).reason == "nearest_name_unavailable"


@pytest.mark.parametrize("confidence", [0, -1, 1.1, float("nan"), float("inf"), False])
def test_invalid_or_zero_confidence_does_not_create_readable_identity(confidence):
    timeline = Timeline()
    read(timeline, 1000, confirming=True, confidence=confidence)
    assert timeline.resolve(1000, 1100) == UNKNOWN


def test_known_name_never_waits_for_future_frames(monkeypatch):
    timeline = Timeline()
    read(timeline, 1000)
    def unexpected_wait(*args):
        pytest.fail("A known readable name must not await future OCR frames")
    monkeypatch.setattr(timeline._condition, "wait", unexpected_wait)
    timeline.wait_for_lookahead(1100, 1200, timeout=100)


def test_optional_first_read_wait_releases_on_close():
    timeline = Timeline()
    finished = threading.Event()
    thread = threading.Thread(target=lambda: (timeline.wait_for_lookahead(1000, 1100, 100), finished.set()))
    thread.start()
    timeline.close()
    assert finished.wait(1)
    thread.join(1)


def test_pin_retains_full_five_second_neighborhood_despite_minutes_of_decode_backlog():
    for at in (6000, 14000):
        timeline = Timeline()
        timeline.retain("asr", 10000, 10100)
        read(timeline, at)
        read(timeline, 120000, "Recent")
        assert timeline.resolve(10000, 10100).display_name == "Alice"
        timeline.release("asr")
        # At most a single preceding state read is retained outside recent data.
        assert len(timeline._entries) <= 2


def test_pin_preserves_failure_state_before_neutral_lifecycle_read():
    timeline = Timeline()
    failure(timeline, 0, "ocr_capture_blank")
    failure(timeline, 1000, "ocr_stopped")
    timeline.retain("asr", 10000, 10100)
    read(timeline, 14500)
    assert timeline.resolve(10000, 10100) == UNKNOWN
    read(timeline, 120000, "Recent")
    assert timeline.resolve(10000, 10100) == UNKNOWN
    assert timeline.decide(10000, 10100).reason == "ocr_unavailable_interval"
    assert any(entry.at == 0 for entry in timeline._entries)


def test_same_identity_group_is_not_recomputed_at_phrase_midpoint(monkeypatch):
    timeline = Timeline()
    read(timeline, 10000)
    read(timeline, 15000, "Bob")
    read(timeline, 19000)
    calls = []
    monkeypatch.setattr("gigaam_zoom.desktop_attribution.log_attribution", lambda *a, **kw: calls.append((a, kw)))
    segments = DesktopSegmenter(timeline)("local:remote", "s", "", [
        Word(.1, .2, "start"), Word(8.8, 8.9, "end")], 10000)
    assert timeline.resolve(10100, 18900).display_name == "Bob"
    assert len(segments) == 1 and segments[0].display_name == "Alice"
    assert segments[0].text == "start end"
    assert len(calls) == 1 and calls[0][1]["segment_id"] == segments[0].id
    assert calls[0][1]["score_kind"] == "distance_ms"
    assert calls[0][0][3] == "Alice"


def test_unknown_actual_words_split_same_speaker_and_remain_noninferable():
    timeline = Timeline()
    read(timeline, 10000)
    failure(timeline, 11000)
    read(timeline, 13000)
    segments = DesktopSegmenter(timeline)("local:remote", "s", "", [
        Word(.2, .3, "before"), Word(1.2, 1.3, "missing"), Word(3.2, 3.3, "after")], 10000)
    assert [s.display_name for s in segments] == ["Alice", "Неизвестно", "Alice"]
    assert segments[1].attribution_reason == "ocr_unavailable_interval"
