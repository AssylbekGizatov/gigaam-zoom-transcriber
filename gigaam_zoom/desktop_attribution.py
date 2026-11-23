"""Match audio capture intervals against immutable OCR capture observations."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import threading
import time
from uuid import uuid4

from .app_log import log_attribution
from .models import Segment, Word


@dataclass(frozen=True, slots=True)
class AttributionIdentity:
    source_id: str
    display_name: str
    attribution: str


UNKNOWN = AttributionIdentity("local:remote", "Неизвестно", "unattributed_mix")


@dataclass(frozen=True, slots=True)
class AttributionDecision:
    identity: AttributionIdentity = UNKNOWN
    reason: str = "nearest_name_unavailable"
    candidates: tuple[tuple[str, float], ...] = ()  # Distance from the lag-adjusted word midpoint, in ms.


@dataclass(frozen=True, slots=True)
class _Entry:
    at: int
    identity: AttributionIdentity
    recognized_name: str | None
    confidence: float | None
    evidence: str
    status: str
    is_absence: bool


class Timeline:
    """Capture-time history; decoding latency never expires an observed name.

    Keep recent history plus the intervals explicitly retained by accepted ASR
    buffers/windows. A stalled model therefore does not lose its old evidence,
    and dropped live audio does not pin the intervening hours of metadata.
    """
    RETENTION_MS = 60_000
    MAX_RECENT_OBSERVATIONS = 4096
    NEAREST_RADIUS_MS = 5000
    OCR_LAG_MS = 1000
    LOOKBACK_MS = LOOKAHEAD_MS = NEAREST_RADIUS_MS

    def __init__(self):
        self._entries = deque()
        self._audio_watermark = {source: 0.0 for source in ("remote", "microphone")}
        self._last_audio_prune_ms = 0
        self._pins = {}
        self._audio_finished = self._closed = False
        self._condition = threading.Condition(threading.RLock())

    def _prune_locked(self, latest):
        cutoff = latest - self.RETENTION_MS
        recent = [entry for entry in self._entries if entry.at >= cutoff]
        count_cutoff = recent[-self.MAX_RECENT_OBSERVATIONS].at if len(recent) > self.MAX_RECENT_OBSERVATIONS else cutoff
        ranges = ((count_cutoff, math.inf), *self._pins.values())
        # Preserve the last state-changing read before each retained interval. A
        # failure that began before the interval still blocks names until an
        # actual successful reading recovers it, even after a long ASR backlog.
        predecessors = set()
        for left, _ in ranges:
            preceding = next((entry for entry in reversed(self._entries)
                              if entry.at < left and (entry.is_absence or entry.identity != UNKNOWN)), None)
            if preceding is not None:
                predecessors.add(id(preceding))
        self._entries = deque(entry for entry in self._entries if id(entry) in predecessors
                              or any(a <= entry.at <= b for a, b in ranges))

    def retain(self, token, start_ms, end_ms):
        with self._condition:
            self._pins[token] = (start_ms - self.NEAREST_RADIUS_MS,
                                 end_ms + self.NEAREST_RADIUS_MS)

    def release(self, token):
        with self._condition:
            self._pins.pop(token, None)
            latest = max(self._audio_watermark.values(), default=0)
            if self._entries:
                latest = max(latest, self._entries[-1].at)
            self._prune_locked(latest)

    def finish_audio(self):
        with self._condition:
            self._audio_finished = True
            self._condition.notify_all()

    def wait_for_tail(self, timeout):
        with self._condition:
            end = self._audio_watermark["remote"]
        if end > 0:
            self.wait_for_lookahead(max(0, end - 1), end, timeout)

    def close(self):
        with self._condition:
            self._closed = self._audio_finished = True
            self._condition.notify_all()

    def add(self, observation):
        at = observation.observed_at_ms
        if type(at) is not int or at < 0:
            raise ValueError("Некорректное время наблюдения.")
        identity = UNKNOWN
        source, evidence = observation.source_id, observation.evidence
        confidence = getattr(observation, "confidence", None)
        usable_confidence = (confidence is None or type(confidence) in (float, int)
                             and math.isfinite(confidence) and 0 < confidence <= 1)
        recorded_confidence = float(confidence) if type(confidence) in (float, int) and math.isfinite(confidence) else None
        recognized = getattr(observation, "recognized_name", None)
        name = None
        if evidence == "ocr_speaker_view_hint":
            name = observation.display_name
        elif evidence == "ocr_confirming":
            name = recognized
        valid_name = isinstance(name, str) and 0 < len(name.strip()) <= 160
        valid_source = (isinstance(source, str) and source.startswith("local:zoom-ocr:")
                        and source.removeprefix("local:zoom-ocr:") not in {"", "unknown"})
        if usable_confidence and valid_name and valid_source:
            identity = AttributionIdentity(source, name.strip(), "zoom_ocr_hint")
        # Lifecycle notices are not screen-read failures. Every actual failed
        # read starts an unavailable interval; the first readable recovery ends
        # it, including a first reading formerly awaiting confirmation.
        absence = identity == UNKNOWN and evidence not in {"ocr_not_started", "ocr_stopped"}
        if evidence == "ocr_confirming" and recognized is None:
            absence = False  # Compatibility with old observers lacking raw text.
        entry = _Entry(at, identity, recognized if isinstance(recognized, str) else None,
                       recorded_confidence, evidence,
                       getattr(observation, "status", "ok" if identity != UNKNOWN else "missing"), absence)
        with self._condition:
            if self._entries and self._entries[-1].at > at:
                return False
            if self._entries and self._entries[-1].at == at:
                self._entries.pop()  # The latest actual reading wins an exact timestamp tie.
            self._entries.append(entry)
            self._prune_locked(at)
            self._condition.notify_all()
        return True

    def add_audio(self, source, timestamp_ms, samples, rate):
        """Advance capture time without inspecting or retaining PCM values."""
        with self._condition:
            self._audio_watermark[source] = max(self._audio_watermark[source],
                                                timestamp_ms + len(samples) * 1000 / rate)
            # Bound stale metadata even when OCR stops publishing. Once per
            # second is sufficient; there is no per-PCM-block name gate.
            if timestamp_ms >= self._last_audio_prune_ms + 1000:
                self._last_audio_prune_ms = timestamp_ms
                self._prune_locked(max(self._audio_watermark.values()))
            self._condition.notify_all()

    def wait_for_lookahead(self, start_ms, end_ms, timeout=0):
        """Optionally await a first reading, never a future confirmation gate.

        Existing nearby names and explicit unavailable states return at once.
        This keeps the old optional API for startup while avoiding a mandatory
        delay or an Unknown result merely because decoding finished quickly.
        """
        if timeout <= 0:
            return
        deadline = time.monotonic() + timeout
        with self._condition:
            while not self._closed:
                decision = self.decide(start_ms, end_ms)
                if decision.identity != UNKNOWN or decision.reason == "ocr_unavailable_interval":
                    return
                if self._entries and self._entries[-1].at > end_ms + self.NEAREST_RADIUS_MS:
                    return  # An old backlog cannot gain a future capture-time reading.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._condition.wait(min(remaining, .2))

    def decide(self, start_ms, end_ms, *, require_lookahead=False):
        """Nearest readable name, bounded on capture time, without audio gates.

        The one-second display-lag allowance affects ranking only. Explicit
        missing/minimized/unavailable intervals are checked against the ORIGINAL
        audio interval, so a later recovery cannot rename speech captured while
        its name was unreadable. ``require_lookahead`` is a compatibility argument
        and never overrides a nearby observed name.
        """
        if not (math.isfinite(start_ms) and math.isfinite(end_ms) and 0 <= start_ms < end_ms):
            raise ValueError("Некорректный интервал слова.")
        with self._condition:
            entries = tuple(self._entries)
        unavailable = []
        missing_since = None
        for entry in entries:
            if entry.is_absence:
                if missing_since is None:
                    missing_since = entry.at
            elif entry.identity != UNKNOWN and missing_since is not None:
                unavailable.append((missing_since, entry.at))
                missing_since = None
        if missing_since is not None:
            unavailable.append((missing_since, math.inf))
        lower, upper = -math.inf, math.inf
        for start, end in unavailable:
            if start < end_ms and end > start_ms:
                return AttributionDecision(reason="ocr_unavailable_interval")
            if end <= start_ms:
                lower = max(lower, end)
            elif start >= end_ms:
                upper = min(upper, start)
        midpoint = (start_ms + end_ms) / 2
        target = midpoint + self.OCR_LAG_MS
        candidates = [entry for entry in entries if entry.identity != UNKNOWN
                      and lower <= entry.at < upper
                      and abs(entry.at - midpoint) <= self.NEAREST_RADIUS_MS]
        if not candidates:
            return AttributionDecision(reason="nearest_name_unavailable")
        chosen = min(candidates, key=lambda entry: (abs(entry.at - target), -entry.at))
        distances = {}
        for entry in candidates:
            name = entry.identity.display_name
            distances[name] = min(distances.get(name, math.inf), abs(entry.at - target))
        ranked = tuple(sorted(distances.items(), key=lambda item: (item[1], item[0])))
        return AttributionDecision(chosen.identity, "nearest_ocr", ranked)

    def resolve(self, start_ms, end_ms):
        return self.decide(start_ms, end_ms).identity


class DesktopSegmenter:
    def __init__(self, timeline: Timeline, local_name="Вы", *, lookahead_timeout=0):
        if not isinstance(local_name, str) or not 0 < len(local_name.strip()) <= 512:
            raise ValueError("Укажите имя для микрофона.")
        self.timeline = timeline
        self.lookahead_timeout = lookahead_timeout
        self.local_identity = AttributionIdentity("local:microphone", local_name.strip(), "local_microphone")

    def retain(self, token, source_id, start_ms, end_ms):
        if source_id == "local:remote":
            self.timeline.retain(token, start_ms, end_ms)

    def release(self, token):
        self.timeline.release(token)

    def __call__(self, source_id, epoch, default_name, selected_words: list[Word], origin_ms):
        if type(origin_ms) is not int or origin_ms < 0:
            raise ValueError("Некорректное начало сеанса.")
        groups = []
        previous_start = -1
        if selected_words and source_id == "local:remote":
            self.timeline.wait_for_lookahead(origin_ms + selected_words[0].start * 1000,
                origin_ms + max(w.end for w in selected_words) * 1000, self.lookahead_timeout)
        for word in selected_words:
            if (not math.isfinite(word.start) or not math.isfinite(word.end) or
                    not 0 <= word.start < word.end or word.start < previous_start):
                raise ValueError("Некорректный интервал слова.")
            previous_start = word.start
            if not word.text.strip():
                continue
            if source_id == "local:microphone":
                decision = AttributionDecision(self.local_identity, "local_microphone")
            elif source_id == "local:remote":
                decision = self.timeline.decide(origin_ms + word.start * 1000, origin_ms + word.end * 1000)
            else:
                decision = AttributionDecision(reason="nearest_name_unavailable")
            # Acoustic pauses, timestamp overlap and a different reason string
            # must not split an otherwise continuous known speaker into tiny
            # fragments. Actual Unknown words or changed names still split it.
            if not groups or groups[-1][0] != decision.identity:
                groups.append((decision.identity, [], []))
            groups[-1][1].append(word)
            groups[-1][2].append(decision)
        segments = []
        for identity, words, decisions in groups:
            first, last = words[0].start, max(w.end for w in words)
            start, end = origin_ms + first * 1000, origin_ms + last * 1000
            reason = ("nearest_ocr" if identity.attribution == "zoom_ocr_hint" else
                      "local_microphone" if identity == self.local_identity else
                      "ocr_unavailable_interval" if any(d.reason == "ocr_unavailable_interval" for d in decisions)
                      else "nearest_name_unavailable")
            segment = Segment(id=str(uuid4()), speaker_id=identity.source_id, display_name=identity.display_name,
                              start=first, end=last, text=" ".join(w.text.strip() for w in words),
                              status="final", source_epoch=epoch, attribution=identity.attribution,
                              attribution_reason=reason)
            # Keep the decisions already made for actual words. Re-resolving a
            # whole phrase can turn valid words into Unknown because of a blank
            # screen or a switch in the gap between them. Distances combine by
            # minimum, not by summing overlapping scoring windows.
            distances = {}
            for decision in decisions:
                for name, distance in decision.candidates:
                    distances[name] = min(distances.get(name, math.inf), distance)
            log_attribution(max(0, start - self.timeline.NEAREST_RADIUS_MS), end + self.timeline.NEAREST_RADIUS_MS,
                            tuple(sorted(distances.items(), key=lambda item: (item[1], item[0]))),
                            identity.display_name if identity != UNKNOWN else None,
                            reason, segment_id=segment.id, score_kind="distance_ms")
            segments.append(segment)
        return segments
