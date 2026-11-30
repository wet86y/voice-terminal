"""Windows output-mix reference, prepared independently of microphone capture."""
from __future__ import annotations

import ctypes as ct
import logging
import threading
import time
import uuid

from .reference import RenderReference

logger = logging.getLogger(__name__)


def _guid(value):
    return (ct.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)


def _call(pointer, index, arguments, *values):
    table = ct.cast(pointer, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    result = ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, *arguments)(table[index])(pointer, *values)
    if result < 0:
        raise OSError(f'WASAPI 0x{result & 0xffffffff:08x}')
    return result


class _Format(ct.Structure):
    _pack_ = 2
    _fields_ = [('tag', ct.c_ushort), ('channels', ct.c_ushort), ('rate', ct.c_uint),
                ('bytes_per_second', ct.c_uint), ('block_align', ct.c_ushort),
                ('bits', ct.c_ushort), ('extra', ct.c_ushort)]


class WasapiLoopback:
    """A shared output-endpoint client; all COM calls stay on its owner thread."""
    def __init__(self):
        self.ole = ct.OleDLL('ole32')
        self.kernel = ct.WinDLL('kernel32', use_last_error=True)
        self.ole.CoInitializeEx.argtypes = [ct.c_void_p, ct.c_uint]
        self.ole.CoInitializeEx(None, 0)
        self.ole.CoTaskMemFree.argtypes = [ct.c_void_p]
        self.kernel.CreateEventW.argtypes = [ct.c_void_p, ct.c_int, ct.c_int, ct.c_wchar_p]
        self.kernel.CreateEventW.restype = ct.c_void_p
        self.kernel.WaitForSingleObject.argtypes = [ct.c_void_p, ct.c_uint]
        self.kernel.CloseHandle.argtypes = [ct.c_void_p]
        self.enumerator, self.device, self.client, self.capture = [ct.c_void_p() for _ in range(4)]
        self.event = None
        self.started = False
        self._filter_tail = None
        self._filter = None
        self._expected_position = None
        try:
            self.ole.CoCreateInstance.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_uint, ct.c_void_p, ct.c_void_p]
            self.ole.CoCreateInstance(_guid('bcde0395-e52f-467c-8e3d-c4579291692e'), None, 23,
                                     _guid('a95664d2-9614-4f35-a746-de8db63617e6'), ct.byref(self.enumerator))
            self.device = self._default_device()
            self.endpoint_id = self._device_id(self.device)
            _call(self.device, 3, [ct.c_void_p, ct.c_uint, ct.c_void_p, ct.c_void_p],
                  _guid('1cb9ad4c-dbfa-4c32-b178-c2f568a703b2'), 23, None, ct.byref(self.client))
            raw = ct.c_void_p()
            _call(self.client, 8, [ct.c_void_p], ct.byref(raw))
            try:
                self.format = _Format.from_buffer_copy(ct.string_at(raw, ct.sizeof(_Format)))
                tag = self.format.tag
                if tag == 0xfffe and self.format.extra >= 22:
                    tag = int.from_bytes(ct.string_at(raw.value + 24, 4), 'little')
                self.floating = tag == 3 and self.format.bits == 32
                if not self.floating and not (tag == 1 and self.format.bits in (16, 24, 32)):
                    raise ValueError('系统播放回环格式不支持。')
                if self.format.block_align != self.format.channels * (self.format.bits // 8):
                    raise ValueError('系统播放回环采样帧布局不支持。')
                _call(self.client, 3, [ct.c_int, ct.c_uint, ct.c_longlong, ct.c_longlong, ct.c_void_p, ct.c_void_p],
                      0, 0x20000 | 0x40000, 0, 0, raw, None)
            finally:
                self.ole.CoTaskMemFree(raw)
            _call(self.client, 14, [ct.c_void_p, ct.c_void_p],
                  _guid('c8adbd64-e71e-48a0-a4de-185c395cd317'), ct.byref(self.capture))
            self.event = self.kernel.CreateEventW(None, 0, 0, None)
            if not self.event:
                raise ct.WinError(ct.get_last_error())
            _call(self.client, 13, [ct.c_void_p], self.event)
            _call(self.client, 10, [])
            self.started = True
        except BaseException:
            self.close()
            raise

    def _default_device(self):
        device = ct.c_void_p()
        _call(self.enumerator, 4, [ct.c_int, ct.c_int, ct.c_void_p], 0, 0, ct.byref(device))
        return device

    def _device_id(self, device):
        value = ct.c_void_p()
        _call(device, 5, [ct.c_void_p], ct.byref(value))
        try:
            return ct.wstring_at(value)
        finally:
            self.ole.CoTaskMemFree(value)

    def endpoint_changed(self):
        device = self._default_device()
        try:
            return self._device_id(device) != self.endpoint_id
        finally:
            _call(device, 2, [])

    def poll(self):
        import numpy as np
        self.kernel.WaitForSingleObject(self.event, 10)
        size = ct.c_uint()
        _call(self.capture, 5, [ct.c_void_p], ct.byref(size))
        while size.value:
            data, frames, flags = ct.c_void_p(), ct.c_uint(), ct.c_uint()
            position, qpc = ct.c_ulonglong(), ct.c_ulonglong()
            _call(self.capture, 3, [ct.c_void_p] * 5, ct.byref(data), ct.byref(frames),
                  ct.byref(flags), ct.byref(position), ct.byref(qpc))
            try:
                count = frames.value
                gap = bool(flags.value & 1) or (self._expected_position is not None
                                               and position.value != self._expected_position)
                if flags.value & 2:
                    mono = np.zeros(count, dtype=np.float32)
                else:
                    raw = ct.string_at(data, count * self.format.block_align)
                    if self.format.bits == 24:
                        values = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
                        samples = values[:, 0] | values[:, 1] << 8 | values[:, 2] << 16
                        samples = ((samples ^ 0x800000) - 0x800000) / 8388608
                    else:
                        dtype = '<f4' if self.floating else '<i2' if self.format.bits == 16 else '<i4'
                        samples = np.frombuffer(raw, dtype=dtype).astype(np.float32)
                        if not self.floating:
                            samples /= 2 ** (self.format.bits - 1)
                    mono = samples.reshape(count, self.format.channels).mean(axis=1)
                delay = 0
                if self.format.rate > 16000:
                    if self._filter is None:
                        x = np.arange(31) - 15
                        cutoff = 7200 / self.format.rate
                        self._filter = np.sinc(2 * cutoff * x) * np.hanning(31)
                        self._filter /= self._filter.sum()
                    if self._filter_tail is None or gap:
                        self._filter_tail = np.zeros(30)
                    source = np.concatenate((self._filter_tail, mono))
                    mono = np.convolve(source, self._filter, mode='valid')
                    self._filter_tail = source[-30:]
                    delay = 15 / self.format.rate
                pcm = np.clip(np.rint(mono * 32768), -32768, 32767).astype('<i2').tobytes()
                # Timestamp errors cannot supply a trustworthy reverse window.
                if not flags.value & 4 and qpc.value:
                    self._expected_position = position.value + count
                    yield pcm, position.value, qpc.value / 10_000_000 - delay, gap
                else:
                    self._filter_tail = None
            finally:
                _call(self.capture, 4, [ct.c_uint], frames.value)
            _call(self.capture, 5, [ct.c_void_p], ct.byref(size))

    def close(self):
        if self.started:
            try:
                _call(self.client, 11, [])
            except OSError:
                pass
        for pointer in (self.capture, self.client, self.device, self.enumerator):
            if pointer:
                _call(pointer, 2, [])
                pointer.value = None
        if self.event:
            self.kernel.CloseHandle(self.event)
            self.event = None
        self.ole.CoUninitialize()


class SystemLoopbackReference:
    def __init__(self, *, stream_factory=WasapiLoopback):
        self._factory = stream_factory
        self._reference = None
        self._clock_offset = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.last_received_at = None
        self.error = None
        self.generation = 0
        self._thread = threading.Thread(target=self._run, name='system-aec-reference', daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            stream = None
            try:
                stream = self._factory()
                with self._lock:
                    self._reference = RenderReference(stream.format.rate)
                    self._clock_offset = None
                    self.generation += 1
                next_check = time.monotonic() + .5
                while not self._stop.is_set():
                    for pcm, position, at, gap in stream.poll():
                        if self._stop.is_set():
                            break
                        with self._lock:
                            if gap:
                                self._reference = RenderReference(stream.format.rate)
                                self.generation += 1
                            # Keep samples on the device's continuous position axis.
                            # One current QPC anchor maps the entire read window;
                            # packet timestamp jitter must not create PCM holes.
                            sample_at = position / stream.format.rate
                            self._reference.submit(pcm, sample_at)
                            self._clock_offset = at - sample_at
                            self.last_received_at, self.error = time.monotonic(), None
                    if time.monotonic() >= next_check:
                        next_check = time.monotonic() + .5
                        if stream.endpoint_changed():
                            break
            except Exception as error:
                with self._lock:
                    self.error = str(error)
                logger.warning('audio.system_reference_unavailable error=%s', self.error)
            finally:
                if stream is not None:
                    stream.close()
                with self._lock:
                    self._reference = None
                    self._clock_offset = None
                    self.last_received_at = None
                    self.generation += 1
            self._stop.wait(.5)

    def read(self, at, samples, rate):
        if self._stop.is_set():
            return None
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if (self._reference is None or self._clock_offset is None or self.last_received_at is None
                    or time.monotonic() - self.last_received_at > .5):
                return self.generation, None
            return self.generation, self._reference.read(at - self._clock_offset, samples, rate)
        finally:
            self._lock.release()

    def close(self):
        self._stop.set()
        # The owner thread releases its own COM objects. Device activation
        # can be slow; teardown never joins it on the voice event loop.
