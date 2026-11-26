"""Silence checks shared by the chunked workers (hf_asr_worker, sherpa offline, api_asr_worker).

numpy only, so every worker env can import it from next to its own script.

SILENCE_DB sits well under the host gate's -45 dB speaker threshold on purpose. Measured on
bench/clips (100 ms windows): a real laptop mic idles around -51 to -45 dBFS, so
-50 only calls a block silent when the mic is muted, unplugged or genuinely dead quiet. A
threshold that is too low just means the old behaviour (every block is recognized, no early
flush); one that is too high drops quiet speech, which is the failure that matters.
"""

import numpy as np

SILENCE_DB = -50.0
WINDOW_SECONDS = 0.1


def level_db(audio):
    """RMS level in dBFS, -90 floor (same scale as win_host.rms_db)."""
    if len(audio) == 0:
        return -90.0
    rms = float(np.sqrt(np.mean(np.square(audio, dtype=np.float64))))
    return -90.0 if rms <= 1e-6 else max(-90.0, 20.0 * np.log10(rms))


def peak_window_db(audio, rate, window=WINDOW_SECONDS):
    """Loudest 100 ms window, so 0.3 s of speech inside a 3 s block is not averaged away."""
    size = max(1, int(rate * window))
    if len(audio) <= size:
        return level_db(audio)
    whole = len(audio) // size * size
    blocks = np.asarray(audio[:whole], dtype=np.float64).reshape(-1, size)
    peak = float(np.sqrt(np.max(np.mean(np.square(blocks), axis=1))))
    peak_db = -90.0 if peak <= 1e-6 else max(-90.0, 20.0 * np.log10(peak))
    if whole < len(audio):
        peak_db = max(peak_db, level_db(audio[whole:]))
    return peak_db


def is_silent(audio, rate, threshold=SILENCE_DB):
    """True when no 100 ms window reaches `threshold` -- nothing in it worth recognizing."""
    return peak_window_db(audio, rate) < threshold


class PauseTracker:
    """Decides when a chunked worker should cut its buffer.

    Flush early once at least `min_seconds` is buffered and the last `pause_seconds` of it stayed
    under the silence threshold -- the speaker paused, so the cut lands between words and the
    caption shows up right after they stop instead of up to a whole chunk later. `max_seconds`
    (the worker's --chunk-seconds) stays the hard cap for speech with no pause in it.

    Works per incoming frame, so the tail check never re-reads the whole buffer.
    """

    def __init__(self, max_seconds, min_seconds=1.0, pause_seconds=0.3, threshold=SILENCE_DB):
        self.max_seconds, self.min_seconds = max_seconds, min_seconds
        self.pause_seconds, self.threshold = pause_seconds, threshold
        self.buffered = 0.0
        self.quiet = 0.0  # trailing seconds under the threshold

    def add(self, frame, rate):
        """Account for one frame; True when the buffer should be flushed now."""
        seconds = len(frame) / rate
        self.buffered += seconds
        self.quiet = self.quiet + seconds if level_db(frame) < self.threshold else 0.0
        if self.buffered >= self.max_seconds:
            return True
        return (self.pause_seconds > 0 and self.buffered >= self.min_seconds
                and self.quiet >= self.pause_seconds)

    def reset(self):
        self.buffered = self.quiet = 0.0


def self_check():
    rate = 16000
    quiet = np.full(rate // 10, 10 ** (-70 / 20), dtype=np.float32)   # -70 dBFS, 100 ms
    loud = np.full(rate // 10, 10 ** (-30 / 20), dtype=np.float32)    # -30 dBFS, 100 ms
    assert abs(level_db(loud) + 30) < 0.01 and level_db(np.zeros(0)) == -90.0
    # a short burst of speech inside a long quiet block still counts as speech
    block = np.concatenate([quiet] * 27 + [loud] * 3)
    assert not is_silent(block, rate) and is_silent(np.concatenate([quiet] * 30), rate)
    assert level_db(block) < -38 < peak_window_db(block, rate)
    # the workers' --silence-db override: -100 recognizes even a -70 dBFS block
    assert not is_silent(np.concatenate([quiet] * 30), rate, -100.0)
    # pause flush: needs min_seconds buffered AND pause_seconds of trailing quiet
    t = PauseTracker(max_seconds=3.0)
    assert not any(t.add(loud, rate) for _ in range(5))            # 0.5 s of speech
    assert not t.add(quiet, rate) and not t.add(quiet, rate)       # 0.2 s pause, 0.7 s total
    assert not t.add(quiet, rate)                                   # 0.3 s pause but only 0.8 s
    t.reset()
    for _ in range(8):
        t.add(loud, rate)
    assert not t.add(quiet, rate) and not t.add(quiet, rate)       # 1.0 s, 0.2 s pause
    assert t.add(quiet, rate)                                       # 1.1 s, 0.3 s pause -> flush
    # continuous speech still flushes at the hard cap
    t.reset()
    assert [t.add(loud, rate) for _ in range(30)].index(True) == 29
    # pause_seconds=0 disables early flushes
    t = PauseTracker(max_seconds=3.0, pause_seconds=0)
    assert [t.add(quiet, rate) for _ in range(30)].index(True) == 29
    return True


if __name__ == "__main__":
    self_check()
    print("audio_level self-check ok")
