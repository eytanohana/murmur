"""Dictation state machine: IDLE -> RECORDING -> TRANSCRIBING -> IDLE.

Policy for a press during transcription: it is ignored and a log line is
printed. Jobs are never queued, so a slow clip cannot build a backlog.

Pressing the key only arms a dictation. The microphone opens, the indicator shows and
the start sound plays once the key has been held for min_hold_ms; a shorter hold never
touches the microphone.

With cfg.stream (default) a Streamer types stable words while Option is held
and the release only types the tail. With stream = false the whole clip is
transcribed on release and inserted with insert_mode.
"""

from __future__ import annotations

import enum
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

import numpy as np

from .config import Config
from .feedback import play_sound
from .indicator import Indicator, NullIndicator
from .streaming import Streamer

if TYPE_CHECKING:
    from .inserter import Inserter
    from .recorder import Recorder
    from .transcriber import Transcriber

log = logging.getLogger("murmur")


class State(enum.Enum):
    IDLE = "idle"
    ARMED = "armed"  # key is down, waiting out min_hold_ms; the microphone is still closed
    RECORDING = "recording"
    TRANSCRIBING = "transcribing"


FAILSAFE_GRACE_S = 5.0  # past max_record_s, a recording that is still open is stuck
LOCK_WAIT_S = 5.0


def start_timer(delay_s: float, fn: Callable[[], None]) -> None:
    """Run fn once after delay_s on a daemon thread."""
    timer = threading.Timer(delay_s, fn)
    timer.daemon = True
    timer.start()


class Dictation:
    """The seams (clock, run_async, sound, schedule) exist so tests can drive it."""

    def __init__(
        self,
        cfg: Config,
        recorder: Recorder,
        transcriber: Transcriber,
        inserter: Inserter,
        indicator: Indicator | None = None,
        clock: Callable[[], float] = time.monotonic,
        run_async: bool = True,
        sound: Callable[[str], None] = play_sound,
        schedule: Callable[[float, Callable[[], None]], None] = start_timer,
        failsafe_schedule: Callable[[float, Callable[[], None]], None] = start_timer,
        refresh: Callable[[], object] = lambda: None,
        ready: Callable[[], bool] = lambda: True,
    ):
        self.cfg = cfg  # live: collaborators and menu edits see changes
        self.active = replace(cfg)  # the values of the current dictation, fixed at key down
        self.recorder = recorder
        self.transcriber = transcriber
        self.inserter = inserter
        self.indicator = indicator or NullIndicator()
        self.clock = clock
        self.run_async = run_async
        self.sound = sound
        self.schedule = schedule
        self.failsafe_schedule = failsafe_schedule  # separate seam: tests fire it on purpose
        self.refresh = refresh  # re-reads the config file when it changed; called at key down
        self.ready = ready  # False while the first model is still downloading or loading
        self.state = State.IDLE
        self._lock = threading.Lock()
        self._started_at = 0.0
        self.streamer: Streamer | None = None
        self._press_id = 0
        # Max-length stop is wired here so the recorder can call back into us.
        recorder.on_max = self.on_release

    def _set_state(self, state: State) -> None:
        self.state = state
        # The indicator shows "recording" only once the hold threshold passes
        # (see _threshold_passed), not at key down.
        if state not in (State.RECORDING, State.ARMED):
            self.indicator.set(state.value)

    def on_press(self) -> None:
        with self._lock:
            if self.state is State.TRANSCRIBING:
                log.info("Option pressed during transcription; ignored")
                return
            if self.state is not State.IDLE:
                return
            if not self.ready():
                log.info("Option pressed before the model finished loading; ignored")
                return
            try:
                self.refresh()
            except Exception:  # a config problem must never block dictation
                log.exception("Config refresh failed")
            self.active = replace(self.cfg)  # a config change waits for the next dictation
            self._press_id += 1
            self._set_state(State.ARMED)
            press_id = self._press_id
            delay = self.active.min_hold_ms / 1000
        if delay <= 0:
            self._threshold_passed(press_id)
        else:
            self.schedule(delay, lambda: self._threshold_passed(press_id))

    def stuck(self) -> bool:
        """True when a recording has outlived its maximum length plus the grace period."""
        return (
            self.state is State.RECORDING
            and self.clock() - self._started_at > self.active.max_record_s + FAILSAFE_GRACE_S
        )

    def _failsafe(self, press_id: int) -> None:
        """Force the microphone closed and go idle if this recording never ended."""
        if self.state is not State.RECORDING or press_id != self._press_id:
            return
        log.error("Recording still open past the maximum length; closing the microphone")
        got = self._lock.acquire(timeout=LOCK_WAIT_S)  # another thread may be stuck holding it
        try:
            if self.state is not State.RECORDING or press_id != self._press_id:
                return
            try:
                self.recorder.stop()
            except Exception:
                log.exception("Could not stop the recorder")
            self._discard_streamer()
            self._set_state(State.IDLE)
        finally:
            if got:
                self._lock.release()

    def _threshold_passed(self, press_id: int) -> None:
        """The key was held long enough: open the microphone and start the dictation."""
        with self._lock:
            if self.state is not State.ARMED or press_id != self._press_id:
                return
            try:
                self.recorder.start()
            except Exception as exc:  # noqa: BLE001  any recorder failure leaves us idle
                log.error(
                    "Could not start recording (%s). Check Microphone permission "
                    "in System Settings > Privacy & Security.",
                    exc,
                )
                self._set_state(State.IDLE)
                return
            self._started_at = self.clock()
            self._set_state(State.RECORDING)
            if self.active.stream:
                self.streamer = Streamer(
                    self.active, self.recorder, self.transcriber, self.inserter, self.clock
                )
                self.streamer.start()
            # Set under the lock: a release that lands between the check and the call
            # would otherwise be overwritten, leaving the pill on "recording" while idle.
            self.indicator.set("recording")
            # The recorder's own max-length stop needs audio callbacks; if the device stalls
            # none arrive, so this timer is the last line of defence for the microphone.
            self.failsafe_schedule(
                self.active.max_record_s + FAILSAFE_GRACE_S, lambda: self._failsafe(press_id)
            )
        if self.active.sounds:
            self.sound(self.active.start_sound)

    def _discard_streamer(self) -> None:
        if self.streamer:
            self.streamer.cancel()
            self.streamer = None

    def on_other_key(self) -> None:
        with self._lock:
            if self.state is State.ARMED:
                self._set_state(State.IDLE)
                return
            if self.state is not State.RECORDING:
                return
            self.recorder.stop()
            self._discard_streamer()
            self._set_state(State.IDLE)
        log.info("Other key pressed with Option held; recording cancelled")

    def on_release(self) -> None:
        with self._lock:
            if self.state is State.ARMED:  # released before the hold time: a tap
                self._set_state(State.IDLE)
                log.debug("Hold below minimum; ignored")
                return
            if self.state is not State.RECORDING:
                return
            audio = self.recorder.stop()
            self._set_state(State.TRANSCRIBING)
        if self.active.sounds:
            self.sound(self.active.stop_sound)
        streamer, self.streamer = self.streamer, None
        job = self._process_stream if streamer else self._process
        args = (streamer, audio) if streamer else (audio,)
        if self.run_async:
            threading.Thread(target=job, args=args, daemon=True).start()
        else:
            job(*args)

    def _process_stream(self, streamer: Streamer, audio: np.ndarray) -> None:
        try:
            t0 = self.clock()
            streamer.finish(audio)
            passes = streamer.pass_times
            log.info(
                "streamed %d words, %d passes, final pass %.2fs, release wait %.2fs",
                streamer.total_committed,
                len(passes),
                passes[-1] if passes else 0.0,
                self.clock() - t0,
            )
        except Exception:
            log.exception("Streaming finish failed")
        finally:
            with self._lock:
                self._set_state(State.IDLE)

    def _process(self, audio: np.ndarray) -> None:
        try:
            t0 = self.clock()
            text = self.transcriber.transcribe(audio)
            took = self.clock() - t0
            log.info(
                "recorded %.2fs, transcribed in %.2fs, %d chars",
                len(audio) / self.active.sample_rate,
                took,
                len(text),
            )
            if text:
                self.inserter.insert(text)
            else:
                log.info("Silence or empty transcript; nothing inserted")
        except Exception:
            log.exception("Transcription or insertion failed")
        finally:
            with self._lock:
                self._set_state(State.IDLE)
