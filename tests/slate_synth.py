"""
Synthetic QR slate data for tests/test_slate.py: clock code observations of a
camera filming the slate screen, and a short mp4 rendering both QRs.

Model: the screen draws clock code k at slate time tau_k (ms, a new code every
code period, quantized to 0.1 ms); the camera frame i at video time v_i reads
the QR's row at v' = v_i + readout * row over an exposure of `exposure` s and
decodes the code on screen for most of it, i.e. at slate time a + b * (v' +
exposure / 2): a fitted line's a is a + b * exposure / 2.

Screen model: by default a code every CODE_PERIOD with 0.3 ms random jitter
(no screen refresh). With refresh_hz / k (clock_observations, code_taus) the
code changes only at the screen's refresh instants, every k refreshes, and tau
is the refresh instant of the first frame showing it (no jitter), as on the
slate page: the phase of the changes within a camera frame then sweeps only as
fast as k / refresh_hz drifts against the camera frame period.
"""
from typing import List, Optional, Sequence, Tuple
from fractions import Fraction
import numpy as np
import cv2
from umi.tag_tracking.slate import encode_clock, encode_separator

FPS = 60000 / 1001          # GoPro 59.94 fps
CODE_PERIOD = 3 / 60        # s, K = 3 refreshes at 60 Hz
SID, STATION = 'K3F9QZ', 'S4'
UNIX_ORIGIN_MS = 1765190000000


def code_taus(tau_first_ms: float, tau_last_ms: float, period: float = CODE_PERIOD,
        jitter_ms: float = 0.0, rng: Optional[np.random.Generator] = None, refresh_hz: Optional[float] = None,
        k: int = 3, refresh_phase_ms: float = 0.0) -> np.ndarray:
    """
    Draw times (ms, 0.1 ms quantized, increasing) of the codes shown from
    tau_first_ms to tau_last_ms, every period s with optional jitter; with
    refresh_hz: at every k-th refresh instant refresh_phase_ms + j * 1000 /
    refresh_hz (period and jitter ignored).
    """
    if refresh_hz is not None:
        period, jitter_ms = k / refresh_hz, 0.0
    n = np.arange(int(np.floor((tau_first_ms - refresh_phase_ms) / (period * 1e3))) - 1,
        int(np.ceil((tau_last_ms - refresh_phase_ms) / (period * 1e3))) + 2)
    taus = refresh_phase_ms + n * period * 1e3
    if jitter_ms > 0:
        taus = taus + (rng or np.random.default_rng(0)).uniform(-jitter_ms, jitter_ms, len(taus))
    return np.round(taus * 10) / 10


def code_at(taus: np.ndarray, tau_ms) -> np.ndarray:
    """
    Index into taus of the code on screen at slate time(s) tau_ms.
    """
    return np.searchsorted(taus, tau_ms, side='right') - 1


def clock_observations(a: float, b: float, duration: float, fps: float = FPS, period: float = CODE_PERIOD,
        exposure: float = 0.002, readout: float = 0.011, row: float = 0.4, row_noise: float = 0.01,
        drop: float = 0.3, n_outliers: int = 3, start: float = 0.0, seed: int = 0,
        refresh_hz: Optional[float] = None, k: int = 3) -> dict:
    """
    Decoded clock codes of a camera at fps filming the slate for duration s
    from video time start, slate time tau_s = a + b * v (s): frame indices,
    times v (s), taus (ms), rows (0..1); a share drop of frames not decoded,
    n_outliers decodes with a wrong tau. 'a_effective': the line a fit should
    recover (mid exposure). refresh_hz None: a code every period s with
    0.3 ms jitter; else every k refreshes of a refresh_hz screen (random
    refresh phase, code_taus); 'period_ms': the code period.
    """
    rng = np.random.default_rng(seed)
    frames = np.arange(int(round(start * fps)), int(round((start + duration) * fps)))
    times = frames / fps
    rows = np.clip(row + rng.normal(0, row_noise, len(frames)), 0, 1)
    seen_ms = 1e3 * (a + b * (times + readout * rows + exposure / 2))
    if refresh_hz is None:
        taus = code_taus(seen_ms.min(), seen_ms.max(), period, 0.3, rng)
    else:
        period = k / refresh_hz
        taus = code_taus(seen_ms.min(), seen_ms.max(), rng=rng, refresh_hz=refresh_hz, k=k,
            refresh_phase_ms=rng.uniform(0, 1e3 / refresh_hz))
    observed = taus[code_at(taus, seen_ms)]
    keep = rng.random(len(frames)) >= drop
    bad = rng.choice(np.flatnonzero(keep), size=min(n_outliers, int(keep.sum())), replace=False)
    observed = observed.copy()
    observed[bad] += rng.choice([-1, 1], len(bad)) * rng.uniform(200, 5000, len(bad))
    return {'frames': frames[keep], 'times': times[keep], 'taus': observed[keep], 'rows': rows[keep],
        'readout': readout, 'a_effective': a + b * exposure / 2, 'b': b, 'outliers': frames[bad],
        'period_ms': period * 1e3}


def qr_image(text: str, size: int) -> np.ndarray:
    """
    QR code of text (alphanumeric mode), black on white with quiet zone, size x size px.
    """
    params = cv2.QRCodeEncoder_Params()
    params.mode = cv2.QRCodeEncoder_MODE_ALPHANUMERIC
    params.correction_level = cv2.QRCodeEncoder_CORRECT_LEVEL_M
    code = cv2.QRCodeEncoder.create(params).encode(text)
    return cv2.resize(code, (size, size), interpolation=cv2.INTER_NEAREST)


def separator_states(tau_marks_ms: Sequence[float], task: int = 7) -> List[Tuple[float, str]]:
    """
    (from tau ms, separator payload) of the sequence IDLE -> REC 1 -> DONE 1 ->
    REC 2 -> DISCARD 2 with state changes at the 4 marks.
    """
    t1, t2, t3, t4 = tau_marks_ms
    return [
        (-np.inf, encode_separator(SID, STATION, 0, 0, None, None, 'IDLE')),
        (t1, encode_separator(SID, STATION, 1, task, t1, None, 'REC')),
        (t2, encode_separator(SID, STATION, 1, task, t1, t2, 'DONE')),
        (t3, encode_separator(SID, STATION, 2, task, t3, None, 'REC')),
        (t4, encode_separator(SID, STATION, 2, task, t3, t4, 'DISCARD')),
    ]


def write_slate_video(path: str, a: float, duration: float = 8.0, fps: Fraction = Fraction(60000, 1001),
        size: Tuple[int, int] = (960, 540), qr_size: int = 200, readout: float = 0.011,
        visible: Tuple[float, float] = (1.2, 7.0), seed: int = 0, refresh_hz: Optional[float] = None,
        k: int = 3, marks_ms: Optional[Sequence[float]] = None) -> dict:
    """
    Short mp4 (H.264, PyAV) of the slate screen: clock QR left, separator QR
    right, shown from visible[0] to visible[1] s (blank before and after).
    refresh_hz / k: codes drawn at every k-th refresh (code_taus), else every
    CODE_PERIOD with jitter. marks_ms: the 4 separator keypress taus (the same
    for several videos filming one screen), default within this video's visible part.
    Frame i (time i / fps) shows at the QRs' row r the screen at slate time
    a + v + readout * r (b = 1, no exposure). Separator changes at 4 marks
    within the visible part. Returns the truth: {'a', 'readout', 'row', 'taus',
    'states', 'marks_ms', 'n_frames', 'fps'}.
    """
    import av
    rng = np.random.default_rng(seed)
    w, h = size
    top = (h - qr_size) // 2
    row = (top + qr_size / 2) / h
    n_frames = int(round(duration * fps))
    v = np.arange(n_frames) / float(fps)
    seen_ms = 1e3 * (a + v + readout * row)
    taus = code_taus(seen_ms.min(), seen_ms.max(), CODE_PERIOD, 0.3, rng, refresh_hz=refresh_hz, k=k)
    v0, v1 = visible
    if marks_ms is None:
        marks_ms = [1e3 * (a + v0 + f * (v1 - v0)) for f in (0.15, 0.4, 0.6, 0.85)]
    marks = [round(m * 10) / 10 for m in marks_ms]
    states = separator_states(marks)
    state_taus = np.array([s[0] for s in states])

    container = av.open(path, 'w')
    stream = container.add_stream('libx264', rate=fps)
    stream.width, stream.height, stream.pix_fmt = w, h, 'yuv420p'
    stream.options = {'crf': '18', 'g': '30'}
    clock_cache, sep_cache = dict(), dict()
    for i in range(n_frames):
        image = np.full((h, w), 128, dtype=np.uint8)
        if v0 <= v[i] < v1:
            tau = taus[code_at(taus, seen_ms[i])]
            if tau not in clock_cache:
                clock_cache[tau] = qr_image(encode_clock(SID, STATION, tau, UNIX_ORIGIN_MS + int(tau)), qr_size)
            sep = states[int(np.searchsorted(state_taus, seen_ms[i], side='right') - 1)][1]
            if sep not in sep_cache:
                sep_cache[sep] = qr_image(sep, qr_size)
            image[top:top + qr_size, w // 4 - qr_size // 2:w // 4 + qr_size // 2] = clock_cache[tau]
            image[top:top + qr_size, 3 * w // 4 - qr_size // 2:3 * w // 4 + qr_size // 2] = sep_cache[sep]
        frame = av.VideoFrame.from_ndarray(cv2.cvtColor(image, cv2.COLOR_GRAY2RGB), format='rgb24')
        frame.pts = i
        frame.time_base = Fraction(1) / fps
        for packet in stream.encode(frame):
            container.mux(packet)
    for packet in stream.encode():
        container.mux(packet)
    container.close()
    return {'a': a, 'readout': readout, 'row': row, 'taus': taus, 'states': states, 'marks_ms': marks,
        'n_frames': n_frames, 'fps': float(fps)}
