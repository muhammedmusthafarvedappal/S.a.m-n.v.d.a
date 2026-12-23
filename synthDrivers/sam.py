# -*- coding: utf-8 -*-
"""NVDA synthesizer: SAM - old speech programs in plain Python: SAM (1982) and the Atari ST speech."""
import heapq
import queue
import threading
import time
from array import array
from collections import OrderedDict

import config
import nvwave
from autoSettingsUtils.driverSetting import NumericDriverSetting
from logHandler import log
from speech.commands import BreakCommand, CharacterModeCommand, IndexCommand, LangChangeCommand
from synthDriverHandler import SynthDriver, VoiceInfo, synthDoneSpeaking, synthIndexReached

from ._retro.sam import VOICE_PRESETS, text_to_audio
from ._retro.text import expand_numbers, take

_RATE = 22050
_LABELS = OrderedDict([("sam", "SAM"), ("elf", "Elf"), ("little_robot", "Little robot"), ("stuffy_guy", "Stuffy guy"),
                       ("little_old_lady", "Little old lady"), ("extra_terrestrial", "Extra terrestrial")])


def _numeric(id_, label, default):
    try:
        return NumericDriverSetting(id_, label, availableInSettingsRing=True, defaultVal=default,
                                    minVal=0, maxVal=100, minStep=1, normalStep=5, largeStep=10)
    except TypeError:
        return NumericDriverSetting(id_, label, True, default)


class _Notifier(object):
    def __init__(self):
        self._heap = []
        self._seq = 0
        self._cond = threading.Condition()
        self._alive = True
        threading.Thread(target=self._run, daemon=True, name="retro-notify").start()

    def schedule(self, due, fn):
        with self._cond:
            self._seq += 1
            heapq.heappush(self._heap, (due, self._seq, fn))
            self._cond.notify()

    def clear(self):
        with self._cond:
            del self._heap[:]

    def stop(self):
        with self._cond:
            self._alive = False
            self._cond.notify()

    def _run(self):
        while True:
            with self._cond:
                while self._alive and not self._heap:
                    self._cond.wait()
                if not self._alive:
                    return
                due, _, fn = self._heap[0]
                delay = due - time.time()
                if delay > 0:
                    self._cond.wait(delay)
                    continue
                heapq.heappop(self._heap)
            try:
                fn()
            except Exception:
                log.error("SAM: notification failed", exc_info=True)


class SynthDriver(SynthDriver):
    name = "sam"
    description = "SAM (Software Automatic Mouth)"
    supportedSettings = (
        SynthDriver.VoiceSetting(),
        SynthDriver.RateSetting(),
        SynthDriver.PitchSetting(),
        SynthDriver.VolumeSetting(),
        SynthDriver.InflectionSetting(),
        _numeric("mouth", "Mouth", 50),
        _numeric("throat", "Throat", 50),
    )
    supportedCommands = {IndexCommand, CharacterModeCommand, LangChangeCommand, BreakCommand}
    supportedNotifications = {synthIndexReached, synthDoneSpeaking}

    @classmethod
    def check(cls):
        return True

    def __init__(self):
        super().__init__()
        self._voice = "sam"
        self._rate = 50
        self._pitch = 50
        self._volume = 100
        self._inflection = 50
        self._mouth = 50
        self._throat = 50
        self._gen = 0
        self._playEnd = 0.0
        self._cache = OrderedDict()
        self._notifier = _Notifier()
        self._player = None
        self._lock = threading.RLock()
        self._q = queue.Queue()
        self._alive = True
        self._thread = threading.Thread(target=self._worker, daemon=True, name="retro")
        self._thread.start()

    # ---------------------------------------------------------------- settings
    def _get_availableVoices(self):
        return OrderedDict((k, VoiceInfo(k, v, "en_US")) for k, v in _LABELS.items())

    def _get_voice(self):
        return self._voice

    def _set_voice(self, v):
        if v in _LABELS:
            self._voice = v

    def _get_language(self):
        return "en_US"

    def _get_rate(self):
        return self._rate

    def _set_rate(self, v):
        self._rate = int(v)

    def _get_pitch(self):
        return self._pitch

    def _set_pitch(self, v):
        self._pitch = int(v)

    def _get_volume(self):
        return self._volume

    def _set_volume(self, v):
        self._volume = int(v)

    def _get_inflection(self):
        return self._inflection

    def _set_inflection(self, v):
        self._inflection = int(v)

    def _get_mouth(self):
        return self._mouth

    def _set_mouth(self, v):
        self._mouth = int(v)

    def _get_throat(self):
        return self._throat

    def _set_throat(self, v):
        self._throat = int(v)

    # ---------------------------------------------------------------- speaking
    def speak(self, speechSequence):
        gen = self._gen
        P = (self._voice, self._rate, self._pitch, self._volume, self._inflection, self._mouth, self._throat)
        buf, marks = [], []

        def flush():
            text = "".join(buf).strip()
            del buf[:]
            if text:
                self._q.put((gen, "text", text, P))
            for index in marks:
                self._q.put((gen, "index", index, P))
            del marks[:]

        for item in speechSequence:
            if isinstance(item, str):
                if buf and buf[-1] and item and not buf[-1][-1].isspace() and not item[0].isspace() \
                        and buf[-1][-1].isalnum() and item[0].isalnum():
                    buf.append(" ")
                buf.append(item)
            elif isinstance(item, IndexCommand):
                marks.append(item.index)
            elif isinstance(item, BreakCommand):
                flush()
                self._q.put((gen, "break", item.time, P))
        flush()
        self._q.put((gen, "done", None, P))

    def cancel(self):
        self._gen += 1
        self._notifier.clear()
        self._playEnd = 0.0
        try:
            while True:
                self._q.get_nowait()
        except queue.Empty:
            pass
        player = self._player
        if player:
            try:
                player.stop()           # at once; nothing here waits for the worker
            except Exception:
                pass

    def pause(self, switch):
        with self._lock:
            if self._player:
                try:
                    self._player.pause(switch)
                except Exception:
                    pass

    def terminate(self):
        self._alive = False
        self.cancel()
        self._q.put(None)
        self._notifier.stop()
        self._thread.join(3)
        with self._lock:
            if self._player:
                try:
                    self._player.close()
                except Exception:
                    pass
                self._player = None

    # ---------------------------------------------------------------- audio
    def _feed(self, data):
        with self._lock:
            if self._player is None:
                try:
                    dev = config.conf["audio"]["outputDevice"]
                except Exception:
                    dev = config.conf["speech"]["outputDevice"]
                kw = dict(channels=1, samplesPerSec=_RATE, bitsPerSample=16, outputDevice=dev, wantDucking=False)
                try:
                    self._player = nvwave.WavePlayer(**kw)
                except TypeError:
                    kw.pop("wantDucking", None)
                    self._player = nvwave.WavePlayer(**kw)
            player = self._player
        player.feed(data)              # outside the lock: it may wait for the sound card, and cancel() must not wait
        self._playEnd = max(self._playEnd, time.time()) + len(data) / float(2 * _RATE)

    def _worker(self):
        try:
            import ctypes
            k = ctypes.windll.kernel32
            k.SetThreadPriority(k.GetCurrentThread(), -1)            # below normal: NVDA's own work goes first
        except Exception:
            pass
        while self._alive:
            item = self._q.get()
            if item is None:
                break
            gen, kind, arg, P = item
            if gen != self._gen:
                continue
            try:
                if kind == "text":
                    self._speakText(arg, P, gen)
                elif kind == "index":
                    self._notifier.schedule(time.time(), lambda i=arg: synthIndexReached.notify(synth=self, index=i))
                elif kind == "break":
                    self._feed(b"\0\0" * int(_RATE * arg / 1000.0))
                elif kind == "done":
                    self._notifier.schedule(max(time.time(), self._playEnd) + 0.02,
                                            lambda: synthDoneSpeaking.notify(synth=self))
            except Exception:
                log.error("SAM worker error", exc_info=True)

    def _pcm(self, piece, P):
        voice, rate, pitch, vol, infl, mouth, throat = P
        key = (piece, P)
        data = self._cache.get(key)
        if data is None:
            gain = (max(0, min(100, vol)) / 100.0) ** 1.6
            if True:
                preset = VOICE_PRESETS[voice]
                speed = max(20, min(200, int(preset["speed"] / (2.0 ** ((rate - 50) / 35.0)))))
                pit = max(10, min(200, int(preset["pitch"] / (2.0 ** ((pitch - 50) / 50.0)))))
                mo = max(20, min(255, int(preset["mouth"] * 2.0 ** ((mouth - 50) / 50.0))))
                th = max(20, min(255, int(preset["throat"] * 2.0 ** ((throat - 50) / 50.0))))
                raw = text_to_audio(expand_numbers(piece), pitch=pit, speed=speed, mouth=mo, throat=th,
                                    inflection=max(0, min(100, infl)))
                if not raw:
                    return None
                data = array("h", [max(-32768, min(32767, int((b - 128) * gain * 256.0))) for b in raw]).tobytes()
            self._cache[key] = data
            while len(self._cache) > 120:
                self._cache.popitem(last=False)
        return data

    def _speakText(self, text, P, gen):
        rest = text
        while rest and gen == self._gen:
            piece, rest = take(rest, 90)
            if not piece:
                continue
            data = self._pcm(piece, P)
            if data and gen == self._gen:
                self._feed(data)
            time.sleep(0)                             # give NVDA's other threads a turn between the pieces
