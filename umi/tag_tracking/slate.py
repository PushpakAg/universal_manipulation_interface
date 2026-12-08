"""
QR slate: clock sync and episode separation from the videos alone
(docs/qr_slate_spec.md).

A screen at the station shows a clock QR (a new code every ~50 ms carrying
tau, the slate page's clock in ms since page load, one slate session SID per
page load) and a separator QR (state of the current / last episode). Per
video and SID, the decoded clock codes give a line tau_s = a + b * v'
(tau_s = tau / 1000, v' = frame time + readout * QR row fraction, s); the
separators seen in any video give the episodes in slate time.

Payloads (QR alphanumeric charset, fields separated by '/', tau in 0.1 ms):
    C/<SID>/<STATION>/<T>/<U>
    E/<SID>/<STATION>/<N>/<TASK>/<TS>/<TE>/<STATUS>
"""
from typing import Dict, List, Optional, Sequence, Tuple
import re
import numpy as np

CLOCK, SEPARATOR = 'clock', 'separator'
STATUSES = ('IDLE', 'REC', 'DONE', 'DISCARD')
# most final state of an episode wins when several are seen
STATUS_PRIORITY = {'REC': 0, 'DONE': 1, 'DISCARD': 2}

QR_ALPHANUMERIC = set('0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:')
SID_RE = re.compile(r'^[0-9A-Z]{6}$')
STATION_RE = re.compile(r'^[0-9A-Z]{1,8}$')
INT_RE = re.compile(r'^[0-9]+$')

# episodes.boundary: slate (the config's episodes section)
SLATE_DEFAULTS = {
    'slate_pad_sec': 1.0,                 # episode = task interval +- this, clipped to the video
    'slate_max_extrapolate_sec': 120.0,   # a head clock line is used this far beyond its first / last code seen
}


# clock line fit
NEXT_CODE_PERIODS = 1.5     # next decoded tau within this many nominal periods bounds a code's interval
MIDPOINT_WEIGHT = 0.05      # weight of the distance to the interval midpoint (breaks ties inside the intervals)
LOSS_SCALE_MS = 1.0         # soft_l1 scale of the interval distance
OUTLIER_MS = 10.0           # interval distance (ms) beyond which a decoded frame is an outlier
RATE_SUBSAMPLE = 300        # points of the Theil-Sen initial line when the rate is fitted
MAX_ITERATIONS = 100        # Gauss-Newton iterations of the interval fit
DEFAULT_PERIOD_MS = 50.0    # code period when it cannot be estimated from the data
PERIOD_QUANTILE = 20        # percentile of the tau steps taken as a typical single code period
PERIOD_BAND = (0.5, 1.5)    # tau steps within these multiples of it are single periods (2x: a skipped code)
PERIOD_MIN_STEPS = 3        # single-period steps needed for an estimate
PERIOD_RANGE_MS = (2.0, 500.0)   # plausible code periods


# %% payloads
def _tenths(tau_ms: float) -> str:
    value = int(round(float(tau_ms) * 10))
    assert value >= 0, f"negative tau {tau_ms}"
    return str(value)


def encode_clock(sid: str, station: str, tau_ms: float, unix_ms: int) -> str:
    """
    Clock payload of tau (ms, stored in 0.1 ms) drawn at unix time unix_ms.
    """
    text = f"C/{sid}/{station}/{_tenths(tau_ms)}/{int(unix_ms)}"
    assert parse_payload(text) is not None, f"invalid clock payload {text}"
    return text


def encode_separator(sid: str, station: str, episode: int, task: int,
        tau_start_ms: Optional[float], tau_end_ms: Optional[float], status: str) -> str:
    """
    Separator payload; tau_start_ms / tau_end_ms (ms, stored in 0.1 ms) None: '-'.
    """
    ts = '-' if tau_start_ms is None else _tenths(tau_start_ms)
    te = '-' if tau_end_ms is None else _tenths(tau_end_ms)
    text = f"E/{sid}/{station}/{int(episode)}/{int(task)}/{ts}/{te}/{status}"
    assert parse_payload(text) is not None, f"invalid separator payload {text}"
    return text


def parse_payload(text: str) -> Optional[dict]:
    """
    Clock: {'kind': 'clock', 'sid', 'station', 'tau' (ms), 'unix_ms'};
    separator: {'kind': 'separator', 'sid', 'station', 'episode', 'task',
    'tau_start', 'tau_end' (ms or None), 'status'}.
    None if text is not a valid slate payload: prefix, field count, charset,
    integer fields, status and its N / TS / TE rules (IDLE: N = 0, no TS / TE;
    REC: N >= 1, TS only; DONE / DISCARD: N >= 1, TS <= TE).
    """
    if not isinstance(text, str) or not text or any(ch not in QR_ALPHANUMERIC for ch in text):
        return None
    fields = text.split('/')
    if fields[0] == 'C' and len(fields) == 5:
        _, sid, station, t, u = fields
        if not (SID_RE.match(sid) and STATION_RE.match(station) and INT_RE.match(t) and INT_RE.match(u)):
            return None
        return {'kind': CLOCK, 'sid': sid, 'station': station, 'tau': int(t) / 10.0, 'unix_ms': int(u)}
    if fields[0] == 'E' and len(fields) == 8:
        _, sid, station, n, task, ts, te, status = fields
        if not (SID_RE.match(sid) and STATION_RE.match(station) and INT_RE.match(n) and INT_RE.match(task)):
            return None
        if status not in STATUSES or any(x != '-' and not INT_RE.match(x) for x in (ts, te)):
            return None
        episode = int(n)
        tau_start = None if ts == '-' else int(ts) / 10.0
        tau_end = None if te == '-' else int(te) / 10.0
        if status == 'IDLE':
            valid = episode == 0 and tau_start is None and tau_end is None
        elif status == 'REC':
            valid = episode >= 1 and tau_start is not None and tau_end is None
        else:
            valid = episode >= 1 and tau_start is not None and tau_end is not None and tau_start <= tau_end
        if not valid:
            return None
        return {'kind': SEPARATOR, 'sid': sid, 'station': station, 'episode': episode, 'task': int(task),
            'tau_start': tau_start, 'tau_end': tau_end, 'status': status}
    return None


# %% clock line
def code_intervals(taus_ms: np.ndarray, nominal_period_ms: float) -> Tuple[np.ndarray, np.ndarray]:
    """
    Interval [tau_k, tau_next) (ms) each decoded code was on screen: tau_next
    the next distinct decoded tau if within NEXT_CODE_PERIODS nominal periods,
    else tau_k + nominal period.
    """
    taus_ms = np.asarray(taus_ms, dtype=float)
    distinct = np.unique(taus_ms)
    following = np.append(distinct[1:], np.inf)
    gap = following - distinct
    upper = np.where(gap <= NEXT_CODE_PERIODS * nominal_period_ms, following, distinct + nominal_period_ms)
    return taus_ms, upper[np.searchsorted(distinct, taus_ms)]


def estimate_period_ms(taus_ms: np.ndarray, default: float = DEFAULT_PERIOD_MS) -> float:
    """
    Clock code period (ms) from decoded taus: the steps between consecutive
    distinct taus are multiples of the period (codes never decoded are
    skipped) plus misreads; the PERIOD_QUANTILE percentile of the steps is a
    typical single period, the median of the steps within PERIOD_BAND of it the
    estimate. default with fewer than PERIOD_MIN_STEPS such steps or an
    estimate outside PERIOD_RANGE_MS.
    """
    distinct = np.unique(np.asarray(taus_ms, dtype=float))
    steps = np.diff(distinct)
    steps = steps[steps >= PERIOD_RANGE_MS[0]]
    if len(steps) < PERIOD_MIN_STEPS:
        return float(default)
    typical = float(np.percentile(steps, PERIOD_QUANTILE))
    single = steps[(steps >= PERIOD_BAND[0] * typical) & (steps <= PERIOD_BAND[1] * typical)]
    if len(single) < PERIOD_MIN_STEPS:
        return float(default)
    period = float(np.median(single))
    return period if PERIOD_RANGE_MS[0] <= period <= PERIOD_RANGE_MS[1] else float(default)


def _theil_sen(v: np.ndarray, y: np.ndarray) -> Tuple[float, float]:
    """
    Line y = a + b * v: b the median of pairwise slopes, a the median offset.
    """
    i, j = np.triu_indices(len(v), 1)
    dv = v[j] - v[i]
    ok = dv > 0
    b = float(np.median((y[j][ok] - y[i][ok]) / dv[ok]))
    return float(np.median(y - b * v)), b


def _initial_line(v: np.ndarray, mid_ms: np.ndarray, fit_rate: bool, nominal_period_ms: float) -> Tuple[float, float, np.ndarray]:
    """
    Robust line mid_ms = a + b * v (a in ms, b in ms/s) through the interval
    midpoints: b = 1000 or Theil-Sen on a subsample, refitted with rejection
    beyond 3 robust sigma (at least one nominal period). A slope off by more
    than 0.1 % (no GoPro or browser clock is) falls back to b = 1000.
    """
    b = 1000.0
    if fit_rate:
        pick = np.unique(np.linspace(0, len(v) - 1, min(len(v), RATE_SUBSAMPLE)).round().astype(int))
        _, b_fit = _theil_sen(v[pick], mid_ms[pick])
        b = b_fit if 999.0 < b_fit < 1001.0 else b
    keep = np.ones(len(v), dtype=bool)
    for _ in range(3):
        a = float(np.median(mid_ms[keep] - b * v[keep]))
        residual = mid_ms - (a + b * v)
        sigma = 1.4826 * float(np.median(np.abs(residual[keep])))
        keep = np.abs(residual) <= max(3.0 * sigma, nominal_period_ms)
        if fit_rate and keep.sum() >= 3:
            b_fit = float(np.polyfit(v[keep], mid_ms[keep], 1)[0])
            b = b_fit if 999.0 < b_fit < 1001.0 else b
    a = float(np.median(mid_ms[keep] - b * v[keep]))
    return a, b, keep


def _soft_l1_cost(r: np.ndarray) -> float:
    z = (r / LOSS_SCALE_MS) ** 2
    return float(np.sum(2.0 * (np.sqrt(1.0 + z) - 1.0)))


def _interval_fit(v: np.ndarray, lower: np.ndarray, upper: np.ndarray, a0: float, b0: float,
        fit_rate: bool) -> Tuple[float, float]:
    """
    Line (a ms, b ms/s) minimizing the soft_l1 loss (scale LOSS_SCALE_MS) of
    the distances of a + b * v to the intervals [lower, upper) and of
    MIDPOINT_WEIGHT times the distances to their midpoints: Gauss-Newton with
    iteratively reweighted residuals and step halving (numpy only; equivalent
    to scipy.optimize.least_squares(loss='soft_l1')). b stays b0 unless fit_rate.
    """
    v0 = float(np.mean(v))
    dv = v - v0
    mid = 0.5 * (lower + upper)
    J_one = np.stack([np.ones_like(dv), dv], axis=1)[:, :2 if fit_rate else 1]

    def residuals(x):
        pred = x[0] + (x[1] if fit_rate else b0) * dv
        return pred - np.clip(pred, lower, upper), MIDPOINT_WEIGHT * (pred - mid)

    x = np.array([a0 + b0 * v0, b0] if fit_rate else [a0 + b0 * v0])
    cost = _soft_l1_cost(np.concatenate(residuals(x)))
    for _ in range(MAX_ITERATIONS):
        r_int, r_mid = residuals(x)
        J = np.concatenate([J_one * (r_int != 0)[:, None], MIDPOINT_WEIGHT * J_one])
        r = np.concatenate([r_int, r_mid])
        w = 1.0 / np.sqrt(1.0 + (r / LOSS_SCALE_MS) ** 2)
        H = J.T @ (w[:, None] * J)
        step = -np.linalg.solve(H, J.T @ (w * r))
        for _ in range(30):
            candidate = x + step
            new_cost = _soft_l1_cost(np.concatenate(residuals(candidate)))
            if new_cost <= cost:
                break
            step = 0.5 * step
        else:
            break
        x, decrease, cost = candidate, cost - new_cost, new_cost
        if decrease <= 1e-10 * max(cost, 1.0) and abs(step[0]) < 1e-6:
            break
    b = float(x[1]) if fit_rate else b0
    return float(x[0] - b * v0), b


def fit_clock_line(frames: np.ndarray, times: np.ndarray, taus_ms: np.ndarray, rows: np.ndarray,
        readout: float, nominal_period_ms: Optional[float] = None, min_span_for_rate: float = 60.0) -> Optional[dict]:
    """
    Clock line tau_s = a + b * v' of one video and one slate session from its
    decoded clock codes: frame indices, frame times v (s), decoded tau (ms),
    QR center row / image height (0..1); v' = v + readout * row.
    A frame showing code k puts a + b v' in [tau_k, tau_next) (code_intervals);
    interval regression with a soft_l1 loss after a robust line through the
    interval midpoints. b is fitted when the observations span >=
    min_span_for_rate s, else 1. nominal_period_ms: the slate's code period
    (ms); None: estimated from the decoded taus (estimate_period_ms, robust to
    skipped codes and misreads; DEFAULT_PERIOD_MS with too few codes).
    Returns {'a' (s), 'b', 'residual_ms' (RMS interval distance of the
    inliers), 'n', 'n_inliers', 'n_transitions' (consecutive inlier frames
    showing different codes), 'first', 'last' (v of the first / last inlier, s),
    'rate_fitted', 'period_ms' (code period used)}; None with fewer than 3
    decoded frames.
    """
    frames = np.asarray(frames, dtype=int)
    times = np.asarray(times, dtype=float)
    taus_ms = np.asarray(taus_ms, dtype=float)
    n = len(taus_ms)
    if n < 3:
        return None
    order = np.argsort(times, kind='stable')
    frames, times, taus_ms = frames[order], times[order], taus_ms[order]
    v = times + float(readout) * np.asarray(rows, dtype=float)[order]
    if nominal_period_ms is None:
        nominal_period_ms = estimate_period_ms(taus_ms)
    nominal_period_ms = float(nominal_period_ms)

    fit_rate = bool(v.max() - v.min() >= min_span_for_rate)
    a, b, keep = _initial_line(v, taus_ms + 0.5 * nominal_period_ms, fit_rate, nominal_period_ms)
    fit_rate = fit_rate and bool(v[keep].max() - v[keep].min() >= min_span_for_rate)
    if not fit_rate:
        b = 1000.0
    inlier = keep
    for _ in range(3):
        # intervals from the inliers' codes only: a misread tau must not cut a neighbor's interval
        lower, upper = code_intervals(taus_ms[inlier], nominal_period_ms)
        a, b = _interval_fit(v[inlier], lower, upper, a, b, fit_rate)
        lower, upper = np.full(n, np.nan), np.full(n, np.nan)
        lower[inlier], upper[inlier] = code_intervals(taus_ms[inlier], nominal_period_ms)
        outside = ~inlier
        if outside.any():   # outliers so far: interval to the nominal period
            lower[outside], upper[outside] = taus_ms[outside], taus_ms[outside] + nominal_period_ms
        pred = a + b * v
        distance = np.maximum(lower - pred, 0.0) + np.maximum(pred - upper, 0.0)
        new_inlier = distance <= OUTLIER_MS
        if new_inlier.sum() < 3 or np.array_equal(new_inlier, inlier):
            break
        inlier = new_inlier

    i = np.flatnonzero(inlier)
    consecutive = (frames[i][1:] == frames[i][:-1] + 1) & (taus_ms[i][1:] != taus_ms[i][:-1])
    return {
        'a': a * 1e-3,
        'b': b * 1e-3,
        'residual_ms': float(np.sqrt(np.mean(distance[inlier] ** 2))) if inlier.any() else float('nan'),
        'n': int(n),
        'n_inliers': int(inlier.sum()),
        'n_transitions': int(consecutive.sum()),
        'first': float(times[i].min()) if len(i) else float(times.min()),
        'last': float(times[i].max()) if len(i) else float(times.max()),
        'rate_fitted': fit_rate,
        'period_ms': nominal_period_ms
    }


def video_time(line: dict, tau_ms: float) -> float:
    """
    Video time v' (s) at slate time tau (ms): (tau_s - a) / b.
    """
    return (float(tau_ms) * 1e-3 - line['a']) / line['b']


def slate_time(line: dict, v: float) -> float:
    """
    Slate time tau (ms) at video time v' (s): 1000 * (a + b * v').
    """
    return 1e3 * (line['a'] + line['b'] * float(v))


# %% episodes
EPISODE_KEYS = ('sid', 'station', 'episode', 'task', 'tau_start', 'tau_end', 'status')


def episodes_from_separators(readings: Sequence[dict]) -> Tuple[List[dict], List[dict]]:
    """
    Episodes from parsed separator payloads seen anywhere (any videos / frames,
    duplicates fine; IDLE ignored): one per (sid, episode) whose end was seen,
    status DONE or DISCARD (most final state seen wins: DISCARD > DONE > REC),
    {'sid', 'station', 'episode', 'task', 'tau_start', 'tau_end' (ms), 'status'},
    sorted by SID (order of first appearance in readings) and episode.
    Problems [{'sid', 'episode', 'problem', ...}]: 'unseen_end' (only REC seen;
    with station, task, tau_start), 'missing' (episode numbers absent between the
    lowest and highest seen of a SID), 'conflict' (the same (sid, episode) with
    different task / tau_start / tau_end; with 'values', not in the episodes).
    """
    sid_order = dict()
    groups = dict()
    for r in readings:
        if r.get('kind', SEPARATOR) != SEPARATOR or r['status'] == 'IDLE':
            continue
        sid_order.setdefault(r['sid'], len(sid_order))
        groups.setdefault((r['sid'], r['episode']), list()).append(r)

    episodes, problems = list(), list()
    for sid, episode in sorted(groups, key=lambda k: (sid_order[k[0]], k[1])):
        group = groups[(sid, episode)]
        best = max(group, key=lambda r: STATUS_PRIORITY[r['status']])
        values = sorted({(r['task'], r['tau_start'], r['tau_end']) for r in group}, key=str)
        ended = {(t, ts, te) for t, ts, te in values if te is not None}
        started = {(t, ts) for t, ts, _ in values}
        record = {k: best[k] for k in EPISODE_KEYS}
        if len(ended) > 1 or len(started) > 1:
            problems.append({'sid': sid, 'episode': episode, 'problem': 'conflict', 'station': best['station'],
                'status': best['status'],
                'values': [{'task': t, 'tau_start': ts, 'tau_end': te} for t, ts, te in values]})
        elif best['status'] == 'REC':
            problems.append({'sid': sid, 'episode': episode, 'problem': 'unseen_end', 'station': best['station'],
                'task': best['task'], 'tau_start': best['tau_start']})
        else:
            episodes.append(record)

    for sid in sorted(sid_order, key=sid_order.get):
        seen = sorted(e for s, e in groups if s == sid)
        for episode in sorted(set(range(seen[0], seen[-1] + 1)) - set(seen)):
            problems.append({'sid': sid, 'episode': episode, 'problem': 'missing'})
    problems.sort(key=lambda p: (sid_order[p['sid']], p['episode']))
    return episodes, problems
