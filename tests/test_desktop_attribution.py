import numpy as np
import pytest
from gigaam_zoom.desktop_attribution import DesktopSegmenter, Timeline, UNKNOWN
from gigaam_zoom.models import Word
from gigaam_zoom.speaker_observer import SpeakerObservation


def name(timeline, at, person):
    timeline.add(SpeakerObservation(at, "local:zoom-ocr:" + person, person, "ocr_speaker_view_hint"))


def test_short_words_before_and_after_a_pause_use_the_nearby_label():
    timeline = Timeline()
    pcm = np.r_[np.full(16000, 300), np.zeros(16000), np.full(32000, 300)]
    timeline.add_audio("remote", 1000, pcm, 16000)
    for at in (1100, 1800, 2500, 3100, 3900):
        name(timeline, at, "Алия")
    segmenter = DesktopSegmenter(timeline)
    assert segmenter("local:remote", "session", "", [], 1000) == []
    words = [Word(.2, .5, "Да"), Word(2, 2.06, "и"), Word(3, 3.1, "нет")]
    rows = segmenter("local:remote", "session", "", words, 1000)
    assert [(r.display_name, r.start, r.end, r.text) for r in rows] == [
        ("Алия", .2, 3.1, "Да и нет")]


def test_simultaneous_microphone_and_remote_words_use_their_own_names():
    timeline = Timeline()
    timeline.add_audio("remote", 1000, np.full(32000, 500), 16000)
    timeline.add_audio("microphone", 1500, np.full(6400, 500), 16000)
    for at in (1100, 2100):
        name(timeline, at, "Tom")
    segment = DesktopSegmenter(timeline, "Я")
    word = [Word(.55, .75, "да")]
    mic = segment("local:microphone", "session", "", word, 1000)[0]
    remote = segment("local:remote", "session", "", word, 1000)[0]
    assert (mic.display_name, mic.attribution) == ("Я", "local_microphone")
    assert (remote.display_name, remote.attribution) == ("Tom", "zoom_ocr_hint")


def test_nearest_delayed_label_wins_a_transition_and_expires_outside_radius():
    timeline = Timeline()
    timeline.add_audio("remote", 1000, np.full(6 * 16000, 300), 16000)
    for at, person in ((1100, "Alex"), (2000, "Bob"), (5000, "Bob")):
        name(timeline, at, person)
    assert timeline.resolve(1300, 1500).display_name == "Bob"
    assert timeline.resolve(2200, 3200).display_name == "Bob"
    assert timeline.resolve(10001, 10101) == UNKNOWN


def test_overlapping_words_with_one_observed_name_preserve_text_and_outer_interval():
    timeline = Timeline()
    timeline.add_audio("remote", 1000, np.full(48000, 300), 16000)
    for at in (1100, 1850, 2600):
        name(timeline, at, "Tom")
    segments = DesktopSegmenter(timeline)("local:remote", "session", "", [
        Word(.3, .7, "раз"), Word(.55, .6, "два")], 1000)
    assert [(s.display_name, s.text, s.start, s.end) for s in segments] == [
        ("Tom", "раз два", .3, .7)]


def test_unknown_audio_source_cannot_use_either_the_ocr_or_supplied_name():
    timeline = Timeline()
    name(timeline, 1400, "Алия")
    row, = DesktopSegmenter(timeline)("unsupported", "session", "Подсказка", [Word(.4, .5, "да")], 1000)
    assert (row.display_name, row.attribution) == ("Неизвестно", "unattributed_mix")


@pytest.mark.parametrize("words", [
    [Word(.5, .5, "ноль")],
    [Word(-.1, .1, "ошибка")],
    [Word(.2, float("nan"), "ошибка")],
    [Word(.4, .8, "два"), Word(.1, .3, "один")],
])
def test_invalid_word_times_are_rejected(words):
    with pytest.raises(ValueError):
        DesktopSegmenter(Timeline())("local:remote", "session", "", words, 1000)
