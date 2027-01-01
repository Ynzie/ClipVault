"""Audio must never cut out: each test is a way it used to. Run: python -m pytest tests  (any OS, no audio device needed)"""
import os
import sys
import tempfile
import threading
import time

import numpy as np
import pytest

os.environ.setdefault("APPDATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from clipvault.core import audio as A  # noqa: E402
from clipvault.core.config import Config  # noqa: E402

RATE = 48000


def tone(frames, start=0, amp=0.2, freq=200, rate=RATE):
    s = np.sin(2 * np.pi * freq * (np.arange(frames) + start) / rate) * amp
    return np.stack([s, s], 1).astype(np.float32)


def block(i, value=None):
    """10 ms of audio whose samples say which block they came from"""
    return np.full((480, 2), i + 1 if value is None else value, np.int16).tobytes()


# ---------------------------------------------------------------- recording timeline

def play(tl, arrivals, until):
    """arrivals: [(arrival time, bytes)]. Polls every 10 ms like the pipe thread. -> int16 samples written"""
    out, t, arrivals = [], 0.0, list(arrivals)
    while t < until:
        t += 0.01
        while arrivals and arrivals[0][0] <= t + 1e-9:
            tl.push(*arrivals.pop(0))
        out.append(tl.pull(t))
    return np.frombuffer(b"".join(out), np.int16).reshape(-1, 2)[:, 0]


def test_late_burst_is_not_cut():
    """Capture stalls for 120 ms, then hands over everything it held back: no silence, nothing thrown away."""
    late = {n: 1.12 for n in range(100, 112)}
    x = play(A.Timeline(RATE, 0.0), [(late.get(n, (n + 1) * .01), block(n)) for n in range(300)], 3.05)
    first = np.flatnonzero(x)[0]
    x = x[first:]
    assert not (x == 0).any()
    assert set(range(1, 300)) <= set(x.tolist())


def test_many_stalls_never_add_up():
    arr = []
    for n in range(2000):
        t = (n + 1) * .01
        k = n % 100
        arr.append((t + (0.10 - k * .01 if k < 10 else 0), block(n % 1000)))
    x = play(A.Timeline(RATE, 0.0), arr, 20.05)
    x = x[np.flatnonzero(x)[0]:]
    assert not (x == 0).any()
    assert abs(len(x) / RATE - 20.0) < 0.06


@pytest.mark.parametrize("ms", [20, 40])
def test_bigger_blocks_leave_no_holes_either(ms):
    """Blocks of the size the devices are asked for, up to 60 ms late."""
    rng = np.random.default_rng(3)
    k = ms // 10
    t = np.maximum.accumulate((np.arange(0, 3000, k) + k) * .01 + rng.uniform(0, .06, 3000 // k))
    x = play(A.Timeline(RATE, 0.0), [(t[i], block(0, 1000) * k) for i in range(len(t))], 30.05)
    x = x[np.flatnonzero(x)[0]:]
    assert (x == 1000).all() and abs(len(x) / RATE - 30.0) < 0.1


def test_silent_pc_then_sound_lands_at_the_right_time():
    """WASAPI loopback delivers nothing while nothing plays: pad, and put the next sound where it belongs."""
    arr = [((n + 1) * .01, block(n, 1000)) for n in range(100)] + [(3 + (n + 1) * .01, block(n, 2000)) for n in range(100)]
    x = play(A.Timeline(RATE, 0.0), arr, 5.0)
    assert abs(np.flatnonzero(x == 2000)[0] / RATE - 3.0) < 0.02
    assert abs(len(x) / RATE - 5.0) < 0.1
    assert (x == 1000).sum() == (x == 2000).sum() == RATE


@pytest.mark.parametrize("ppm", [-400, 400])
def test_clock_drift_is_absorbed_without_gaps(ppm):
    """The sound card's clock is never exactly the PC's. Used to cost a 50 ms hole / a cut every few minutes."""
    arr = [((n + 1) * .01 * (1 + ppm / 1e6), block(n, 1000)) for n in range(30000)]
    x = play(A.Timeline(RATE, 0.0), arr, 299.9)
    x = x[np.flatnonzero(x)[0]:]
    assert (x == 1000).all()
    assert abs(len(x) / RATE - 299.9) < 0.06


# ---------------------------------------------------------------- resampling (device switched mid-recording)

def test_resampling_loses_nothing_and_has_no_clicks():
    r, out = A.Resampler(44100, RATE), []
    src = (tone(44100 * 5, rate=44100, amp=0.5) * 32767).astype(np.int16)
    for i in range(0, len(src), 480):
        out.append(r.process(src[i:i + 480]))
    y = np.concatenate(out)[:, 0].astype(float)
    assert abs(len(y) - 5 * RATE) < 64
    y = y[200:-200]
    k = np.arange(len(y))
    basis = np.stack([np.sin(2 * np.pi * 200 * k / RATE), np.cos(2 * np.pi * 200 * k / RATE)], 1)
    resid = y - basis @ np.linalg.lstsq(basis, y, rcond=None)[0]
    assert np.abs(resid).max() < 60  # a click at a block edge would stick out


# ---------------------------------------------------------------- virtual mic

def test_virtual_mic_survives_jitter():
    """Blocks reach the virtual cable a bit unevenly on a busy PC: Discord must not hear drop-outs."""
    rng = np.random.default_rng(1)
    jb, heard, w = A.JitterBuffer(RATE), [], 0
    arrive = np.maximum.accumulate(np.arange(1, 3001) * .01 + rng.uniform(0, .03, 3000))
    for n in range(3000):
        now = (n + 1) * .01
        while w < 3000 and arrive[w] <= now:
            jb.write(np.full((480, 2), 1000, np.int16))
            w += 1
        heard.append(jb.read(480)[:, 0])
    x = np.concatenate(heard)[RATE:]
    assert (np.abs(x) < 900).sum() == 0


@pytest.mark.parametrize("ms", [20, 40])
def test_virtual_mic_survives_jitter_with_bigger_blocks(ms):
    rng = np.random.default_rng(1)
    k = ms // 10
    jb, heard, w = A.JitterBuffer(RATE, .03 + ms / 1000), [], 0
    arrive = np.maximum.accumulate(np.arange(k, 3001, k) * .01 + rng.uniform(0, .03, 3000 // k))
    for n in range(3000):
        while w < len(arrive) and arrive[w] <= (n + 1) * .01:
            jb.write(np.full((480 * k, 2), 1000, np.int16))
            w += 1
        heard.append(jb.read(480)[:, 0])
        assert jb.queued <= RATE * .15
    assert (np.abs(np.concatenate(heard)[RATE:]) < 900).sum() == 0


@pytest.mark.parametrize("ppm", [-300, 300])
def test_virtual_mic_absorbs_clock_drift(ppm):
    jb, heard, w = A.JitterBuffer(RATE), [], 0
    for n in range(30000):
        while (w + 1) * .01 * (1 + ppm / 1e6) <= (n + 1) * .01:
            jb.write(np.full((480, 2), 1000, np.int16))
            w += 1
        heard.append(jb.read(480)[:, 0])
        assert jb.queued < RATE * .15
    assert (np.abs(np.concatenate(heard)[RATE:]) < 900).sum() == 0


# ---------------------------------------------------------------- mic gate + noise suppression

def run_gate(s, levels_db):
    g, opened = A.NoiseGate(RATE, s), []
    for n, d in enumerate(levels_db):
        g.process(tone(480, n * 480, 10 ** (d / 20)))
        opened.append(g.is_open)
    return opened


def test_auto_gate_does_not_close_on_a_long_shout():
    o = run_gate(A.GateSettings(auto=True), [-60] * 200 + [-20] * 1000)
    assert all(o[205:])


def test_gate_does_not_flutter_around_the_line():
    """A voice hovering around the threshold stays in: it opens at the line, closes only clearly below it."""
    o = run_gate(A.GateSettings(threshold_db=-45, hold_ms=50), [-42] * 5 + ([-48] * 12 + [-42] * 2) * 20)
    assert all(o)
    assert not run_gate(A.GateSettings(threshold_db=-45, hold_ms=50), [-42] * 5 + [-55] * 30)[-1]


def test_noise_suppression_recovers_after_a_muted_mic():
    """A hardware mute sends pure zeros. That isn't 'the room': the fan has to be suppressed right after unmuting."""
    rng = np.random.default_rng(0)
    d = A.Denoiser(RATE, "medium")
    fan = lambda s: (rng.standard_normal(RATE * s) * .01).astype(np.float32)  # noqa: E731
    for x in (fan(3), np.zeros(RATE * 10, np.float32)):
        for i in range(0, len(x), 480):
            d.process(x[i:i + 480])
    y = np.concatenate([d.process(b) for b in np.split(fan(3), RATE * 3 // 480)])
    assert np.sqrt((y[RATE:] ** 2).mean()) < .01 * 10 ** (-10 / 20)


# ---------------------------------------------------------------- device watchdog

class FakeStream:
    def __init__(self, dev, cb):
        self.dev, self.cb, self.active = dev, cb, True

    def start_stream(self): pass
    def stop_stream(self): pass
    def close(self): self.active = False
    def is_active(self): return self.active


class FakePA:
    """Records every open; devices in `refuse` don't open."""
    def __init__(self):
        self.opened, self.refuse, self.blocks = [], set(), {}

    def open(self, **k):
        self.blocks[k.get("input_device_index")] = k["frames_per_buffer"]
        i = k.get("input_device_index", k.get("output_device_index"))
        if i in self.refuse:
            raise OSError("Invalid device")
        s = FakeStream(i, k["stream_callback"])
        self.opened.append(s)
        return s


SYS, MIC, CABLE, CABLE_OUT = 1, 2, 3, 4


@pytest.fixture
def rig(monkeypatch, tmp_path):
    pa, clock = FakePA(), [1000.0]

    class P:
        paInt16, paContinue = 8, 0
        PyAudio = staticmethod(lambda: pa)
    monkeypatch.setattr(A, "pyaudio", P)
    monkeypatch.setattr(A, "_get_pa", lambda: pa)
    resets = []
    monkeypatch.setattr(A, "_reset_pa", lambda: resets.append(clock[0]))
    monkeypatch.setattr(A, "list_devices", lambda: {
        "loopback": [A.Device(SYS, "Speakers", 2, 48000, "loopback", True)],
        "mic": [A.Device(MIC, "Headset", 1, 48000, "mic", True),
                A.Device(CABLE_OUT, "CABLE Output (VB-Audio Virtual Cable)", 2, 48000, "mic")],
        "output": [A.Device(CABLE, "CABLE Input (VB-Audio Virtual Cable)", 2, 48000, "output")]})
    monkeypatch.setattr(A.AudioEngine, "_watch_defaults", lambda self: None)
    monkeypatch.setattr(A.time, "monotonic", lambda: clock[0])
    cfg = Config(tmp_path / "s.json")
    cfg.data["audio"].update(gate_enabled=False, noise_suppression=False)
    e = A.AudioEngine(cfg)
    e.notices = []
    e.on_status = lambda *a: e.notices.append(a)
    yield e, pa, clock, resets
    if e._passthrough:
        e._passthrough.stop()


def feed(src, n=1):
    for _ in range(n):
        src._stream.cb(np.ones((480, src.in_channels), np.int16).tobytes(), 480, None, 0)


def run_for(e, clock, secs, each=lambda: None):
    for _ in range(int(secs / 2)):
        clock[0] += 2
        each()
        e._check_streams()


def test_dead_mic_does_not_keep_cutting_pc_audio(rig):
    """A mic that opens but never delivers (asleep wireless headset, unused virtual mic) used to restart ALL audio
    every ~20 s, PC audio included."""
    e, pa, clock, resets = rig
    e.acquire()
    run_for(e, clock, 600, lambda: feed(e.system))
    assert len([s for s in pa.opened if s.dev == SYS]) <= 2
    assert len(resets) <= 1


def test_mic_comes_back_without_touching_pc_audio(rig):
    e, pa, clock, resets = rig
    e.acquire()
    q = e.mic.subscribe()
    feed(e.mic)
    run_for(e, clock, 8)
    assert len([s for s in pa.opened if s.dev == MIC]) == 2 and not resets
    feed(e.mic)
    assert len(q) == 2


def test_pc_audio_comes_back_when_its_stream_dies(rig):
    """Windows ends the stream when the output device's format changes / the driver resets: PC audio was silent
    for the rest of the session."""
    e, pa, clock, _ = rig
    e.acquire()
    q = e.system.subscribe()
    e.system._stream.active = False
    run_for(e, clock, 6, lambda: feed(e.mic))
    assert e.system._stream.active
    feed(e.system)
    assert len(q) == 1


def test_a_mic_that_keeps_dozing_off_does_not_cut_up_the_game_sound(rig):
    """A VR headset's mic sleeps and wakes with the headset. Every nap used to restart the PC audio too."""
    e, pa, clock, resets = rig
    e.acquire()
    for _ in range(20):
        feed(e.mic)
        run_for(e, clock, 20, lambda: feed(e.system))
    assert len(resets) <= 1


def test_devices_are_read_with_room_to_spare(rig):
    """Windows keeps two blocks. 10 ms ones lost audio whenever a game held ClipVault up for more than 20 ms."""
    e, pa, clock, _ = rig
    e.acquire()
    assert pa.blocks[SYS] == pa.blocks[MIC] == 1920
    e.cfg.set("audio.passthrough_device", "CABLE Input (VB-Audio Virtual Cable)")
    e.cfg.set("audio.passthrough_enabled", True)
    assert pa.blocks[MIC] == 960  # heard live: less delay
    e.cfg.set("audio.passthrough_enabled", False)


def test_lost_mic_audio_is_noticed(rig):
    e, pa, clock, _ = rig
    e.acquire()
    for step in (.04, .04, .04, .3, .04):
        clock[0] += step
        feed(e.mic)
    assert e.mic.held_up == 1


def test_block_size_does_not_change_the_sound(monkeypatch):
    rng = np.random.default_rng(0)
    pcm = (rng.standard_normal((48000, 2)) * 2000).astype(np.int16)
    out = []
    for n in (480, 1920):
        s = A.Source("mic", A.Device(1, "m", 2, RATE, "mic"), gate=A.GateSettings())
        s.denoise = A.Denoiser(RATE)
        q = s.subscribe()
        for i in range(0, len(pcm), n):
            s._ingest(pcm[i:i + n])
        out.append(b"".join(q))
    assert out[0] == out[1]


def test_quiet_pc_is_not_mistaken_for_a_dead_stream(rig):
    e, pa, clock, resets = rig
    e.acquire()
    run_for(e, clock, 600, lambda: feed(e.mic))
    assert len([s for s in pa.opened if s.dev == SYS]) == 1 and not resets


def test_switching_devices_keeps_a_running_recording_fed(rig):
    """Turning the virtual mic on can make the engine swap mics; the recording's queues have to follow."""
    e, pa, clock, _ = rig
    e.acquire()
    qs, qm = e.system.subscribe(), e.mic.subscribe()
    e.restart()
    feed(e.system)
    feed(e.mic)
    assert len(qs) == 1 and len(qm) == 1


def wait(cond, secs=3):
    t = time.time()
    while not cond() and time.time() - t < secs:
        time.sleep(.01)
    return cond()


def test_virtual_mic_reconnects_instead_of_switching_itself_off(rig):
    e, pa, clock, _ = rig
    e.cfg.set("audio.passthrough_device", "CABLE Input (VB-Audio Virtual Cable)")
    e.cfg.set("audio.passthrough_enabled", True)
    assert wait(lambda: any(s.dev == CABLE for s in pa.opened))
    next(s for s in pa.opened if s.dev == CABLE).active = False
    assert wait(lambda: e._passthrough is None)
    assert e.cfg.get("audio.passthrough_enabled") is True
    run_for(e, clock, 10, lambda: feed(e.mic))
    assert wait(lambda: any(s.dev == CABLE and s.active for s in pa.opened))
    e.cfg.set("audio.passthrough_enabled", False)
    assert e._passthrough is None


def test_one_bad_block_does_not_end_the_sound(monkeypatch, tmp_path):
    src = A.Source("mic", None)
    f = A.PipeFeeder(src, f"cvtest_{os.getpid()}")
    got = []

    def reader():
        with open(f.path, "rb") as p:
            while b := p.read1(65536):
                got.append(len(b))
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    f.start()
    f._q.append((time.time(), b"odd"))  # (not whole samples: can't be placed)
    assert wait(lambda: f.failed == 1)
    n = len(got)
    assert wait(lambda: len(got) > n + 2) and f.is_alive() and f.seconds() > 0
    f.stop()
    f.join(3)
    t.join(3)


def test_hours_of_sleep_are_filled_in_bit_by_bit():
    tl = A.Timeline(1000, 0.0)
    assert len(tl.pull(7200.0)) == tl.PAD * 1000 * 4
    tl.push(7200.0, np.ones((10, 2), np.int16).tobytes())
    n = 0
    while tl.pending:
        assert len(tl.pull(7201.0)) <= (tl.PAD * 1000 + 10) * 4
        n += 1
        assert n < 400
    assert abs(tl.sent - 7_200_000) <= 100
