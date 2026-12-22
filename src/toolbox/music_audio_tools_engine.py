"""Fixed local audio operations; no Qt, network, configuration writes or tag writes.

Every decoder receives one seekable, pinned read-only stdin and a fixed demuxer.
The existing process gateway owns child trees and bounded pipe collection. An
uncertain process cleanup quarantines this owner's entire pin stack. Time, file
and allocation limits are cooperative bounds, not an OS memory/disk sandbox.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading

from .media_runtime import media_process_environment
from .media_stream_process import pinned_media_executable
from .native_media_directory import locked_directory
from .subprocess_guard import ProcessError, run
from .utils import find_ffmpeg_exe, find_ffprobe_exe

MAX_SOURCE_BYTES = 512 * 1024 * 1024
MAX_SECONDS = 1200.0
QUICK_SECONDS = 120.0
MAX_PEAKS = 2048
PCM_RATE = 11025
MAX_OUTPUT_BYTES = 384 * 1024 * 1024
DEMUXERS = {
    '.wav': 'wav', '.mp3': 'mp3', '.flac': 'flac', '.m4a': 'mov',
    '.ogg': 'ogg', '.opus': 'ogg',
    '.aif': 'aiff', '.aiff': 'aiff', '.wma': 'asf',
}
_BLOCKED = threading.Event()
_RETAINED = []
_RETAIN_LOCK = threading.Lock()


class AudioEngineError(ValueError):
    def __init__(self, reason='unavailable', *, output=''):
        self.reason, self.output = reason, output
        super().__init__('本地音频处理未能完成')


def stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError
            result[key] = value
        return result
    def constant(_):
        raise ValueError
    return json.loads(data, object_pairs_hook=pairs, parse_constant=constant)


def _number(value, low, high):
    if isinstance(value, bool):
        raise AudioEngineError('decode')
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        raise AudioEngineError('decode') from None
    if not math.isfinite(result) or not low <= result <= high:
        raise AudioEngineError('decode')
    return result


class AudioOwner:
    """Own source, selected programs, output directory and temporary together."""
    def __init__(self, path, check):
        self.pins = ExitStack()
        self.retained = self.closed = False
        self.output = ''
        self.checkpoint = check
        self.path = Path(path)
        self.executables = {}
        try:
            if _BLOCKED.is_set():
                raise AudioEngineError('cleanup')
            if self.path.suffix.lower() not in DEMUXERS:
                raise AudioEngineError('unsupported')
            check()
            self.directory = self.pins.enter_context(locked_directory(self.path.parent))
            self.source = self.pins.enter_context(self.directory.file(self.path.name))
            info = os.fstat(self.source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not 0 < info.st_size <= MAX_SOURCE_BYTES):
                raise AudioEngineError('limit')
            self.identity = stamp(info)
            check()
        except BaseException:
            self.close()
            raise

    @property
    def size(self):
        return self.identity[2]

    def verify(self):
        self.checkpoint()
        if stamp(os.fstat(self.source.fileno())) != self.identity:
            raise AudioEngineError('changed')

    def digest(self):
        self.verify()
        self.source.seek(0)
        digest, size = hashlib.sha256(), 0
        while True:
            self.verify()
            data = self.source.read(min(1024 * 1024, self.size - size + 1))
            if not data:
                break
            digest.update(data)
            size += len(data)
            if size > self.size:
                raise AudioEngineError('changed')
        self.verify()
        if size != self.size:
            raise AudioEngineError('changed')
        return digest.digest()

    def executable(self, probe=False):
        if probe not in self.executables:
            self.verify()
            try:
                selected = (find_ffprobe_exe(strict=True) if probe
                            else find_ffmpeg_exe(strict=True))
                self.executables[probe] = self.pins.enter_context(
                    pinned_media_executable(selected, probe=probe))
            except ProcessError as error:
                if error.reason == 'cleanup':
                    self.quarantine()
                raise AudioEngineError('unavailable') from None
            except Exception:
                raise AudioEngineError('unavailable') from None
        return self.executables[probe]

    def quarantine(self):
        self.retained = True
        _BLOCKED.set()
        with _RETAIN_LOCK:
            if self not in _RETAINED:
                _RETAINED.append(self)
        raise AudioEngineError('cleanup', output=self.output)

    def close(self):
        if self.closed or self.retained:
            return
        self.closed = True
        try:
            self.pins.close()
        except BaseException:
            self.quarantine()

    def command(self, *, probe=False):
        executable = self.executable(probe)
        result = [executable, '-hide_banner', '-v', 'error' if probe else 'info',
                  '-max_alloc', '67108864', '-probesize', '8388608',
                  '-analyzeduration', '5000000', '-protocol_whitelist', 'fd',
                  '-f', DEMUXERS[self.path.suffix.lower()]]
        if not probe:
            result[1:1] = ['-nostdin', '-nostats', '-threads', '1']
        return result + ['-i', 'fd:']

    def execute(self, command, *, timeout=90.0, budget=512 * 1024, input_stream=None):
        self.verify()
        stream = self.source if input_stream is None else input_stream
        stream.seek(0)
        def cancelled():
            self.verify()
            return False
        try:
            result = run(command, stdin_file=stream, timeout=timeout,
                env=media_process_environment(), cancel=cancelled,
                max_output_bytes=budget, check=True)
        except ProcessError as error:
            if error.reason == 'cleanup':
                self.quarantine()
            if error.reason == 'cancelled':
                raise InterruptedError() from None
            reason = {'timeout': 'timeout', 'output': 'limit',
                      'start': 'unavailable', 'input': 'input'}.get(error.reason, 'decode')
            raise AudioEngineError(reason) from None
        self.verify()
        return result

    def verify_flac(self, stream, seconds):
        """Read back the pinned original temporary before exclusive publication."""
        before = stamp(os.fstat(stream.fileno()))
        command = [self.executable(probe=True), '-v', 'error', '-max_alloc', '67108864',
            '-probesize', '8388608', '-analyzeduration', '5000000',
            '-protocol_whitelist', 'fd', '-f', 'flac', '-i', 'fd:',
            '-show_entries', 'format=format_name,duration:stream=codec_type,codec_name,sample_rate,channels,bits_per_raw_sample',
            '-of', 'json']
        result = self.execute(command, timeout=20, budget=64 * 1024, input_stream=stream)
        try:
            value = _json(result.stdout.decode('utf-8'))
            streams = value['streams']
            if (type(streams) is not list or len(streams) != 1
                    or streams[0] != {'codec_type': 'audio', 'codec_name': 'flac',
                        'sample_rate': '48000', 'channels': 2, 'bits_per_raw_sample': '24'}
                    or value['format']['format_name'] != 'flac'
                    or abs(_number(value['format']['duration'], .01, MAX_SECONDS) - seconds) > .1
                    or stamp(os.fstat(stream.fileno())) != before):
                raise ValueError
        except (KeyError, TypeError, ValueError, UnicodeError):
            raise AudioEngineError('decode') from None

    def probe(self):
        command = self.command(probe=True) + [
            '-show_entries', 'format=duration:stream=codec_type,sample_rate,channels',
            '-of', 'json']
        result = self.execute(command, timeout=20, budget=64 * 1024)
        try:
            value = _json(result.stdout.decode('utf-8'))
            streams = value['streams']
            if type(streams) is not list or not 0 < len(streams) <= 64:
                raise ValueError
            audio = next(row for row in streams if row.get('codec_type') == 'audio')
            _number(audio['sample_rate'], 8000, 192000)
            _number(audio['channels'], 1, 8)
            duration = _number(value['format']['duration'], .01, 7 * 24 * 3600)
        except (KeyError, StopIteration, TypeError, ValueError, UnicodeError):
            raise AudioEngineError('decode') from None
        return duration

    def pcm(self, seconds):
        command = self.command() + [
            '-map', '0:a:0', '-vn', '-sn', '-dn', '-t', f'{seconds:.6f}',
            '-ac', '1', '-ar', str(PCM_RATE), '-c:a', 'pcm_f32le',
            '-f', 'f32le', 'pipe:1']
        result = self.execute(command, timeout=120,
            budget=math.ceil(seconds * PCM_RATE) * 4 + 512 * 1024)
        if not result.stdout or len(result.stdout) % 4:
            raise AudioEngineError('decode')
        if len(result.stdout) > math.ceil(seconds * PCM_RATE) * 4 + 4:
            raise AudioEngineError('limit')
        return result.stdout

    def waveform(self, duration):
        seconds = min(duration, MAX_SECONDS)
        frame_size = max(1, math.ceil(seconds * 48000 / MAX_PEAKS))
        filters = (f'aresample=48000,aformat=sample_fmts=flt,'
            f'atrim=duration={seconds:.6f},asetnsamples=n={frame_size}:p=0,'
            'astats=metadata=1:reset=1:measure_perchannel=none:'
            'measure_overall=Min_level+Max_level+Number_of_samples,'
            'ametadata=mode=print:file=-:direct=1')
        command = self.command() + [
            '-map', '0:a:0', '-vn', '-sn', '-dn', '-af', filters,
            '-frames:a', str(MAX_PEAKS), '-t', f'{seconds:.6f}',
            '-f', 'null', '-']
        result = self.execute(command, timeout=120, budget=768 * 1024)
        peaks, current, samples = [], {}, 0
        try:
            for line in result.stdout.decode('ascii').splitlines():
                self.checkpoint()
                if line.startswith('frame:'):
                    if current:
                        raise ValueError
                    continue
                key, separator, raw = line.partition('=')
                if not separator or key not in {
                        'lavfi.astats.Overall.Min_level',
                        'lavfi.astats.Overall.Max_level',
                        'lavfi.astats.Overall.Number_of_samples'} or key in current:
                    raise ValueError
                current[key] = _number(raw, -1e9, 1e9)
                if len(current) == 3:
                    low = current['lavfi.astats.Overall.Min_level']
                    high = current['lavfi.astats.Overall.Max_level']
                    count = current['lavfi.astats.Overall.Number_of_samples']
                    if low > high or not count.is_integer() or not 0 < count <= frame_size:
                        raise ValueError
                    samples += int(count)
                    peaks.append([max(-1.0, min(1.0, low)), max(-1.0, min(1.0, high))])
                    current = {}
            if current or not 0 < len(peaks) <= MAX_PEAKS or samples > math.ceil(seconds * 48000) + 1:
                raise ValueError
        except (UnicodeError, ValueError):
            raise AudioEngineError('decode') from None
        sampled = samples / 48000
        return {'duration': duration, 'peaks': peaks, 'sample_seconds': sampled,
                'truncated': duration > MAX_SECONDS or sampled + .05 < duration}

    def loudness(self, command, *, timeout=180):
        result = self.execute(command, timeout=timeout, budget=512 * 1024)
        try:
            text = result.stderr.decode('utf-8', 'replace')
            end, start = text.rfind('}'), text.rfind('{')
            if not 0 <= start < end or end - start > 16384:
                raise ValueError
            value = _json(text[start:end + 1])
            if type(value) is not dict:
                raise ValueError
            times = []
            for line in result.stdout.decode('ascii').splitlines():
                if line.startswith('out_time_us='):
                    raw = line.split('=', 1)[1]
                    if not re.fullmatch(r'[0-9]{1,16}', raw):
                        raise ValueError
                    times.append(int(raw) / 1_000_000)
            if not times or not 0 < max(times) <= MAX_SECONDS + .005:
                raise AudioEngineError('limit')
            if value.get('input_i') == '-inf':
                raise AudioEngineError('silent')
            for key, low, high in (
                    ('input_i', -99, 0), ('input_tp', -99, 99),
                    ('input_lra', 0, 99), ('input_thresh', -99, 0),
                    ('target_offset', -99, 99)):
                value[key] = _number(value[key], low, high)
            value['output_i'] = _number(value['output_i'], -99, 0)
            value['seconds'] = max(times)
            return value
        except AudioEngineError:
            raise
        except (KeyError, TypeError, ValueError, UnicodeError):
            raise AudioEngineError('decode') from None

    def normalize(self, output_dir, filename, target_lufs, duration):
        if duration > MAX_SECONDS:
            raise AudioEngineError('limit')
        base = 'aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,'
        target = f'loudnorm=I={target_lufs:.6f}:TP=-1.5:LRA=11'
        common = ['-map', '0:a:0', '-vn', '-sn', '-dn',
                  '-t', f'{MAX_SECONDS + .05:.6f}', '-progress', 'pipe:1']
        measured = self.loudness(self.command() + common + [
            '-af', base + target + ':print_format=json', '-f', 'null', '-'])
        directory = self.pins.enter_context(locked_directory(output_dir))
        if directory.check(filename, missing_ok=True):
            raise AudioEngineError('exists')
        temporary = self.pins.enter_context(directory.temporary())
        filter_value = (base + target
            + f':measured_I={measured["input_i"]:.6f}'
            + f':measured_TP={measured["input_tp"]:.6f}'
            + f':measured_LRA={measured["input_lra"]:.6f}'
            + f':measured_thresh={measured["input_thresh"]:.6f}'
            + f':offset={measured["target_offset"]:.6f}:linear=true:print_format=json')
        command = self.command() + common + [
            '-af', filter_value, '-map_metadata', '-1', '-ac', '2', '-ar', '48000',
            '-c:a', 'flac', '-sample_fmt', 's32', '-bits_per_raw_sample', '24',
            '-compression_level', '5', '-fs', str(MAX_OUTPUT_BYTES),
            '-f', 'flac', '-y', str(temporary.path)]
        applied = self.loudness(command)
        self.verify()
        exported = self.pins.enter_context(directory.file(temporary.name))
        size = os.fstat(exported.fileno()).st_size
        if not 0 < size < MAX_OUTPUT_BYTES:
            raise AudioEngineError('limit')
        if abs(applied['seconds'] - measured['seconds']) > .1:
            raise AudioEngineError('decode')
        self.verify_flac(exported, applied['seconds'])
        self.checkpoint()
        self.output = str(temporary.publish(filename))
        return {'output': self.output, 'input_lufs': measured['input_i'],
                'output_lufs': applied['output_i']}


def estimate_bpm(data, check):
    """Bounded spectral flux/autocorrelation estimate; no result for weak rhythm."""
    try:
        import numpy as np
    except (ImportError, OSError):
        raise AudioEngineError('dependency') from None
    check()
    signal = np.frombuffer(data, dtype='<f4')
    if (signal.size < PCM_RATE * 4 or not np.isfinite(signal).all()
            or float(np.max(np.abs(signal))) < 1e-5):
        return None
    window, hop = 512, 256
    frames = 1 + (signal.size - window) // hop
    flux = np.empty(frames, dtype=np.float64)
    taper = np.hanning(window)
    previous = np.zeros(window // 2 + 1)
    for offset in range(0, frames, 256):
        check()
        count = min(256, frames - offset)
        segment = signal[offset * hop:(offset + count - 1) * hop + window]
        blocks = np.lib.stride_tricks.sliding_window_view(segment, window)[::hop]
        spectrum = np.abs(np.fft.rfft(blocks * taper, axis=1))
        differences = np.diff(spectrum, axis=0, prepend=previous[None, :])
        flux[offset:offset + count] = np.maximum(differences, 0).sum(axis=1)
        previous = spectrum[-1].copy()
    check()
    flux = np.maximum(flux - float(np.median(flux)) * 1.5, 0)
    maximum = float(flux.max())
    if not math.isfinite(maximum) or maximum < 1e-7:
        return None
    candidates = np.flatnonzero((flux[1:-1] > flux[:-2])
        & (flux[1:-1] >= flux[2:]) & (flux[1:-1] > maximum * .08)) + 1
    onset_positions, last = [], -10**9
    for index in candidates:
        if index - last >= 60 * PCM_RATE / hop / 300 * .8:
            onset_positions.append(int(index))
            last = int(index)
    if len(onset_positions) < 6:
        return None
    length = 1 << (2 * frames - 1).bit_length()
    transformed = np.fft.rfft(flux, n=length)
    correlation = np.fft.irfft(transformed * np.conjugate(transformed), n=length)[:frames]
    correlation /= np.arange(frames, 0, -1)
    check()
    fps = PCM_RATE / hop
    low, high = max(2, int(60 * fps / 300)), min(frames - 2, math.ceil(60 * fps / 30))
    if high <= low or correlation[0] <= 0:
        return None
    lags = np.arange(low, high + 1)
    values = correlation[lags]
    maxima = (values >= correlation[lags - 1]) & (values >= correlation[lags + 1])
    scores = values * np.exp(-.15 * np.log2(60 * fps / lags / 120) ** 2)
    # Regular attacks disambiguate the very common half-tempo peak. FFT bins
    # can align twice as well at 2x the true lag; the observed attack intervals
    # provide independent timing evidence for a clearly regular sequence.
    intervals = np.diff(onset_positions)
    median = float(np.median(intervals))
    regular = intervals[(intervals >= median * .75) & (intervals <= median * 1.25)]
    if (regular.size >= 5 and regular.size >= intervals.size * .8
            and float(regular.std() / regular.mean()) < .15):
        interval = float(regular.mean())
        if 30 <= 60 * fps / interval <= 300:
            scores *= np.exp(-2.0 * np.log2(lags / interval) ** 2)
    scores[~maxima] = -1
    lag = int(lags[int(np.argmax(scores))])
    if float(correlation[lag] / correlation[0]) < .12:
        return None
    left, middle, right = (float(n) for n in correlation[lag - 1:lag + 2])
    divisor = left - 2 * middle + right
    offset = .5 * (left - right) / divisor if abs(divisor) > 1e-20 else 0
    bpm = round(60 * fps / (lag + max(-.5, min(.5, offset))))
    check()
    return bpm if 30 <= bpm <= 300 else None
