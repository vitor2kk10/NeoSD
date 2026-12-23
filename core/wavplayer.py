"""WAVs curtos de interface com waveOut, sem usar o decodificador MPEG do MCI.

O MCI pode recusar até um WAV comum com erro 277. O volume é aplicado nas
amostras em memória para não mexer no volume do dispositivo ou de outros apps.
Usado só pela thread de áudio, que recolhe os buffers quando o Windows termina.
"""
import ctypes as ct
import logging
import os
import struct
import wave
from array import array

log = logging.getLogger("neosd.sfx")


class _Header(ct.Structure):
    _fields_ = [("data", ct.c_void_p), ("size", ct.c_uint32), ("recorded", ct.c_uint32),
                ("user", ct.c_size_t), ("flags", ct.c_uint32), ("loops", ct.c_uint32),
                ("next", ct.c_void_p), ("reserved", ct.c_size_t)]


def _read(path, volume):
    with wave.open(path, "rb") as w:
        channels, width, rate, frames = w.getparams()[:4]
        if (channels not in (1, 2) or width != 2 or not 8000 <= rate <= 192000
                or not 0 < frames <= min(10 * rate, 960000)):
            return None  # sons longos ou outros formatos seguem pelo MCI
        block = channels * width
        fmt = struct.pack("<HHIIHHH", 1, channels, rate, rate * block, block, 16, 0)
        samples = w.readframes(frames)
    if len(samples) != frames * block:
        return None
    if volume != 100:
        pcm = array("h", samples)
        samples = array("h", (v * volume // 100 for v in pcm)).tobytes()
    return fmt, ct.create_string_buffer(samples, len(samples))


class WavPlayer:
    def __init__(self):
        self.winmm = ct.windll.winmm
        self.cache = {}
        self.active = []

    def use(self, key, path, volume, preload=False):
        try:
            sig = (path, os.stat(path).st_mtime_ns, volume)
            if key not in self.cache or self.cache[key][0] != sig:
                self.cache[key] = sig, _read(path, volume)
            sound = self.cache[key][1]
        except (OSError, EOFError, ValueError, wave.Error):
            return False
        if not sound:
            return False
        if preload or not volume or len(self.active) >= 16:
            return True
        fmt, data = sound
        out = ct.c_void_p()
        api = self.winmm
        if api.waveOutOpen(ct.byref(out), -1, fmt, 0, 0, 0):
            return False
        header = _Header(ct.addressof(data), ct.sizeof(data))
        args = out, ct.byref(header), ct.sizeof(header)
        if not api.waveOutPrepareHeader(*args):
            if not api.waveOutWrite(*args):
                self.active.append((out, header, data))  # referências válidas até WHDR_DONE
                return True
            api.waveOutUnprepareHeader(*args)
        api.waveOutClose(out)
        log.debug("O dispositivo não aceitou o WAV de %s", key)
        return False

    def collect(self):
        for i in range(len(self.active) - 1, -1, -1):
            out, header, data = self.active[i]
            if header.flags & 1:  # WHDR_DONE
                if self.winmm.waveOutUnprepareHeader(out, ct.byref(header), ct.sizeof(header)) == 0:
                    self.winmm.waveOutClose(out)
                    self.active.pop(i)
