"""Audio capture: WASAPI loopback (PC audio) + microphone, with a Discord-style
input-sensitivity gate, live meters, calibration, mic test and virtual-mic passthrough.

Audio is captured in Python (PyAudioWPatch) and streamed to ffmpeg through named
pipes as raw s16le.  A wall-clock pump pads silence whenever the device goes quiet
(WASAPI loopback delivers nothing while nothing is playing), so ffmpeg's audio and
video never drift apart.
"""
from __future__ import annotations

import collections
import math
import os
import sys
import threading
import time
from dataclasses import dataclass, field

import logging

import numpy as np

log = logging.getLogger("clipvault.audio")

IS_WIN = sys.platform == "win32"

try:  # Windows-only dependency
    import pyaudiowpatch as pyaudio  # type: ignore
except Exception:  # pragma: no cover
    pyaudio = None


def db(x: float) -> float:
    return 20.0 * math.log10(max(x, 1e-7))


# ----------------------------------------------------------------------------- devices

@dataclass
class Device:
    index: int
    name: str
    channels: int
    rate: int
    kind: str  # mic | loopback | output
    is_default: bool = False


_pa_lock = threading.Lock()
_pa = None


def _get_pa():
    global _pa
    with _pa_lock:
        if _pa is None and pyaudio is not None:
            _pa = pyaudio.PyAudio()
        return _pa


def list_devices() -> dict[str, list[Device]]:
    out = {"mic": [], "loopback": [], "output": []}
    pa = _get_pa()
    if pa is None:
        return out
    try:
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    except Exception:
        return out
    def_in, def_out = wasapi.get("defaultInputDevice", -1), wasapi.get("defaultOutputDevice", -1)
    def_out_name = ""
    if def_out >= 0:
        def_out_name = pa.get_device_info_by_index(def_out)["name"]
    for i in range(pa.get_device_count()):
        d = pa.get_device_info_by_index(i)
        if d.get("hostApi") != wasapi["index"]:
            continue
        name, rate = d["name"], int(d["defaultSampleRate"])
        if d.get("isLoopbackDevice"):
            out["loopback"].append(Device(i, name.replace(" [Loopback]", ""), d["maxInputChannels"], rate,
                                          "loopback", def_out_name and def_out_name in name))
        elif d["maxInputChannels"] > 0:
            out["mic"].append(Device(i, name, d["maxInputChannels"], rate, "mic", i == def_in))
        if d["maxOutputChannels"] > 0 and not d.get("isLoopbackDevice"):
            out["output"].append(Device(i, name, d["maxOutputChannels"], rate, "output", i == def_out))
    return out


def _reset_pa():
    """PortAudio only lists devices (and which one is the default) when it starts. Start it over to see
    the current ones. Every stream must be closed first."""
    global _pa
    with _pa_lock:
        if _pa is not None:
            try:
                _pa.terminate()
            except Exception:
                pass
            _pa = None


def default_endpoint_ids() -> tuple[str, str] | None:
    """Windows' current default (playback, recording) device ids, straight from the system - this
    changes the moment a headset takes over (e.g. putting on a Quest). None if it can't be read."""
    if not IS_WIN:
        return None
    try:
        import ctypes
        import uuid
        from ctypes import POINTER, WINFUNCTYPE, byref, c_long, c_uint, c_void_p

        class GUID(ctypes.Structure):
            _fields_ = [("a", ctypes.c_ubyte * 16)]

        def guid(text):
            return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)

        def method(obj, index, *argtypes):
            vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
            return WINFUNCTYPE(c_long, c_void_p, *argtypes)(vtbl[index])

        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx(None, 0)
        ole32.CoCreateInstance.argtypes = [c_void_p, c_void_p, c_uint, c_void_p, POINTER(c_void_p)]
        ole32.CoTaskMemFree.argtypes = [c_void_p]
        enum = c_void_p()
        if ole32.CoCreateInstance(byref(guid("BCDE0395-E52F-467C-8E3D-C4579291692E")), None, 23,
                                  byref(guid("A95664D2-9614-4F35-A746-DE8DB63617E6")), byref(enum)) < 0 or not enum:
            return None
        ids = []
        try:
            for flow in (0, 1):  # eRender, eCapture (role 0 = eConsole)
                dev = c_void_p()
                if method(enum, 4, c_uint, c_uint, POINTER(c_void_p))(enum, flow, 0, byref(dev)) < 0 or not dev:
                    ids.append("")   # no such device right now
                    continue
                try:
                    text = c_void_p()
                    if method(dev, 5, POINTER(c_void_p))(dev, byref(text)) >= 0 and text:
                        ids.append(ctypes.wstring_at(text.value))
                        ole32.CoTaskMemFree(text)
                    else:
                        ids.append("")
                finally:
                    method(dev, 2)(dev)
        finally:
            method(enum, 2)(enum)
        return ids[0], ids[1]
    except Exception:
        return None


def pick_device(kind: str, wanted: str, avoid=None, fallbacks=()) -> Device | None:
    """wanted: a device name ("" = Windows' default). avoid(name) -> True for devices that must not be used
    (skipped even when wanted or default); fallbacks: names to try, in order, when those were skipped."""
    devs = list_devices().get(kind, [])
    if avoid is not None:
        devs = [d for d in devs if not avoid(d.name)]
    by_name = {d.name: d for d in devs}
    if wanted in by_name:
        return by_name[wanted]
    default = next((d for d in devs if d.is_default), None)
    if default:
        return default
    for name in fallbacks:
        if name in by_name:
            return by_name[name]
    return devs[0] if devs else None


def default_capture_name(role: int = 2) -> str:
    """Name of Windows' default recording device for a role (0 = default, 2 = default communications device).
    Changing the default mic in Sound settings usually leaves the communications one on your real mic."""
    if not IS_WIN:
        return ""
    try:
        import ctypes
        import uuid
        from ctypes import POINTER, WINFUNCTYPE, byref, c_long, c_uint, c_void_p

        class GUID(ctypes.Structure):
            _fields_ = [("a", ctypes.c_ubyte * 16)]

        class PROPERTYKEY(ctypes.Structure):
            _fields_ = [("fmtid", GUID), ("pid", ctypes.c_ulong)]

        class PROPVARIANT(ctypes.Structure):
            _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                        ("r3", ctypes.c_ushort), ("val", c_void_p), ("pad", c_void_p)]

        def guid(text):
            return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)

        def method(obj, index, *argtypes):
            vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
            return WINFUNCTYPE(c_long, c_void_p, *argtypes)(vtbl[index])

        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx(None, 0)
        ole32.CoCreateInstance.argtypes = [c_void_p, c_void_p, c_uint, c_void_p, POINTER(c_void_p)]
        enum = c_void_p()
        if ole32.CoCreateInstance(byref(guid("BCDE0395-E52F-467C-8E3D-C4579291692E")), None, 23,
                                  byref(guid("A95664D2-9614-4F35-A746-DE8DB63617E6")), byref(enum)) < 0 or not enum:
            return ""
        held = [enum]
        try:
            dev = c_void_p()
            if method(enum, 4, c_uint, c_uint, POINTER(c_void_p))(enum, 1, role, byref(dev)) < 0 or not dev:
                return ""
            held.append(dev)
            store = c_void_p()
            if method(dev, 4, c_uint, POINTER(c_void_p))(dev, 0, byref(store)) < 0 or not store:
                return ""
            held.append(store)
            key = PROPERTYKEY(guid("A45C254E-DF1C-4EFD-8020-67D146A850E0"), 14)  # PKEY_Device_FriendlyName
            pv = PROPVARIANT()
            if method(store, 5, POINTER(PROPERTYKEY), POINTER(PROPVARIANT))(store, byref(key), byref(pv)) < 0:
                return ""
            name = ctypes.wstring_at(pv.val) if pv.vt == 31 and pv.val else ""  # VT_LPWSTR
            ole32.PropVariantClear(byref(pv))
            return name
        finally:
            for o in reversed(held):
                method(o, 2)(o)
    except Exception:
        return ""


def _cable_family(name: str) -> str:
    """'CABLE Output (VB-Audio Virtual Cable)' -> 'vb-audio virtual cable': the two ends of one virtual cable
    (its playback 'Input' and recording 'Output') share the name in brackets."""
    import re
    m = re.search(r"\(([^()]*)\)\s*$", name or "")
    return m.group(1).strip().lower() if m else ""


def feeds_back(mic_name: str, passthrough_name: str) -> bool:
    """Would recording from this mic hear our own virtual-mic output? (the far end of the same cable)"""
    if not passthrough_name or not mic_name:
        return False
    fam = _cable_family(passthrough_name)
    if fam:
        return _cable_family(mic_name) == fam
    return is_virtual_output(mic_name)


# ----------------------------------------------------------------------------- gate

@dataclass
class GateSettings:
    enabled: bool = True
    auto: bool = False            # Discord-style "automatically determine input sensitivity"
    threshold_db: float = -45.0   # anything quieter than this is muted
    attack_ms: float = 5.0
    hold_ms: float = 250.0
    release_ms: float = 120.0
    floor_db: float = -80.0       # how far the gate attenuates when closed (-80 ~ silent)


class NoiseGate:
    """Envelope-follower gate with hold + smooth gain ramps (no clicks)."""

    def __init__(self, rate: int, s: GateSettings):
        self.rate, self.s = rate, s
        self.gain = 0.0
        self.env = 0.0
        self.hold_left = 0
        self.noise_floor_db = -60.0
        self.is_open = False
        self.last_level = -90.0  # the level the gate compares against (what the meter shows)

    def effective_threshold(self) -> float:
        if self.s.auto:
            return min(-20.0, max(-70.0, self.noise_floor_db + 14.0))
        return self.s.threshold_db

    def process(self, x: np.ndarray) -> np.ndarray:
        """x: float32 (frames, ch) in -1..1. Returns gated copy."""
        if x.size == 0:
            return x
        n = x.shape[0]
        rms = float(np.sqrt(np.mean(np.square(x))))
        peak = float(np.max(np.abs(x)))
        level = db(max(rms * 1.41, peak * 0.7))
        self.last_level = level
        if not self.s.enabled:
            self.is_open = True
            return x
        # slow noise-floor tracker for auto mode (rises slowly, drops fast)
        if level < self.noise_floor_db:
            self.noise_floor_db = 0.7 * self.noise_floor_db + 0.3 * level
        else:
            self.noise_floor_db += min(level - self.noise_floor_db, 0.05)
        thr = self.effective_threshold()
        if level >= thr:
            self.hold_left = int(self.s.hold_ms * self.rate / 1000)
            target = 1.0
        elif self.hold_left > 0:
            self.hold_left -= n
            target = 1.0
        else:
            target = 10 ** (self.s.floor_db / 20)
        self.is_open = target >= 1.0
        ms = self.s.attack_ms if target > self.gain else self.s.release_ms
        step = n / max(1.0, ms * self.rate / 1000)
        new_gain = self.gain + (target - self.gain) * min(1.0, step)
        ramp = np.linspace(self.gain, new_gain, n, dtype=np.float32)[:, None]
        self.gain = new_gain
        return x * ramp


# ----------------------------------------------------------------------------- noise suppression

NOISE_STRENGTH = {"light": -12.0, "medium": -20.0, "strong": -28.0}  # how far noise is pushed down (dB)


class Denoiser:
    """Removes steady background noise (fans, AC, PC whine) from the mic before the gate sees it.

    Short-time spectral filter: 20 ms frames, 10 ms hop, sqrt-Hann windows (perfect reconstruction, 10 ms
    latency). The noise spectrum is learned while you're quiet and keeps adapting slowly. Gains follow the
    decision-directed Wiener rule (smooth over time, so no 'underwater' warble) and never go below the
    strength floor.
    """

    def __init__(self, rate: int, strength: str = "medium"):
        self.rate = rate
        self.hop = max(1, rate // 100)
        self.n = self.hop * 2
        self.win = np.sqrt(np.hanning(self.n + 1)[:-1]).astype(np.float32)  # periodic: sums to 1 at 50% overlap
        f = np.fft.rfftfreq(self.n, 1.0 / rate)
        # only DC is cut outright: bins are 50 Hz wide, so a fixed rumble cut would take the bottom of deep
        # voices with it. Fan drone is removed by the adaptive gains instead (whenever you aren't covering it).
        self.rumble = (f > 0).astype(np.float32)
        self.set_strength(strength)
        self.noise = None                    # learned noise power per bin
        self.prev_gain = np.ones(len(f), np.float32)
        self.prev_post = np.ones(len(f), np.float32)
        self.inp = np.zeros(0, np.float32)   # input not yet processed
        self.tail = np.zeros(self.hop, np.float32)  # second half of the last frame, waiting for overlap-add
        self.frame = np.zeros(self.n, np.float32)
        self.out = np.zeros(self.hop, np.float32)    # 10 ms of latency so output always keeps up with input
        self.frames_seen = 0

    def set_strength(self, strength: str):
        self.floor = float(10 ** (NOISE_STRENGTH.get(strength, NOISE_STRENGTH["medium"]) / 20))

    def _process_frame(self) -> np.ndarray:
        spec = np.fft.rfft(self.frame * self.win)
        power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32) + 1e-12
        if self.noise is None:
            self.noise = power.copy()
        self.frames_seen += 1
        # learn: quickly while this bin looks like noise, very slowly upward otherwise (noise can get louder)
        quiet = power < 3.0 * self.noise
        rate = 0.15 if self.frames_seen < 50 else 0.04
        self.noise = np.where(quiet, (1 - rate) * self.noise + rate * power, self.noise * 1.002)
        # learning only from the quieter frames lands below the true noise level: a 2x margin makes the
        # gains actually reach the strength floor (tested: fan -15 dB on medium, voice untouched)
        post = power / (2.0 * self.noise)               # a-posteriori SNR
        prio =0.98 * self.prev_gain ** 2 * self.prev_post + 0.02 * np.maximum(post - 1.0, 0.0)
        gain = np.maximum(prio / (1.0 + prio), self.floor)
        self.prev_gain, self.prev_post = gain, post
        return np.fft.irfft(spec * (gain * self.rumble), self.n).astype(np.float32) * self.win

    def process(self, x: np.ndarray) -> np.ndarray:
        """x: float32 mono samples. Returns the same number of samples (delayed by one hop)."""
        self.inp = np.concatenate([self.inp, x.astype(np.float32)])
        chunks = [self.out]
        while len(self.inp) >= self.hop:
            self.frame[:self.hop] = self.frame[self.hop:]
            self.frame[self.hop:] = self.inp[:self.hop]
            self.inp = self.inp[self.hop:]
            y = self._process_frame()
            chunks.append(self.tail + y[:self.hop])
            self.tail = y[self.hop:]
        buf = np.concatenate(chunks)
        self.out = buf[len(x):]
        return buf[:len(x)]


# ----------------------------------------------------------------------------- sources

class Source:
    """One capture device. Processes audio and fans it out to subscribers."""

    BLOCK = 480  # 10 ms @ 48k

    def __init__(self, kind: str, device: Device | None, volume: float = 1.0,
                 gate: GateSettings | None = None, mono: bool = False):
        self.kind = kind
        self.device = device
        self.rate = device.rate if device else 48000          # what subscribers get - fixed for the source's life
        self.dev_rate = self.rate                             # what the device delivers (differs after a device switch)
        self.in_channels = device.channels if device else 2
        self.channels = 2
        self.volume = volume
        self.mono = mono
        self.gate = NoiseGate(self.rate, gate) if gate else None
        self.denoise: Denoiser | None = None  # mic only: set by the engine when noise suppression is on
        self.muted = False
        self.ptt_vk: int = 0          # push-to-talk virtual key, 0 = off
        self.level_db = -90.0         # post-processing peak (what gets recorded)
        self.raw_level_db = -90.0     # pre-gate level (what the mic actually hears)
        self._subs: list[collections.deque] = []
        self._sub_lock = threading.Lock()
        self._stream = None
        self._fake_thread = None
        self._running = False
        self.error = ""
        self.last_data = 0.0          # monotonic time of the last block from the device (the engine's watchdog)
        self._fail_logged = 0.0

    # subscribers get processed int16 bytes
    def subscribe(self, maxlen: int = 2000) -> collections.deque:
        q: collections.deque = collections.deque(maxlen=maxlen)
        with self._sub_lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q):
        # By identity: deques compare by content, so `in`/`remove` would match ANY queue with the same
        # contents - an empty recording queue unsubscribing took the (usually empty) virtual mic's queue
        # instead, and the virtual mic went silent after every recording.
        with self._sub_lock:
            self._subs = [s for s in self._subs if s is not q]

    def start(self):
        if self._running:
            return
        self._running = True
        if self._open_stream():
            return
        if os.environ.get("CLIPVAULT_FAKE_AUDIO"):
            self._fake_thread = threading.Thread(target=self._fake_loop, daemon=True)
            self._fake_thread.start()

    def _open_stream(self) -> bool:
        _com_init()
        pa = _get_pa()
        self.error = ""
        if pa is not None and self.device is None:
            self.error = "No device found"
        if pa is not None and self.device is not None:
            try:
                self._stream = pa.open(format=pyaudio.paInt16, channels=self.in_channels, rate=self.dev_rate,
                                       frames_per_buffer=self.BLOCK, input=True,
                                       input_device_index=self.device.index,
                                       stream_callback=self._pa_callback)
                self.last_data = time.monotonic()  # (a fresh stream gets the watchdog's full grace period)
                self._stream.start_stream()
                return True
            except Exception as e:  # device busy / unplugged
                self.error = f"{self.device.name}: {e}"
                log.warning("could not open %s source: %s", self.kind, self.error)
        return False

    def _close_stream(self):
        if self._stream is not None:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def stop(self):
        self._running = False
        self._close_stream()

    def rebind(self, device: Device | None) -> bool:
        """Switch to another device mid-recording. Subscribers (the recording, the virtual mic) stay
        attached and keep getting audio at the original rate."""
        self._close_stream()
        self.device = device
        if device is not None:
            self.dev_rate, self.in_channels = device.rate, device.channels
        return self._running and self._open_stream()

    def _pa_callback(self, in_data, frame_count, time_info, status):
        self.last_data = time.monotonic()
        try:
            self._ingest(np.frombuffer(in_data, dtype=np.int16).reshape(-1, self.in_channels))
        except Exception:
            # never silently: a chain that raises on every block is a mic that records nothing
            now = time.monotonic()
            if now - self._fail_logged > 30:
                self._fail_logged = now
                log.exception("%s audio processing failed", self.kind)
            if self.denoise is not None:  # the newest stage: drop it rather than lose the mic
                self.denoise = None
                log.warning("noise suppression turned off for this session after an error")
        return (None, pyaudio.paContinue)

    def stalled(self, secs: float) -> bool:
        """Running, but the device stopped delivering audio (stream died, driver reset, device asleep)."""
        if not self._running or self.device is None:
            return False
        return self._stream is None or time.monotonic() - self.last_data > secs

    def _fake_loop(self):  # test tone source for non-Windows dev/testing
        t0, n = time.time(), 0
        freq = 440 if self.kind == "system" else 220
        while self._running:
            frames = self.BLOCK
            t = (np.arange(frames) + n) / self.rate
            amp = 0.2 if (int(t[0]) % 2 == 0) else 0.002  # alternate loud/quiet seconds
            s = (np.sin(2 * np.pi * freq * t) * amp * 32767).astype(np.int16)
            self._ingest(np.stack([s] * self.in_channels, axis=1))
            n += frames
            delay = t0 + n / self.rate - time.time()
            if delay > 0:
                time.sleep(delay)

    def _ingest(self, pcm: np.ndarray):
        if self.dev_rate != self.rate and pcm.shape[0]:
            pcm = resample(pcm, self.dev_rate, self.rate)
        x = pcm.astype(np.float32) / 32768.0
        # channel fold to stereo
        if x.shape[1] == 1:
            x = np.repeat(x, 2, axis=1)
        elif x.shape[1] > 2:
            x = x[:, :2]
        if self.mono:
            m = x.mean(axis=1, keepdims=True)
            x = np.repeat(m, 2, axis=1)
        x = x * self.volume
        self.raw_level_db = db(float(np.max(np.abs(x))) if x.size else 0)
        dn = self.denoise
        if dn is not None and x.size:  # before the gate, so the fan never opens it (and the denoiser hears it)
            x = np.repeat(dn.process(x.mean(axis=1))[:, None], 2, axis=1)
        if self.gate is not None:
            x = self.gate.process(x)
        if self.muted or (self.ptt_vk and not _key_down(self.ptt_vk)):
            x = x * 0.0
        np.clip(x, -1.0, 1.0, out=x)
        self.level_db = db(float(np.max(np.abs(x))) if x.size else 0)
        data = (x * 32767).astype(np.int16).tobytes()
        with self._sub_lock:
            for q in self._subs:
                q.append(data)


def _key_down(vk: int) -> bool:
    if not IS_WIN:
        return True
    return bool(ctypes_user32().GetAsyncKeyState(vk) & 0x8000)


_u32 = None


def ctypes_user32():
    global _u32
    if _u32 is None:
        import ctypes
        _u32 = ctypes.WinDLL("user32")
    return _u32


# ----------------------------------------------------------------------------- pipes to ffmpeg

class PipeFeeder(threading.Thread):
    """Serves one source to ffmpeg through a named pipe (Windows) or FIFO (POSIX).

    Keeps the byte stream locked to the wall clock: pads silence when the device is
    quiet, drops backlog if it builds up, so the audio track never drifts.
    """

    def __init__(self, source: Source, name: str):
        super().__init__(daemon=True)
        self.source = source
        self.path = (rf"\\.\pipe\{name}" if IS_WIN else f"/tmp/{name}.fifo")
        self.bytes_per_sec = source.rate * source.channels * 2
        self._halt = threading.Event()
        self._q = source.subscribe(maxlen=4000)
        self._handle = None
        self.connected = threading.Event()
        self._create()

    def _create(self):
        if IS_WIN:
            import ctypes
            k32 = ctypes.WinDLL("kernel32")
            k32.CreateNamedPipeW.restype = ctypes.c_void_p
            PIPE_ACCESS_OUTBOUND, PIPE_TYPE_BYTE, PIPE_WAIT = 0x2, 0x0, 0x0
            self._k32 = k32
            self._handle = k32.CreateNamedPipeW(self.path, PIPE_ACCESS_OUTBOUND, PIPE_TYPE_BYTE | PIPE_WAIT,
                                                1, 1 << 20, 1 << 20, 0, None)
        else:
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
            os.mkfifo(self.path)

    def run(self):
        try:
            if IS_WIN:
                self._k32.ConnectNamedPipe(ctypes_void(self._handle), None)
                write = self._win_write
            else:
                fd = os.open(self.path, os.O_WRONLY)
                write = lambda b: os.write(fd, b)  # noqa: E731
            self.connected.set()
            start = time.perf_counter()
            sent = 0
            frame = self.source.channels * 2
            while not self._halt.is_set():
                time.sleep(0.01)
                target = int((time.perf_counter() - start) * self.bytes_per_sec) // frame * frame
                chunks = []
                avail = 0
                while self._q:
                    c = self._q.popleft()
                    chunks.append(c)
                    avail += len(c)
                buf = b"".join(chunks)
                behind = target - sent
                if len(buf) < behind - self.bytes_per_sec // 20:  # >50ms short -> pad silence
                    buf += bytes(behind - len(buf))
                elif len(buf) > behind + self.bytes_per_sec // 4:  # >250ms backlog -> drop oldest
                    buf = buf[len(buf) - behind:]
                    buf = buf[len(buf) % frame:] if len(buf) % frame else buf
                if buf:
                    write(buf)
                    sent += len(buf)
        except (BrokenPipeError, OSError):
            pass
        finally:
            self.source.unsubscribe(self._q)
            self._close()

    def _win_write(self, b: bytes):
        import ctypes
        written = ctypes.c_ulong(0)
        ok = self._k32.WriteFile(ctypes_void(self._handle), b, len(b), ctypes.byref(written), None)
        if not ok:
            raise BrokenPipeError

    def _close(self):
        if IS_WIN and self._handle:
            try:
                self._k32.DisconnectNamedPipe(ctypes_void(self._handle))
                self._k32.CloseHandle(ctypes_void(self._handle))
            except Exception:
                pass
            self._handle = None
        elif not IS_WIN:
            try:
                os.unlink(self.path)
            except Exception:
                pass

    def stop(self):
        self._halt.set()
        if not self.connected.is_set():  # unblock a pending connect
            try:
                if IS_WIN:
                    import ctypes
                    h = self._k32.CreateFileW(self.path, 0x80000000, 0, None, 3, 0, None)
                    self._k32.CloseHandle(ctypes.c_void_p(h))
                else:
                    fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
                    os.close(fd)
            except Exception:
                pass


def ctypes_void(h):
    import ctypes
    return ctypes.c_void_p(h)


# ----------------------------------------------------------------------------- engine

VIRTUAL_HINTS = ("cable", "vb-audio", "voicemeeter", "virtual", "vac ", "line 1", "blackhole", "steam streaming")


def is_virtual_output(name: str) -> bool:
    n = (name or "").lower()
    return any(h in n for h in VIRTUAL_HINTS)


class AudioEngine:
    """Owns the two live sources. Ref-counted: meters, recorder and passthrough share them."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.system: Source | None = None
        self.mic: Source | None = None
        self._refs = 0
        self._lock = threading.RLock()
        self._passthrough: Passthrough | None = None
        self._pt_holds_ref = False
        self.passthrough_status = "Off"
        self.on_status = None  # callback(title, message, is_error) — set by the Controller
        self.gate_settings = GateSettings()
        self.reload_gate()
        cfg.on_change(self._on_cfg)
        self._defaults = None  # (read on the watcher thread: it sets up COM for itself, not for the UI thread)
        threading.Thread(target=self._watch_defaults, daemon=True, name="AudioDeviceWatch").start()

    # -- follow Windows' default devices (a VR headset or USB headset taking over mid-game)
    def _watch_defaults(self):
        while True:
            time.sleep(2.0)
            try:
                ids = default_endpoint_ids()
                if ids is not None and ids != self._defaults:
                    old, self._defaults = self._defaults, ids
                    if old is not None:
                        self._follow_defaults(out_changed=ids[0] != old[0], in_changed=ids[1] != old[1])
                    if old is None or ids[1] != old[1]:
                        self._check_default_mic()
            except Exception:
                log.exception("audio device watch failed")
            try:
                self._check_mic()
            except Exception:
                log.exception("mic watchdog failed")

    def _check_default_mic(self):
        """Apps whose mic is 'Default' (Discord's out of the box) follow Windows' default recording device.
        Something else (a game or launcher closing, the audio interface reconnecting) can switch that default
        from the virtual cable back to the real mic, and Discord silently drops the virtual mic with it. Say
        so: the fix is to pick 'CABLE Output' in Discord itself instead of 'Default'."""
        name = default_capture_name(0)
        prev, self._default_mic = getattr(self, "_default_mic", None), name
        a = self.cfg.get("audio")
        pt = a.get("passthrough_device") if a.get("passthrough_enabled") else ""
        if prev is None or not pt or not name or name == prev:
            return
        if feeds_back(prev, pt) and not feeds_back(name, pt):
            log.info("Windows' default mic changed from %s to %s (virtual mic is on)", prev, name)
            self._notify("Virtual mic", f"Windows switched your default mic to '{name}', so apps set to 'Default' "
                         "(like Discord) stopped using the virtual mic. In Discord pick 'CABLE Output' as your "
                         "input device instead of 'Default' and this can't happen.", True)

    def _check_mic(self):
        """A mic stream can die without a word (driver reset, the interface's control app changing its
        sample rate, USB hiccup): no more callbacks, so the recording and the virtual mic get pure silence
        until ClipVault restarts. Mics deliver blocks even in a silent room, so 4 s without one means it's
        gone: reopen everything. (Not for PC audio: WASAPI loopback delivers nothing while nothing plays.)"""
        mic = self.mic
        if not mic or not mic.stalled(4.0):
            self._mic_wait = 15.0
            return
        now = time.monotonic()
        wait = getattr(self, "_mic_wait", 15.0)
        if now - getattr(self, "_mic_reopened", 0.0) < wait:
            return
        self._mic_reopened = now
        self._mic_wait = min(wait * 2, 300.0)  # still dead after a reopen (unplugged?): back off, don't spam
        log.warning("microphone %s stopped delivering audio - reopening it",
                    mic.device.name if mic.device else "?")
        self._follow_defaults(force=True)

    def _follow_defaults(self, out_changed: bool = True, in_changed: bool = True, force: bool = False):
        a = self.cfg.get("audio")
        names = []
        with self._lock:
            follow_sys = bool(self.system) and not a.get("system_device") and out_changed
            follow_mic = bool(self.mic) and not a.get("mic_device") and in_changed
            if not self._refs or not (follow_sys or follow_mic or force):
                return
            # PortAudio has to be restarted to see the new default, which needs every stream closed
            mon = getattr(self, "_monitor", None)
            if mon:  # (just a "listen to my mic" test)
                self.stop_monitor()
                mon.join(2)
            pt, self._passthrough = self._passthrough, None
            had_passthrough = pt is not None
            if pt:
                pt.stop()
                pt.join(2)
            if not self._refs:
                return
            for s in (self.system, self.mic):
                if s:
                    s._close_stream()
            _reset_pa()
            for s, wanted in ((self.system, a.get("system_device")), (self.mic, a.get("mic_device"))):
                if not s:
                    continue
                dev = (pick_device("loopback", wanted) if s.kind == "system"
                       else self._pick_mic(wanted, s.device.name if s.device else ""))
                moved = dev is not None and (s.device is None or dev.name != s.device.name)
                ok = s.rebind(dev if dev is not None else s.device)
                if moved and ok:
                    names.append(("PC audio" if s.kind == "system" else "Mic") + f" → {dev.name}")
                elif not ok and s.error:
                    self._notify(f"{'PC audio' if s.kind == 'system' else 'Microphone'} unavailable", s.error, True)
            if had_passthrough:
                self._sync_passthrough()
        if names:
            log.info("default audio device changed: %s", "; ".join(names))
            self._notify("Audio device changed", " · ".join(names))

    def _notify(self, title, msg, error=False):
        if error:
            log.warning("%s: %s", title, msg)
        if self.on_status:
            try:
                self.on_status(title, msg, error)
            except Exception:
                pass

    def reload_gate(self):
        a = self.cfg.get("audio")
        g = self.gate_settings
        g.enabled = bool(a.get("gate_enabled", True))
        g.auto = bool(a.get("gate_auto", False))
        g.threshold_db = float(a.get("gate_threshold_db", -45))
        g.hold_ms = float(a.get("gate_hold_ms", 250))
        g.release_ms = float(a.get("gate_release_ms", 120))
        g.attack_ms = float(a.get("gate_attack_ms", 5))

    def _on_cfg(self, key, value):
        if not key.startswith("audio"):
            return
        self.reload_gate()
        a = self.cfg.get("audio")
        with self._lock:
            if self.system:
                self.system.volume = a["system_volume"] / 100
            if self.mic:
                self.mic.volume = a["mic_volume"] / 100
                self.mic.mono = a.get("mono_mic", False)
                self._sync_denoise()
                self.mic.ptt_vk = _vk_for(a.get("ptt_key", "")) if a.get("push_to_talk") else 0
        if key in ("audio.system_device", "audio.mic_device", "audio.system_enabled", "audio.mic_enabled"):
            self.restart()
        if key in ("audio.passthrough_enabled", "audio.passthrough_device", "audio.mic_enabled", "audio.mic_device"):
            self._sync_passthrough()

    def acquire(self):
        with self._lock:
            self._refs += 1
            if self._refs == 1:
                self._open()

    def release(self):
        with self._lock:
            self._refs = max(0, self._refs - 1)
            if self._refs == 0:
                self._close()

    def restart(self):
        with self._lock:
            if self._refs:
                self._close()
                self._open()

    def _open(self):
        a = self.cfg.get("audio")
        if a["system_enabled"]:
            self.system = Source("system", pick_device("loopback", a["system_device"]), a["system_volume"] / 100)
            self.system.start()
        if a["mic_enabled"]:
            self.mic = Source("mic", self._pick_mic(a["mic_device"]), a["mic_volume"] / 100,
                              gate=self.gate_settings, mono=a.get("mono_mic", False))
            self.mic.ptt_vk = _vk_for(a.get("ptt_key", "")) if a.get("push_to_talk") else 0
            self._sync_denoise()
            self.mic.start()
        for s in (self.system, self.mic):
            if s and s.error:
                self._notify(f"{'PC audio' if s.kind == 'system' else 'Microphone'} unavailable", s.error, True)
        if self.mic:  # re-point an active virtual mic / monitor at the new mic
            for p in (self._passthrough, getattr(self, "_monitor", None)):
                if p:
                    p.retarget(self.mic)

    def _sync_denoise(self):
        a = self.cfg.get("audio")
        mic = self.mic
        if not mic:
            return
        if not a.get("noise_suppression"):
            mic.denoise = None
        elif mic.denoise is None:
            mic.denoise = Denoiser(mic.rate, a.get("noise_strength", "medium"))
        else:
            mic.denoise.set_strength(a.get("noise_strength", "medium"))

    def _pick_mic(self, wanted: str, current: str = "") -> Device | None:
        """The mic to record. While the virtual mic is on, never the far end of its own cable: making
        'CABLE Output' your Windows default mic (for Discord) would otherwise make ClipVault record its own
        output - a loop with no real mic in it. Then it stays on the mic it had, else the last real mic you
        used, else Windows' communications mic - and says which one, so a wrong guess is easy to fix."""
        a = self.cfg.get("audio")
        pt = a.get("passthrough_device") if a.get("passthrough_enabled") else ""
        avoid = (lambda n: feeds_back(n, pt)) if pt else None
        devs = list_devices().get("mic", [])
        default = next((d.name for d in devs if d.is_default), "")
        chose = wanted if wanted and any(d.name == wanted for d in devs) else default
        if not (avoid and chose and avoid(chose)):
            dev = pick_device("mic", wanted, avoid)
            if dev and dev.name != a.get("last_real_mic"):
                self.cfg.set("audio.last_real_mic", dev.name)  # your (or Windows') own choice: remember it
            return dev
        dev = pick_device("mic", "", avoid, (current, a.get("last_real_mic", ""), default_capture_name(2)))
        if dev and dev.name != getattr(self, "_loop_notice", None):
            self._loop_notice = dev.name
            log.info("mic %s would record the virtual mic's own output; using %s", chose, dev.name)
            self._notify("Microphone", f"'{chose}' is the virtual mic ClipVault sends to, so it records "
                         f"'{dev.name}' instead. Wrong mic? Pick yours in Audio & Mic → Input device.")
        return dev

    def _close(self):
        for s in (self.system, self.mic):
            if s:
                s.stop()
        self.system = self.mic = None

    # -- virtual mic passthrough (send the gated mic to e.g. VB-Cable for Discord/games)
    def _sync_passthrough(self):
        a = self.cfg.get("audio")
        want = a.get("passthrough_device") if a.get("passthrough_enabled") else ""
        with self._lock:
            if self._passthrough and (not want or self._passthrough.device_name != want):
                self._passthrough.stop()
                self._passthrough = None
            if not want:
                self.passthrough_status = ("Pick an output device first" if a.get("passthrough_enabled") else "Off")
                if self._pt_holds_ref:
                    self._pt_holds_ref = False
                    self.release()
                return
            if not a.get("mic_enabled"):
                self.passthrough_status = "Turn on 'Record microphone' first"
                self._notify("Virtual mic", self.passthrough_status, True)
                return
            if self._passthrough:
                return
            if not self._pt_holds_ref:
                self._pt_holds_ref = True
                self.acquire()
            if self.mic and self.mic.device and feeds_back(self.mic.device.name, want):
                self.restart()  # recording from this cable would loop: switch to the real mic first
            if not self.mic:
                self.passthrough_status = "Microphone couldn't be opened"
                self._notify("Virtual mic", self.passthrough_status, True)
                return
            self.passthrough_status = "Starting…"
            self._passthrough = Passthrough(self.mic, want, self._pt_state)
            self._passthrough.start()

    # -- temporary "listen to my mic" monitoring (never persisted, auto-stops)
    def start_monitor(self, seconds: float = 120.0):
        with self._lock:
            if getattr(self, "_monitor", None):
                return
            self.acquire()
            if not self.mic:
                self.release()
                self._notify("Listen to mic", "Microphone is off or unavailable", True)
                return
            out = pick_device("output", "")  # Windows default output = your headphones
            if not out:
                self.release()
                return

            def state(ok, msg):
                if not ok:
                    self._notify("Listen to mic", msg, True)
                    self.stop_monitor()
            self._monitor = Passthrough(self.mic, out.name, state)
            self._monitor.start()
            self._monitor_deadline = time.time() + seconds
            threading.Thread(target=self._monitor_timeout, args=(self._monitor,), daemon=True).start()

    def _monitor_timeout(self, mon):
        while getattr(self, "_monitor", None) is mon:
            if time.time() > self._monitor_deadline:
                self.stop_monitor()
                break
            time.sleep(0.5)

    def stop_monitor(self):
        with self._lock:
            mon = getattr(self, "_monitor", None)
            if not mon:
                return
            self._monitor = None
            mon.stop()
            self.release()

    @property
    def monitoring(self) -> bool:
        return getattr(self, "_monitor", None) is not None

    def _pt_state(self, ok: bool, msg: str):
        self.passthrough_status = msg
        if not ok:
            self._notify("Virtual mic stopped", msg, True)
            with self._lock:
                self._passthrough = None
            self.cfg.set("audio.passthrough_enabled", False)
            self.passthrough_status = f"Stopped — {msg}"  # keep the reason visible (the set() above resets it)


class Passthrough(threading.Thread):
    """Plays the processed mic into an output device (normally a virtual cable).

    Runs a callback-driven PortAudio output stream on its own thread with a small
    jitter buffer: underruns play silence, overruns drop the oldest audio, so the
    virtual mic never drifts behind real time.
    """

    def __init__(self, src: Source, device_name: str, on_state):
        super().__init__(daemon=True, name="VirtualMic")
        self.src, self.device_name, self.on_state = src, device_name, on_state
        self._q = src.subscribe(maxlen=40)
        self._halt = threading.Event()
        self._buf = np.zeros((0, 2), dtype=np.int16)
        self._lock = threading.Lock()
        self.out_rate = 48000

    def retarget(self, src: Source):
        self.src.unsubscribe(self._q)
        self.src = src
        self._q = src.subscribe(maxlen=40)

    def _callback(self, in_data, frame_count, time_info, status):
        with self._lock:
            have = self._buf.shape[0]
            if have >= frame_count:
                out = self._buf[:frame_count]
                self._buf = self._buf[frame_count:]
            else:
                out = np.vstack([self._buf, np.zeros((frame_count - have, 2), dtype=np.int16)])
                self._buf = self._buf[:0]
        return (out.tobytes(), pyaudio.paContinue)

    def run(self):
        _com_init()
        dev = pick_device("output", self.device_name)
        pa = _get_pa()
        if pa is None:
            self.on_state(False, "Audio system unavailable")
            return
        if not dev or dev.name != self.device_name:
            self.on_state(False, f"Output device not found: {self.device_name}")
            return
        # VB-Cable has two inputs into the same 'CABLE Output' ('CABLE Input' and 'CABLE In 16ch') and only one
        # can be in use at a time: the other refuses to open ('Invalid device'). Either reaches Discord, so
        # if the chosen one is taken, use its twin rather than failing (or playing into nothing).
        fam = _cable_family(self.device_name)
        twins = [d for d in list_devices().get("output", [])
                 if fam and d.name != dev.name and _cable_family(d.name) == fam and is_virtual_output(d.name)]
        stream, err = None, None
        for cand in [dev] + twins:
            try:
                stream = pa.open(format=pyaudio.paInt16, channels=2, rate=cand.rate, output=True,
                                 output_device_index=cand.index, frames_per_buffer=480, stream_callback=self._callback)
                stream.start_stream()
            except Exception as e:
                stream, err = None, err or e
                continue
            if cand is not dev:
                log.info("virtual mic: %s is in use, sending to %s (same cable)", dev.name, cand.name)
            dev = cand
            break
        if stream is None:
            log.warning("virtual mic open failed: %s", err)
            self.on_state(False, f"Couldn't open {self.device_name}: {err}")
            return
        self.out_rate = dev.rate
        self.on_state(True, f"Live → {dev.name}")
        max_frames = int(dev.rate * 0.12)  # keep at most 120 ms queued
        try:
            while not self._halt.is_set():
                if not self._q:
                    time.sleep(0.003)
                    continue
                data = np.frombuffer(self._q.popleft(), dtype=np.int16).reshape(-1, 2)
                if dev.rate != self.src.rate:
                    data = resample(data, self.src.rate, dev.rate)
                with self._lock:
                    self._buf = np.vstack([self._buf, data])
                    if self._buf.shape[0] > max_frames:
                        self._buf = self._buf[-max_frames:]
                if not stream.is_active():
                    raise RuntimeError("output stream stopped")
        except Exception as e:
            log.exception("virtual mic failed")
            self.on_state(False, str(e))
        finally:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
            self.src.unsubscribe(self._q)

    def stop(self):
        self._halt.set()


def resample(x: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    n_out = max(1, int(round(x.shape[0] * dst_rate / src_rate)))
    xi = np.linspace(0, x.shape[0] - 1, n_out)
    out = np.empty((n_out, x.shape[1]), dtype=np.float32)
    for c in range(x.shape[1]):
        out[:, c] = np.interp(xi, np.arange(x.shape[0]), x[:, c].astype(np.float32))
    return out.astype(np.int16)


def _com_init():
    """WASAPI needs COM on the thread that opens a stream (game-launch starts happen on a worker thread)."""
    if not IS_WIN:
        return
    try:
        import ctypes
        ctypes.WinDLL("ole32").CoInitializeEx(None, 0)  # MTA; harmless if already initialized
    except Exception:
        pass


# ----------------------------------------------------------------------------- calibration + mic test

class LevelSampler:
    """Collects raw (pre-gate) block levels from a source for N seconds."""

    def __init__(self, src: Source, seconds: float):
        self.src, self.seconds = src, seconds
        self.levels: list[float] = []

    def run(self, progress=None, stop_flag=None):
        t0 = time.time()
        while time.time() - t0 < self.seconds:
            if stop_flag and stop_flag():
                break
            g = self.src.gate
            self.levels.append(g.last_level if g is not None else self.src.raw_level_db)
            if progress:
                progress((time.time() - t0) / self.seconds)
            time.sleep(0.02)
        return self.levels


def suggest_threshold(voice_levels: list[float], room_levels: list[float]) -> dict:
    """Pick a gate threshold between 'me talking' and 'room / wife talking'.

    Uses the loud part of your speech (30th percentile of voiced blocks) and the
    loud part of the room (98th percentile), and splits the gap — biased a bit
    toward the room side so your quiet words still get through.
    """
    v = np.array([x for x in voice_levels if x > -85]) if voice_levels else np.array([])
    r = np.array([x for x in room_levels if x > -95]) if room_levels else np.array([])
    if v.size < 10:
        return {"ok": False, "reason": "Didn't hear your voice — check the mic and try again."}
    voiced = v[v > np.percentile(v, 40)]
    you = float(np.percentile(voiced, 30))
    room = float(np.percentile(r, 98)) if r.size else -70.0
    gap = you - room
    if gap < 3:
        thr = you - 2
        return {"ok": True, "threshold": round(thr, 1), "you": round(you, 1), "room": round(room, 1),
                "gap": round(gap, 1), "warn": "Your voice and the room are almost the same level at the mic. "
                "Moving the mic closer to your mouth (or turning its gain down and talking closer) will help a lot."}
    thr = room + gap * 0.4
    return {"ok": True, "threshold": round(thr, 1), "you": round(you, 1), "room": round(room, 1),
            "gap": round(gap, 1), "warn": "" if gap >= 8 else "The gap is small — expect some of the room to leak through on loud moments."}


class MicTest:
    """Record N seconds of the processed mic, then return a WAV path for playback."""

    def __init__(self, src: Source, seconds: float, out_path: str):
        self.src, self.seconds, self.out_path = src, seconds, out_path

    def run(self, progress=None):
        q = self.src.subscribe(maxlen=100000)
        t0 = time.time()
        while time.time() - t0 < self.seconds:
            if progress:
                progress((time.time() - t0) / self.seconds)
            time.sleep(0.05)
        self.src.unsubscribe(q)
        data = b"".join(q)
        import wave
        with wave.open(self.out_path, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(self.src.rate)
            w.writeframes(data)
        return self.out_path


# ----------------------------------------------------------------------------- key names

VK = {**{f"F{i}": 0x6F + i for i in range(1, 25)},
      **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
      **{str(d): 0x30 + d for d in range(10)},
      "Space": 0x20, "Enter": 0x0D, "Tab": 0x09, "CapsLock": 0x14, "Insert": 0x2D, "Delete": 0x2E, "Home": 0x24,
      "End": 0x23, "PageUp": 0x21, "PageDown": 0x22, "Pause": 0x13, "ScrollLock": 0x91,
      "PrintScreen": 0x2C, "Mouse4": 0x05, "Mouse5": 0x06, "`": 0xC0, "-": 0xBD, "=": 0xBB, "[": 0xDB,
      "]": 0xDD, ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF, "\\": 0xDC,
      "Num0": 0x60, "Num1": 0x61, "Num2": 0x62, "Num3": 0x63, "Num4": 0x64,
      "Num5": 0x65, "Num6": 0x66, "Num7": 0x67, "Num8": 0x68, "Num9": 0x69}


def _vk_for(name: str) -> int:
    if not name:
        return 0
    return VK.get(name.split("+")[-1], 0)
