"""Audio capture: WASAPI loopback (PC audio) + microphone, with a Discord-style
input-sensitivity gate, live meters, calibration, mic test and virtual-mic passthrough.

Audio is captured in Python (PyAudioWPatch) and streamed to ffmpeg through named
pipes as raw s16le.  Every block is placed on the recording's timeline by when it was
captured (see Timeline): silence is only added where the device really delivered none
(WASAPI loopback delivers nothing while nothing is playing), and audio that merely
arrives late on a busy PC is kept whole.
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


def active_endpoint_ids() -> frozenset | None:
    """Ids of every playback/recording device that's plugged in right now. None if it can't be read."""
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
        held, ids = [enum], set()
        try:
            devs = c_void_p()  # EnumAudioEndpoints(eAll, DEVICE_STATE_ACTIVE)
            if method(enum, 3, c_uint, c_uint, POINTER(c_void_p))(enum, 2, 1, byref(devs)) < 0 or not devs:
                return None
            held.append(devs)
            n = c_uint()
            if method(devs, 3, POINTER(c_uint))(devs, byref(n)) < 0:
                return None
            for i in range(n.value):
                dev, text = c_void_p(), c_void_p()
                if method(devs, 4, c_uint, POINTER(c_void_p))(devs, i, byref(dev)) < 0 or not dev:
                    continue
                held.append(dev)
                if method(dev, 5, POINTER(c_void_p))(dev, byref(text)) >= 0 and text:
                    ids.add(ctypes.wstring_at(text.value))
                    ole32.CoTaskMemFree(text)
        finally:
            for o in reversed(held):
                method(o, 2)(o)
        return frozenset(ids)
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

    HYSTERESIS_DB = 6.0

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
            # barely at all while you're talking: a long shout isn't the room getting louder, and used to lift
            # the line above your own voice within a few seconds
            self.noise_floor_db += min(level - self.noise_floor_db, 0.002 if self.is_open else 0.05)
        thr = self.effective_threshold()
        # once open it stays open until clearly below the line: a voice hovering around it isn't chopped up
        if level >= (thr - self.HYSTERESIS_DB if self.is_open else thr):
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
        if not self.frame.any():  # pure zeros = the mic is muted, not a quiet room: keep what was learned
            return np.zeros(self.n, np.float32)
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
        prio = 0.98 * self.prev_gain ** 2 * self.prev_post + 0.02 * np.maximum(post - 1.0, 0.0)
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

    # How much audio to ask for at a time (s). Windows only keeps twice this for us; when we're held up for longer
    # (VR: a game on every core, and headset software that goes first), the rest is lost for good, however carefully
    # the timeline treats what does arrive. With 10 ms that happened now and then on an overloaded test PC, with 40 ms
    # it didn't. The virtual mic is heard live, so there it's a compromise with the delay.
    BLOCK_S = 0.04
    BLOCK_LIVE_S = 0.02

    def __init__(self, kind: str, device: Device | None, volume: float = 1.0,
                 gate: GateSettings | None = None, mono: bool = False, rate: int = 0):
        self.kind = kind
        self.device = device
        self.dev_rate = device.rate if device else 48000      # what the device delivers (differs after a device switch)
        self.rate = rate or self.dev_rate                     # what subscribers get - fixed for the source's life
        self._resampler: Resampler | None = None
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
        self._subs: list[tuple[collections.deque, bool]] = []  # (queue, wants arrival times)
        self._sub_lock = threading.Lock()
        self.block_s = self.BLOCK_S
        self._stream = None
        self._fake_thread = None
        self._running = False
        self.error = ""
        self.last_data = 0.0          # monotonic time of the last block from the device (the engine's watchdog)
        self.blocks = 0               # blocks delivered since the stream was (re)opened
        self.overflows = 0            # times Windows threw audio away because we didn't collect it in time
        self.held_up = 0              # times the mic's blocks came so late that Windows must have dropped some
        self._overflow_logged = 0.0
        self._fail_logged = 0.0

    # subscribers get processed int16 bytes (stamped: (time it arrived, bytes))
    def subscribe(self, maxlen: int = 2000, stamped: bool = False) -> collections.deque:
        q: collections.deque = collections.deque(maxlen=maxlen)
        with self._sub_lock:
            self._subs.append((q, stamped))
        return q

    def take_over(self, old: "Source"):
        """Everything listening to `old` (a running recording) listens to this source from now on."""
        with old._sub_lock:
            subs, old._subs = old._subs, []
        with self._sub_lock:
            self._subs += subs

    def unsubscribe(self, q):
        # By identity: deques compare by content, so `in`/`remove` would match ANY queue with the same
        # contents - an empty recording queue unsubscribing took the (usually empty) virtual mic's queue
        # instead, and the virtual mic went silent after every recording.
        with self._sub_lock:
            self._subs = [s for s in self._subs if s[0] is not q]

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
                                       frames_per_buffer=int(self.dev_rate * self.block_s), input=True,
                                       input_device_index=self.device.index,
                                       stream_callback=self._pa_callback)
                self.last_data = time.monotonic()  # (a fresh stream gets the watchdog's full grace period)
                self.blocks = 0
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
        now, gap = time.monotonic(), time.monotonic() - self.last_data
        self.last_data = now
        self.blocks += 1
        # WASAPI doesn't report lost audio. A mic never pauses by itself, so there it shows (PC audio does: silence)
        if self.kind == "mic" and self.blocks > 1 and gap > self.block_s * 2 + 0.02:
            self.held_up += 1
            if now - self._overflow_logged > 60:
                self._overflow_logged = now
                log.warning("mic: no audio for %.0f ms, the PC was too busy (%d times so far)", gap * 1000, self.held_up)
        if status and status & getattr(pyaudio, "paInputOverflow", 2):
            self.overflows += 1
            if self.last_data - self._overflow_logged > 60:
                self._overflow_logged = self.last_data
                log.warning("%s: Windows dropped audio because the PC was too busy (%d times so far)",
                            self.kind, self.overflows)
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

    def dead(self) -> bool:
        """Running, but the stream is gone: it never opened, or Windows ended it (output format changed, driver
        reset). Unlike stalled(), a PC that's simply playing nothing doesn't count."""
        if not self._running or self.device is None or self._fake_thread is not None:
            return False
        try:
            return self._stream is None or not self._stream.is_active()
        except Exception:
            return True

    def _fake_loop(self):  # test tone source for non-Windows dev/testing
        t0, n = time.time(), 0
        freq = 440 if self.kind == "system" else 220
        while self._running:
            frames = int(self.rate * self.block_s)
            t = (np.arange(frames) + n) / self.rate
            amp = 0.2 if (int(t[0]) % 2 == 0) else 0.002  # alternate loud/quiet seconds
            s = (np.sin(2 * np.pi * freq * t) * amp * 32767).astype(np.int16)
            self._ingest(np.stack([s] * self.in_channels, axis=1))
            n += frames
            delay = t0 + n / self.rate - time.time()
            if delay > 0:
                time.sleep(delay)

    def _ingest(self, pcm: np.ndarray):
        arrived = time.time()
        step = max(1, self.dev_rate // 100)  # the gate and the meters work in steps of 10 ms
        parts = [self._process(pcm[i:i + step]) for i in range(0, len(pcm), step)]
        data = b"".join(parts)  # (in one go: the arrival time is that of its end)
        with self._sub_lock:
            for q, stamped in self._subs:
                q.append((arrived, data) if stamped else data)

    def _process(self, pcm: np.ndarray) -> bytes:
        if self.dev_rate != self.rate and pcm.shape[0]:
            if self._resampler is None or self._resampler.rates != (self.dev_rate, self.rate, pcm.shape[1]):
                self._resampler = Resampler(self.dev_rate, self.rate, pcm.shape[1])
            pcm = self._resampler.process(pcm)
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
        return (x * 32767).astype(np.int16).tobytes()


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

class Timeline:
    """Puts captured blocks where they belong on the recording's clock, as one unbroken stream of samples.

    ffmpeg counts samples to know what time it is, so the number of samples sent has to follow the clock:
      * the device delivers nothing (a PC playing no sound): fill in silence
      * blocks arrive late but complete (a busy PC): just pass them on. How late the *least* late block of the
        last seconds was is the true offset; anything above that is only delay, and says nothing about gaps
      * the sound card's clock runs a bit fast or slow: stretch by a sample here and there, never a gap or a cut
    """
    GAP = 0.1        # s of missing (or surplus) audio before it's treated as real rather than drift
    WAIT = 0.04      # s to wait for the rest of a late burst before deciding that audio is missing
    GRACE = 0.2      # s without a block before a device that was delivering counts as silent
    LAG = 0.05       # s behind the clock while filling in silence
    DRIFT = 0.02     # s of offset at which stretching starts
    PAD = 20         # s of silence at most in one go (after the PC slept there can be hours to fill in)

    def __init__(self, rate: int, start: float):
        self.rate, self.start = rate, start      # start: clock time of the first sample
        self.sent = 0                            # frames handed out
        self.pending: collections.deque = collections.deque()
        self.last = start - 1.0
        self.idle = True
        self._late: collections.deque = collections.deque()   # (time, lateness in frames + _shift)
        self._shift = 0                          # frames added minus frames removed by stretching
        self._fixing = 0

    def push(self, stamp: float, data: bytes):
        self.pending.append((stamp, np.frombuffer(data, np.int16).reshape(-1, 2)))

    def _pad(self, frames: int) -> np.ndarray:
        self.sent += frames
        return np.zeros((frames, 2), np.int16)

    def pull(self, now: float) -> bytes:
        """What to write now (possibly nothing)."""
        if not self.pending:
            if now - self.last > self.GRACE:
                self.idle = True
                short = int((now - self.start - self.LAG) * self.rate) - self.sent
                if short > 0:
                    return self._pad(min(short, self.PAD * self.rate)).tobytes()
            return b""
        end, late = self.sent, None
        for stamp, x in self.pending:
            end += len(x)
            d = int((stamp - self.start) * self.rate) - end
            late = d if late is None else min(late, d)
        gap = int(self.GAP * self.rate)
        out = []
        if late > gap or (self.idle and late > 0):
            if not self.idle and now - self.pending[0][0] < self.WAIT:
                return b""
            if late > self.PAD * self.rate:
                return self._pad(self.PAD * self.rate).tobytes()
            out.append(self._pad(late))
            late = 0
            self._late.clear()
        blocks = [x for _, x in self.pending]
        self.last = self.pending[-1][0]
        self.pending.clear()
        self.idle = False
        x = np.concatenate(blocks)
        if late < -gap:
            if late < -5 * self.rate:       # the PC's clock was set back: carry on from here
                self.start += late / self.rate
            else:                           # this moment was already filled with silence
                x = x[min(len(x), -late):]
            late = 0
            self._late.clear()
        x = self._follow(x, now, late)
        self.sent += len(x)
        out.append(x)
        return np.concatenate(out).tobytes()

    def _follow(self, x: np.ndarray, now: float, late: int) -> np.ndarray:
        """Absorb clock drift: at most 1 sample in 480 (inaudible), only while the offset is worth fixing."""
        self._late.append((now, late + self._shift))
        while self._late[0][0] < now - 2.0:
            self._late.popleft()
        n = len(x)
        if n < 100 or now - self._late[0][0] < 1.5:
            return x
        off = min(v for _, v in self._late) - self._shift
        if abs(off) > self.DRIFT * self.rate:
            self._fixing = 1 if off > 0 else -1
        elif off * self._fixing < 0.002 * self.rate:
            self._fixing = 0
        if not self._fixing:
            return x
        k = self._fixing * max(1, n // 480)
        self._shift += k
        return stretch(x, n + k)


class PipeFeeder(threading.Thread):
    """Serves one source to ffmpeg through a named pipe (Windows) or FIFO (POSIX), starting at clock time `start`."""

    def __init__(self, source: Source, name: str, start: float | None = None):
        super().__init__(daemon=True)
        self.source = source
        self.path = (rf"\\.\pipe\{name}" if IS_WIN else f"/tmp/{name}.fifo")
        self._halt = threading.Event()
        self._q = source.subscribe(maxlen=4000, stamped=True)
        self.timeline = Timeline(source.rate, time.time() if start is None else start)
        self._pipe = None             # (not `_handle`: Python 3.13+ keeps the thread itself in there)
        self.connected = threading.Event()
        self.failed = 0
        self.ending = False           # ffmpeg was told to finish: it closing the pipe is expected
        self._create()

    def seconds(self) -> float:
        """How much sound the recording got so far."""
        return self.timeline.sent / self.source.rate

    def behind(self) -> float:
        """Seconds of sound the recording should have had by now but didn't get (a fraction of one is normal)."""
        return time.time() - self.timeline.start - self.seconds()

    def _create(self):
        if IS_WIN:
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateNamedPipeW.restype = ctypes.c_void_p
            PIPE_ACCESS_OUTBOUND, PIPE_TYPE_BYTE, PIPE_WAIT = 0x2, 0x0, 0x0
            self._k32 = k32
            self._pipe = k32.CreateNamedPipeW(self.path, PIPE_ACCESS_OUTBOUND, PIPE_TYPE_BYTE | PIPE_WAIT,
                                                1, 1 << 20, 1 << 20, 0, None)
        else:
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
            os.mkfifo(self.path)

    def run(self):
        from .priority import boost_thread
        boost_thread()
        try:
            if IS_WIN:
                self._k32.ConnectNamedPipe(ctypes_void(self._pipe), None)
                write = self._win_write
            else:
                fd = os.open(self.path, os.O_WRONLY)

                def write(b):
                    b = memoryview(b)
                    while b:
                        b = b[os.write(fd, b):]
            self.connected.set()
            while not self._halt.is_set():
                time.sleep(0.01)
                now = time.time()  # (before emptying the queue: nothing in it is newer)
                try:
                    while self._q:
                        self.timeline.push(*self._q.popleft())
                    buf = self.timeline.pull(now)
                except Exception:  # one bad block must not end the sound of the whole recording
                    self.timeline.pending.clear()
                    if not self.failed:
                        log.exception("%s: couldn't place a block of sound", self.source.kind)
                    self.failed += 1
                    continue
                if buf:
                    write(buf)
        except (BrokenPipeError, OSError) as e:
            if not self._halt.is_set() and not self.ending:
                log.warning("%s: ffmpeg stopped taking sound after %.0f s (%s)", self.source.kind, self.seconds(),
                            e or type(e).__name__)
        finally:
            self.source.unsubscribe(self._q)
            self._close()

    def _win_write(self, b: bytes):
        import ctypes
        written = ctypes.c_ulong(0)
        for i in range(0, len(b), 1 << 18):  # (Windows refuses very big writes, and that used to end the sound)
            part = b[i:i + (1 << 18)]
            if not self._k32.WriteFile(ctypes_void(self._pipe), part, len(part), ctypes.byref(written), None):
                raise BrokenPipeError(f"Windows error {ctypes.get_last_error()}")

    def _close(self):
        if IS_WIN and self._pipe:
            try:
                self._k32.DisconnectNamedPipe(ctypes_void(self._pipe))
                self._k32.CloseHandle(ctypes_void(self._pipe))
            except Exception:
                pass
            self._pipe = None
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
        self._repairs: dict[str, dict] = {}   # broken streams being brought back: kind -> {tries, next, devices}
        self._devices = None                  # every device plugged in (ids), to know when a missing one may be back
        self._pt_down = False                 # the virtual mic broke and you've been told
        self._last_full = -1e9                # when all streams were last closed to fix one of them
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
                self._devices = active_endpoint_ids()
                self._check_streams()
            except Exception:
                log.exception("audio watchdog failed")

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

    def _check_streams(self):
        """Bring back streams that broke, without disturbing the ones that work.

        A stream can die without a word: a driver reset, the output format changing, a USB hiccup. The recording
        (and the virtual mic) then get pure silence until ClipVault restarts. A mic delivers blocks even in a silent
        room, so 4 s without one means it's gone. PC audio delivers nothing while nothing plays, so there only
        Windows having ended the stream counts."""
        for kind in ("system", "mic"):
            src = getattr(self, kind)
            if src is not None and (src.dead() or (kind == "mic" and src.stalled(4.0))):
                self._repair(kind, src)
            elif src is None or src.blocks or kind == "system":  # (a reopened mic has to prove itself first)
                self._repairs.pop(kind, None)
        if self._pt_holds_ref and self._passthrough is None and self.mic is not None:
            self._repair("passthrough", None)
        elif self._passthrough is not None and self._passthrough.live:
            self._repairs.pop("passthrough", None)
            self._pt_down = False

    def _repair(self, kind: str, src: "Source | None"):
        now = time.monotonic()
        r = self._repairs.setdefault(kind, {"tries": 0, "next": 0.0, "devices": self._devices})
        replugged = r["devices"] != self._devices
        if now < r["next"] and not replugged:
            return
        r["tries"] += 1
        # Reopening just this stream is free. Re-reading the device list means closing every stream, which is a
        # gap in the PC audio too: only as the second try, and after that only once a device was plugged in or out.
        # (and not again and again: a headset mic that keeps dozing off would cut up the game's sound)
        full = replugged or (r["tries"] == 2 and now - self._last_full > 600)
        if full:
            self._last_full = now
        r["devices"] = self._devices
        r["next"] = now + min(300.0, 5.0 * 2 ** min(r["tries"] - 1, 6))
        if src is not None:
            name = src.device.name if src.device else "?"
            log.warning("%s %s stopped delivering audio - reopening it (try %d%s)",
                        "PC audio from" if kind == "system" else "microphone", name, r["tries"], ", all devices" if full else "")
        if full:
            self._follow_defaults(force=True)
        elif src is not None:
            with self._lock:
                if getattr(self, kind) is src:
                    src.rebind(src.device)
        if kind == "passthrough" and self._passthrough is None:
            self._sync_passthrough()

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
                old = (self.system, self.mic)
                self._close()
                self._open(old)

    def _open(self, carry: tuple = (None, None)):
        """carry: the (system, mic) sources being replaced. A recording in progress is still listening to those:
        it's moved to the new ones, which keep delivering at the rate it was started with."""
        a = self.cfg.get("audio")
        rates = [s.rate if s else 0 for s in carry]
        if a["system_enabled"]:
            self.system = Source("system", pick_device("loopback", a["system_device"]), a["system_volume"] / 100,
                                 rate=rates[0])
            self.system.start()
        if a["mic_enabled"]:
            self.mic = Source("mic", self._pick_mic(a["mic_device"]), a["mic_volume"] / 100,
                              gate=self.gate_settings, mono=a.get("mono_mic", False), rate=rates[1])
            self.mic.ptt_vk = _vk_for(a.get("ptt_key", "")) if a.get("push_to_talk") else 0
            self._sync_denoise()
            if a.get("passthrough_enabled") and a.get("passthrough_device"):
                self.mic.block_s = Source.BLOCK_LIVE_S
            self.mic.start()
        for s, old in ((self.system, carry[0]), (self.mic, carry[1])):
            if s and old:
                s.take_over(old)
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
            if self.mic.block_s > Source.BLOCK_LIVE_S:
                self.mic.block_s = Source.BLOCK_LIVE_S
                self.mic.rebind(self.mic.device)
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

            def state(mon, ok, msg):
                if not ok and getattr(self, "_monitor", None) is mon:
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

    def _pt_state(self, pt: "Passthrough", ok: bool, msg: str):
        with self._lock:
            if self._passthrough is not pt:
                return  # an old one that was already replaced
            if ok:
                self.passthrough_status = msg
                return
            # keep it switched on: a cable that's busy, or not there yet right after Windows starts, comes back
            # (see _check_streams)
            self._passthrough = None
            self.passthrough_status = f"Reconnecting… ({msg})"
            told, self._pt_down = self._pt_down, True
        if not told:
            self._notify("Virtual mic", f"{msg}. ClipVault keeps trying to reconnect it.", True)


class Passthrough(threading.Thread):
    """Plays the processed mic into an output device (normally a virtual cable).

    Runs a callback-driven PortAudio output stream on its own thread, through a small self-adjusting
    jitter buffer, so the virtual mic neither drops out on a busy PC nor drifts behind real time.
    on_state(self, ok, message) is told when it's live, and when it ends for any reason but stop().
    """

    def __init__(self, src: Source, device_name: str, on_state):
        super().__init__(daemon=True, name="VirtualMic")
        self.src, self.device_name = src, device_name
        self.on_state = lambda ok, msg: on_state(self, ok, msg)
        self._q = src.subscribe(maxlen=40)
        self._halt = threading.Event()
        self._jitter = JitterBuffer(48000)
        self.live = False

    def retarget(self, src: Source):
        self.src.unsubscribe(self._q)
        self.src = src
        self._q = src.subscribe(maxlen=40)

    def _callback(self, in_data, frame_count, time_info, status):
        return (self._jitter.read(frame_count).tobytes(), pyaudio.paContinue)

    def run(self):
        from .priority import boost_thread
        boost_thread()
        try:
            self._run()
        except Exception as e:
            log.exception("virtual mic failed")
            self.on_state(False, str(e))
        finally:
            self.src.unsubscribe(self._q)

    def _run(self):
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
            self._jitter = JitterBuffer(cand.rate, 0.03 + self.src.block_s)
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
        self.live = True
        self.on_state(True, f"Live → {dev.name}")
        rs, checked = None, 0.0
        try:
            while not self._halt.is_set():
                now = time.perf_counter()
                if now - checked > 0.25:
                    checked = now
                    if not stream.is_active():
                        raise RuntimeError("output stream stopped")
                try:
                    data = np.frombuffer(self._q.popleft(), dtype=np.int16).reshape(-1, 2)
                except IndexError:
                    time.sleep(0.003)
                    continue
                if dev.rate != self.src.rate:
                    if rs is None or rs.rates[0] != self.src.rate:
                        rs = Resampler(self.src.rate, dev.rate)
                    data = rs.process(data)
                self._jitter.write(data)
        finally:
            if self._jitter.underruns:
                log.info("virtual mic: ran dry %d time(s)", self._jitter.underruns)
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass

    def stop(self):
        self._halt.set()


def stretch(x: np.ndarray, n_out: int) -> np.ndarray:
    """The same int16 audio in a few samples more or less (a block that follows on stays click-free)."""
    n = len(x)
    if n_out == n or n < 2:
        return x
    xi = np.linspace(0, n - 1, n_out)
    return np.stack([np.interp(xi, np.arange(n), x[:, c]) for c in range(x.shape[1])], 1).round().astype(np.int16)


class Resampler:
    """Changes the sample rate of a stream of int16 blocks. Remembers where it was between blocks: converting each
    block on its own loses a fraction of a sample every time, which adds up to a gap about once a minute."""
    TAPS, PHASES = 32, 256

    def __init__(self, src_rate: int, dst_rate: int, channels: int = 2):
        self.rates = (src_rate, dst_rate, channels)
        self.step = src_rate / dst_rate
        cut = min(1.0, dst_rate / src_rate) * 0.95
        t = np.arange(self.TAPS) - (self.TAPS / 2 - 1) - np.arange(self.PHASES + 1)[:, None] / self.PHASES
        h = cut * np.sinc(cut * t) * np.kaiser(self.TAPS * 2 + 1, 8.0)[
            np.clip(np.round(t * 2 + self.TAPS).astype(int), 0, self.TAPS * 2)]
        self.table = (h / h.sum(1, keepdims=True)).astype(np.float32)
        self.buf = np.zeros((self.TAPS, channels), np.float32)
        self.pos = 0.0                       # next output sample's place in buf

    def process(self, x: np.ndarray) -> np.ndarray:
        self.buf = np.concatenate([self.buf, x.astype(np.float32)])
        n = max(0, math.ceil((len(self.buf) - self.TAPS - self.pos) / self.step))
        at = self.pos + np.arange(n) * self.step
        i = at.astype(np.int64)
        f = ((at - i) * self.PHASES)
        j = f.astype(np.int64)
        w = (f - j).astype(np.float32)[:, None]
        h = self.table[j] * (1 - w) + self.table[np.minimum(j + 1, self.PHASES)] * w
        out = np.einsum("nt,ntc->nc", h, self.buf[i[:, None] + np.arange(self.TAPS)]) if n else self.buf[:0]
        self.pos += n * self.step
        used = min(int(self.pos), len(self.buf))
        self.buf, self.pos = self.buf[used:], self.pos - used
        return np.clip(np.round(out), -32768, 32767).astype(np.int16)


class JitterBuffer:
    """Between the mic's blocks and an output device that wants its own, on its own clock.

    Starts playing once a small cushion has built up, keeps the cushion the same size by stretching a sample here
    and there, and grows it when this PC turns out to need more. Running dry fades out instead of clicking."""
    MAX = 0.15       # s: never lag further behind than this

    def __init__(self, rate: int, target: float = 0.04):
        self.rate, self.target = rate, target
        self._buf = np.zeros((0, 2), np.int16)
        self._lock = threading.Lock()
        self._priming = True
        self._lows: collections.deque = collections.deque(maxlen=200)  # what was left just before each block came in
        self.underruns = 0

    @property
    def queued(self) -> int:
        return len(self._buf)

    def write(self, x: np.ndarray):
        with self._lock:
            if not self._priming:
                self._lows.append(len(self._buf))
                if len(self._lows) >= 100 and len(x) > 100:
                    low, k = min(self._lows), max(1, len(x) // 480)
                    k = -k if low > self.target * self.rate else k if low < self.target * self.rate / 3 else 0
                    if k:
                        x = stretch(x, len(x) + k)
                        self._lows = collections.deque((v + k for v in self._lows), maxlen=200)
            self._buf = np.concatenate([self._buf, x])
            if len(self._buf) > self.MAX * self.rate:  # a long hiccup's backlog: skip ahead to now
                self._buf = self._buf[-int(self.target * self.rate):]
                self._lows.clear()

    def read(self, n: int) -> np.ndarray:
        with self._lock:
            if self._priming:
                if len(self._buf) < max(n, self.target * self.rate):
                    return np.zeros((n, 2), np.int16)
                self._priming = False
            out, self._buf = self._buf[:n], self._buf[n:]
            if len(out) == n:
                return out
            self.underruns += 1
            self._priming = True
            self._lows.clear()
            self.target = min(0.1, self.target + 0.01)
            fade = np.linspace(1, 0, len(out), dtype=np.float32)[:, None]
            return np.concatenate([(out * fade).astype(np.int16), np.zeros((n - len(out), 2), np.int16)])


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
    """Pick a gate threshold between 'me talking' and 'room / somebody else talking'.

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
