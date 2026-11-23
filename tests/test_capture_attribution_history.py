"""Capture-clock evidence, delayed label transitions and ASR backlog regression."""
import hashlib
import threading

import numpy as np

from gigaam_zoom.desktop_attribution import DesktopSegmenter, Timeline, UNKNOWN
from gigaam_zoom.models import AudioPacket, Word
from gigaam_zoom.pipeline import Pipeline
from gigaam_zoom.speaker_observer import SpeakerObservation
from gigaam_zoom.store import Store


def reading(at, name="Alice", *, confirmed=True, confidence=None):
    source = "local:zoom-ocr:" + hashlib.sha256(("history-test\0" + name).encode("utf-8")).hexdigest()[:20]
    return SpeakerObservation(at, source,
        name if confirmed else None, "ocr_speaker_view_hint" if confirmed else "ocr_confirming",
        confidence=confidence, recognized_name=None if confirmed else name)


def active(timeline, start, duration, source="remote"):
    timeline.add_audio(source, start, np.full(round(duration * 16000), 500), 16000)


def test_actual_a_to_b_switch_with_one_second_display_delay():
    timeline = Timeline()
    active(timeline, 10000, 6)
    # Alice speaks before 12s, Bob from 12s; Zoom keeps Alice until 13s.
    for at in (10000, 10750, 11500, 12250):
        timeline.add(reading(at))
    timeline.add(reading(13000, "Bob", confirmed=False))
    for at in (13750, 14500, 15250, 16000):
        timeline.add(reading(at, "Bob"))
    # Compare against the word midpoint + 1s. The first readable Bob sample
    # already qualifies; neither another confirmation nor a majority is needed.
    assert timeline.resolve(12600, 12800).display_name == "Bob"
    assert timeline.resolve(12050, 12200).display_name == "Bob"
    assert timeline.decide(12050, 12200).reason == "nearest_ocr"
    assert timeline.resolve(11050, 11200).display_name == "Alice"


def test_delayed_readable_name_can_label_short_speech_across_acoustic_pauses():
    timeline = Timeline()
    active(timeline, 10000, 1)
    active(timeline, 12000, .5)
    active(timeline, 16000, 1)
    for at in (10000, 10750, 11500, 12250):
        timeline.add(reading(at))
    timeline.add(reading(13000, "Bob", confirmed=False))
    timeline.add(reading(13750, "Bob"))
    timeline.add(reading(14500, "Bob"))
    assert timeline.resolve(12100, 12300).display_name == "Bob"
    # Activity boundaries do not veto a nearby screen reading: a short phrase
    # may finish before Zoom has displayed its speaker's name.
    separate = Timeline()
    active(separate, 10000, .5)
    active(separate, 11000, 2)
    separate.add(reading(11100, "Bob", confirmed=False))
    separate.add(reading(11850, "Bob"))
    assert separate.resolve(10100, 10300).display_name == "Bob"


def test_first_readable_candidate_is_usable_without_a_second_frame():
    timeline = Timeline()
    active(timeline, 10000, 5)
    for at in (10000, 10750, 11500, 12250):
        timeline.add(reading(at))
    timeline.add(reading(13000, "Bob", confirmed=False))
    decision = timeline.decide(12000, 12200)
    assert decision.identity.display_name == "Bob"
    assert decision.reason == "nearest_ocr"
    singleton = Timeline()
    active(singleton, 10000, 5)
    singleton.add(reading(13000, "Bob", confirmed=False))
    assert singleton.resolve(12000, 12200).display_name == "Bob"
    assert singleton._entries[0].identity.source_id == reading(13000, "Bob").source_id
    assert singleton._entries[0].status == "ok"


def test_capture_age_not_decode_time_and_raw_confidence_stays_optional(monkeypatch):
    timeline = Timeline()
    active(timeline, 10000, 4)
    for at in (10000, 10750, 11500, 12250):
        timeline.add(reading(at))
    assert timeline._entries[0].confidence is None
    assert timeline._entries[0].status == "ok"
    monkeypatch.setattr("gigaam_zoom.desktop_attribution.time.monotonic", lambda: 999999999)
    assert timeline.resolve(10400, 10600).display_name == "Alice"
    low = Timeline()
    active(low, 10000, 3)
    for at in (10000, 10750, 11500):
        low.add(reading(at, confidence=0))
    assert low.resolve(10400, 10600) == UNKNOWN
    positive = Timeline()
    positive.add(reading(11500, confidence=.01))
    assert positive.resolve(10400, 10600).display_name == "Alice"


def test_minimized_interval_is_not_backfilled_from_nearby_readable_names():
    timeline = Timeline()
    active(timeline, 10000, 5)
    timeline.add(reading(10000))
    timeline.add(reading(10750))
    timeline.add(SpeakerObservation(11000, "local:zoom-ocr:unknown", None, "ocr_window_minimized"))
    timeline.add(SpeakerObservation(11200, "local:zoom-ocr:unknown", None, "ocr_confirming"))
    timeline.add(reading(12000))
    timeline.add(reading(12750))
    assert timeline.decide(11100, 11400).reason == "ocr_unavailable_interval"
    assert timeline.resolve(12000, 12200).display_name == "Alice"


def test_grouped_remote_words_keep_readable_name_despite_microphone_activity(monkeypatch):
    timeline = Timeline()
    active(timeline, 10000, 4)
    active(timeline, 10620, .06, "microphone")
    for at in (10000, 10750, 11500, 12250):
        timeline.add(reading(at))
    calls = []
    monkeypatch.setattr("gigaam_zoom.desktop_attribution.log_attribution", lambda *args, **kwargs: calls.append((args, kwargs)))
    segment = DesktopSegmenter(timeline)("local:remote", "epoch", "", [
        Word(.4, .6, "one"), Word(.7, .9, "two")], 10000)[0]
    assert segment.display_name == "Alice"
    assert segment.text == "one two"
    assert segment.attribution == "zoom_ocr_hint"
    assert segment.attribution_reason == "nearest_ocr"
    assert len(calls) == 1 and calls[0][1]["segment_id"] == segment.id
    assert calls[0][0][3] == "Alice"


def test_grouped_log_keeps_nearest_word_distance_without_redeciding_phrase(monkeypatch):
    timeline = Timeline()
    active(timeline, 10000, 5)
    for at in (10000, 10750, 11500, 12250, 13000):
        timeline.add(reading(at))
    calls = []
    monkeypatch.setattr("gigaam_zoom.desktop_attribution.log_attribution", lambda *args, **kwargs: calls.append((args, kwargs)))
    segments = DesktopSegmenter(timeline)("local:remote", "epoch", "", [
        Word(.4, .6, "one"), Word(.7, .9, "two")], 10000)
    assert len(segments) == len(calls) == 1
    # Word one targets11500 exactly; word two targets11800 (distance300).
    # A new decision at the whole phrase midpoint would incorrectly log150ms.
    assert calls[0][0][2] == (("Alice", 0.0),)
    assert calls[0][1]["score_kind"] == "distance_ms"


def test_known_name_never_waits_for_confirmation_and_close_unblocks_first_read_wait():
    timeline = Timeline()
    active(timeline, 1000, 4)
    timeline.add(reading(1000))
    timeline.add(reading(1750))
    finished = threading.Event()
    result = []
    waits = []
    original_wait = timeline.wait_for_lookahead
    def measured_wait(*args):
        waits.append(args)
        return original_wait(*args)
    timeline.wait_for_lookahead = measured_wait
    def run():
        result.extend(DesktopSegmenter(timeline, lookahead_timeout=1)(
            "local:remote", "e", "", [Word(.4, .6, "one"), Word(.7, .9, "two")], 1000))
        finished.set()
    thread = threading.Thread(target=run)
    thread.start()
    assert finished.wait(.5)
    thread.join(1)
    assert len(result) == 1 and result[0].display_name == "Alice"
    assert len(waits) == 1
    # A final flush cannot wait forever after the observer has stopped.
    stopped = Timeline()
    active(stopped, 1000, 4)
    # No readable observations: this optional initial wait is released by close.
    waiting = threading.Thread(target=lambda: stopped.wait_for_lookahead(1400, 1600, 10))
    waiting.start()
    stopped.close()
    waiting.join(.5)
    assert not waiting.is_alive()


def test_optional_first_read_wait_releases_on_one_recognized_name():
    timeline = Timeline()
    finished = threading.Event()
    result = []
    def decode():
        result.extend(DesktopSegmenter(timeline, lookahead_timeout=1)(
            "local:remote", "e", "", [Word(.4, .6, "first")], 1000))
        finished.set()
    thread = threading.Thread(target=decode)
    thread.start()
    try:
        assert not finished.wait(.05)
        timeline.add(reading(2500, confirmed=False))
        assert finished.wait(.5)
        assert len(result) == 1 and result[0].display_name == "Alice"
    finally:
        timeline.close()
        thread.join(1)
    assert not thread.is_alive()


def test_pins_preserve_slow_asr_backlog_but_do_not_retain_unaccepted_hours(tmp_path):
    timeline = Timeline()
    active(timeline, 10000, 14)
    for at in range(10000, 25001, 750):
        timeline.add(reading(at))
    entered, release = threading.Event(), threading.Event()
    class SlowEngine:
        def transcribe_words(self, pcm, rate):
            entered.set()
            assert release.wait(3)
            return [Word(1.3, 1.6, "captured")]
    store = Store(tmp_path / "backlog.sqlite")
    pipeline = Pipeline(store, SlowEngine(), origin_ms=10000, max_pending_seconds=24,
                        segmenter=DesktopSegmenter(timeline))
    pipeline.start()
    try:
        for start, seconds in ((10000, 8), (18000, 6)):
            assert pipeline.feed(AudioPacket("local:remote", "", start,
                np.full(seconds * 16000, 500, dtype="<i2").tobytes(), epoch="e"))
        assert entered.wait(1)
        # Advance capture metadata by several minutes while inference is
        # blocked. No sleep and no new accepted PCM: only the old pins survive.
        for at in range(200000, 400001, 1000):
            timeline.add(reading(at, "Bob"))
        timeline.add_audio("remote", 400000, np.zeros(320, dtype="<i2"), 16000)
        assert len(timeline._entries) < 100
        assert timeline.resolve(11300, 11600).display_name == "Alice"
        release.set()
        pipeline.stop()
        segments = list(store.iter_segments())
        assert segments and all(s.display_name == "Alice" for s in segments)
        assert not timeline._pins
        assert all(entry.at >= 340000 for entry in timeline._entries)
    finally:
        release.set()
        pipeline.stop()
        store.close()


def test_controller_ingests_every_frame_and_keeps_gui_staleness_out_of_history(tmp_path):
    from gigaam_zoom.desktop import DesktopController, DesktopSettings
    ready, latest_called = threading.Event(), threading.Event()
    captures = []
    class Engine:
        def load(self):
            pass
        def transcribe_words(self, samples, rate):
            return [Word(.9, 1.2, "captured"), Word(1.8, 1.9, "recovered")]
    class Capture:
        metrics = {}
        running = False
        def __init__(self, **kwargs):
            self.audio = kwargs["on_audio"]
            captures.append(self)
        def start(self):
            self.running = True
        def stop(self):
            self.running = False
    class Observer:
        def subscribe(self, callback):
            self.callback = callback
        def start(self):
            self.origin = controller.store.get_metadata("origin_ms")
            for offset in (0, 750):
                self.callback(reading(self.origin + offset))
            self.callback(SpeakerObservation(self.origin + 1000, "local:zoom-ocr:unknown", None,
                                             "ocr_window_minimized"))
            for offset in (1750, 2500, 3250, 4000):
                self.callback(reading(self.origin + offset))
        def latest(self):
            latest_called.set()
            return SpeakerObservation(self.origin + 5000, "local:zoom-ocr:unknown", None, "ocr_stale")
        def stop(self):
            pass
    observer = Observer()
    controller = DesktopController(lambda kind, payload: ready.set() if kind == "ready" else None,
        engine_factory=lambda _: Engine(), capture_factory=Capture, observer_factory=lambda: observer)
    try:
        controller.start(DesktopSettings(model_dir=str(tmp_path), export_dir=str(tmp_path)), loopback_device=1)
        assert ready.wait(2)
        assert latest_called.wait(1)
        history = controller.pipeline.segmenter.timeline
        assert len(history._entries) == 7
        assert history._entries[-1].at == observer.origin + 4000
        assert all(entry.evidence != "ocr_stale" for entry in history._entries)
        captures[0].audio("remote", np.full(32000, 500, dtype="<i2").tobytes(), observer.origin, 16000)
        controller.stop()
        controller.thread.join(3)
        assert not controller.running and controller.failure is None
        segments = list(controller.store.iter_segments())
        assert [segment.display_name for segment in segments] == ["Неизвестно", "Alice"]
        assert segments[0].attribution_reason == "ocr_unavailable_interval"
        assert segments[1].text == "recovered"
        assert segments[1].attribution_reason == "nearest_ocr"
    finally:
        controller.stop()
        if controller.thread:
            controller.thread.join(3)
        if controller.store:
            controller.store.close()
