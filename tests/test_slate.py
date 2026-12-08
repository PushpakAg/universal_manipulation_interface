# %%
import sys
import os

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
sys.path.append(ROOT_DIR)
sys.path.append(os.path.join(ROOT_DIR, 'tests'))
os.chdir(ROOT_DIR)

# %%
import importlib.util
import tempfile
import time
import numpy as np
from umi.tag_tracking.slate import (CLOCK, SEPARATOR, encode_clock, encode_separator, parse_payload,
    fit_clock_line, estimate_period_ms, video_time, slate_time, episodes_from_separators)
from slate_synth import clock_observations, write_slate_video, SID, STATION


def load_decode_script():
    spec = importlib.util.spec_from_file_location('decode_slate',
        os.path.join(ROOT_DIR, 'scripts_tag_tracking', '00q_decode_slate.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_payloads():
    text = encode_clock('K3F9QZ', 'S4', 12345678.9, 1765190000123)
    assert text == 'C/K3F9QZ/S4/123456789/1765190000123', text
    p = parse_payload(text)
    assert p == {'kind': CLOCK, 'sid': 'K3F9QZ', 'station': 'S4', 'tau': 12345678.9, 'unix_ms': 1765190000123}, p
    assert parse_payload(encode_clock('000000', 'A', 0.04, 0))['tau'] == 0.0     # 0.1 ms units

    cases = [(0, 0, None, None, 'IDLE'), (12, 7, 12340000.0, None, 'REC'), (12, 7, 12340000.0, 12350000.5, 'DONE'),
        (3, 0, 100.0, 100.0, 'DISCARD')]
    for n, task, ts, te, status in cases:
        text = encode_separator('K3F9QZ', 'S4', n, task, ts, te, status)
        p = parse_payload(text)
        assert p == {'kind': SEPARATOR, 'sid': 'K3F9QZ', 'station': 'S4', 'episode': n, 'task': task,
            'tau_start': ts, 'tau_end': te, 'status': status}, (text, p)
    assert encode_separator('K3F9QZ', 'S4', 12, 7, 12340000.0, None, 'REC') == 'E/K3F9QZ/S4/12/7/123400000/-/REC'

    bad = [
        '', 'C/K3F9QZ/S4/123', 'C/K3F9QZ/S4/123/456/7', 'X/K3F9QZ/S4/123/456',
        'C/k3f9qz/S4/123/456',            # lower case
        'C/K3F9Q/S4/123/456',             # SID length
        'C/K3F9QZ/STATION99/123/456',     # station length
        'C/K3F9QZ/S4/-12/456', 'C/K3F9QZ/S4/12.5/456', 'C/K3F9QZ/S4/12/', 'C/K3F9QZ/S4/1 2/456',
        'C/K3F9QZ/S4/123/456\n', 'C/K3F9QZ/S4/123/45_6',
        'E/K3F9QZ/S4/1/7/100/-/IDLE',     # IDLE needs N = 0 and no TS
        'E/K3F9QZ/S4/0/0/-/-/REC',        # REC needs N >= 1, TS
        'E/K3F9QZ/S4/1/7/-/-/REC',
        'E/K3F9QZ/S4/1/7/100/200/REC',    # REC has no TE
        'E/K3F9QZ/S4/1/7/100/-/DONE',     # DONE needs TE
        'E/K3F9QZ/S4/1/7/-/200/DISCARD',
        'E/K3F9QZ/S4/1/7/300/200/DONE',   # TE before TS
        'E/K3F9QZ/S4/1/7/100/200/DONE/',  'E/K3F9QZ/S4/1/7/100/200/STOP', 'E/K3F9QZ/S4/A/7/100/200/DONE',
        'E/K3F9QZ/S4/1/-/100/200/DONE', 'E/K3F9QZ/S4/1/7/100/200',
    ]
    for text in bad:
        assert parse_payload(text) is None, text
    assert parse_payload(None) is None
    print('test_payloads passed')


def test_clock_line():
    """
    a recovered to < 1 ms at 59.94 fps with 30 % dropped decodes and outliers,
    b when the span is >= 60 s. Note 59.94 fps against a 60 Hz screen: the
    transitions sweep all phases of a camera frame in ~17 s, shorter glances
    are only bounded to within a frame.
    """
    worst = dict()
    for duration, b in [(30.0, 1.0), (120.0, 1 + 4e-5), (600.0, 1 - 6e-5)]:
        for seed in range(5):
            o = clock_observations(1234.5678, b, duration, drop=0.3, n_outliers=5, start=3.0, seed=seed)
            line = fit_clock_line(o['frames'], o['times'], o['taus'], o['rows'], o['readout'])
            error_ms = abs(line['a'] - o['a_effective']) * 1e3
            assert error_ms < 1.0, (duration, seed, error_ms)
            v = 0.5 * (o['times'][0] + o['times'][-1])
            assert abs(slate_time(line, v) - 1e3 * (o['a_effective'] + b * v)) < 0.5, (duration, seed)
            assert line['rate_fitted'] == (duration >= 60)
            if line['rate_fitted']:
                assert abs(line['b'] - b) < 1e-5, (duration, seed, line['b'] - b)
            else:
                assert line['b'] == 1.0
            assert line['n'] == len(o['taus']) and line['n'] - 5 <= line['n_inliers'] < line['n'], line
            assert line['n_transitions'] > duration * 5, line
            assert line['residual_ms'] < 0.5, line
            assert abs(line['first'] - o['times'][0]) < 0.1 and abs(line['last'] - o['times'][-1]) < 0.1
            worst[duration] = max(worst.get(duration, 0.0), error_ms)
    # no rolling shutter correction given: a off by readout * row
    o = clock_observations(1234.5678, 1.0, 30.0, row=0.5, row_noise=0.0, seed=1)
    line = fit_clock_line(o['frames'], o['times'], o['taus'], o['rows'], 0.0)
    assert abs((line['a'] - o['a_effective']) - o['readout'] * 0.5) < 1e-3, line
    assert fit_clock_line(o['frames'][:2], o['times'][:2], o['taus'][:2], o['rows'][:2], 0.011) is None
    print('test_clock_line passed, worst |a error| (ms) by span (s):',
        ', '.join(f"{d:.0f}: {e:.3f}" for d, e in worst.items()))


def test_short_glance():
    """
    Codes changing only at screen refreshes (as on the slate page), a short
    glance of 2-3 s at the clock (59.94 fps camera, 30 % of frames not
    decoded): a 144 Hz screen with K = 7 (the page's automatic K) sweeps the
    camera frame in ~1 s and gives a to ~1 ms; a 60 Hz screen with K = 3
    needs ~16 s (errors only printed).
    """
    def errors(refresh_hz, k, duration, seeds=range(20)):
        out = list()
        for seed in seeds:
            o = clock_observations(1234.5678, 1.0, duration, drop=0.3, n_outliers=2, start=3.0 + 0.37 * seed,
                seed=seed, refresh_hz=refresh_hz, k=k)
            line = fit_clock_line(o['frames'], o['times'], o['taus'], o['rows'], o['readout'])
            assert abs(line['period_ms'] - o['period_ms']) < 0.2, (refresh_hz, k, line['period_ms'])
            out.append(abs(line['a'] - o['a_effective']) * 1e3)
        return np.array(out)

    summary = list()
    for refresh_hz, k in [(144.0, 7), (60.0, 3)]:
        for duration in (2.0, 3.0):
            e = errors(refresh_hz, k, duration)
            summary.append(f"{refresh_hz:.0f} Hz K={k} {duration:.0f}s: median {np.median(e):.2f} max {e.max():.2f}")
            if refresh_hz == 144.0:
                assert np.median(e) < 0.6 and e.max() < (1.2 if duration >= 3 else 1.6), (duration, e)
    print('test_short_glance passed, |a error| (ms) over 20 glances:', '; '.join(summary))


def test_period_estimate():
    """
    Code period from the decoded taus: robust to skipped codes (whole codes
    never decoded), misreads and the 0.1 ms quantization; 50 ms with too few codes.
    """
    rng = np.random.default_rng(3)
    for refresh_hz, k in [(144.0, 7), (165.0, 7), (60.0, 3), (75.0, 4), (240.0, 13)]:
        o = clock_observations(1234.5678, 1.0, 10.0, drop=0.3, n_outliers=5, seed=1, refresh_hz=refresh_hz, k=k)
        codes = np.unique(o['taus'])
        skipped = rng.choice(codes, size=int(0.4 * len(codes)), replace=False)     # 40 % of the codes never decoded
        keep = ~np.isin(o['taus'], skipped)
        period = estimate_period_ms(o['taus'][keep])
        assert abs(period - o['period_ms']) < 0.15, (refresh_hz, k, period, o['period_ms'])
        line = fit_clock_line(o['frames'][keep], o['times'][keep], o['taus'][keep], o['rows'][keep], o['readout'])
        assert line['period_ms'] == period, (refresh_hz, line)
        if refresh_hz != 60.0:      # 10 s at 60 Hz does not sweep the camera frame (test_short_glance)
            assert abs(line['a'] - o['a_effective']) * 1e3 < 1.0, (refresh_hz, line)
    # default slate (no refresh model, 50 ms with jitter)
    o = clock_observations(1234.5678, 1.0, 10.0, seed=2)
    assert abs(estimate_period_ms(o['taus']) - 50.0) < 0.5
    # only every 2nd / 3rd code decoded: steps are 2x / 3x the period, nothing shorter
    taus = 1000.0 + 48.6 * np.arange(0, 300, 2)
    assert abs(estimate_period_ms(taus) - 97.2) < 0.2     # (cannot know codes were skipped)
    taus = 1000.0 + 48.6 * np.concatenate([np.arange(0, 100, 2), np.arange(100, 130)])
    assert abs(estimate_period_ms(taus) - 48.6) < 0.1
    # too few codes, explicit period
    assert estimate_period_ms([10.0, 60.0, 110.0]) == 50.0 and estimate_period_ms([]) == 50.0
    assert estimate_period_ms([10.0, 60.0, 110.0], default=40.0) == 40.0
    o = clock_observations(1234.5678, 1.0, 5.0, seed=4, refresh_hz=144.0, k=7)
    assert fit_clock_line(o['frames'], o['times'], o['taus'], o['rows'], o['readout'], 50.0)['period_ms'] == 50.0
    print('test_period_estimate passed')


def test_inverse():
    line = {'a': 1234.5678, 'b': 1 + 5e-5}
    for v in [0.0, 12.345, 3600.0]:
        tau = slate_time(line, v)
        assert abs(video_time(line, tau) - v) < 1e-9, v
    assert abs(slate_time(line, 10.0) - 1e3 * (1234.5678 + (1 + 5e-5) * 10.0)) < 1e-6
    # head to wrist: v_wrist' = (a_head + b_head v_head' - a_wrist) / b_wrist
    wrist = {'a': 1200.0, 'b': 1 - 3e-5}
    v_head = 42.0
    v_wrist = video_time(wrist, slate_time(line, v_head))
    assert abs(v_wrist - (line['a'] + line['b'] * v_head - wrist['a']) / wrist['b']) < 1e-9
    print('test_inverse passed')


def sep(sid, n, status, ts=None, te=None, task=7):
    return parse_payload(encode_separator(sid, STATION, n, task, ts, te, status))


def test_episodes():
    readings = [
        sep('BBBBBB', 0, 'IDLE'),
        sep('BBBBBB', 1, 'REC', 1000.0), sep('BBBBBB', 1, 'REC', 1000.0),
        sep('BBBBBB', 1, 'DONE', 1000.0, 2000.0), sep('BBBBBB', 1, 'DONE', 1000.0, 2000.0),
        sep('BBBBBB', 2, 'DONE', 3000.0, 4000.0), sep('BBBBBB', 2, 'DISCARD', 3000.0, 4000.0),   # D after DONE
        sep('BBBBBB', 2, 'DONE', 3000.0, 4000.0),
        sep('BBBBBB', 3, 'REC', 5000.0), sep('BBBBBB', 3, 'DISCARD', 5000.0, 5100.0),           # Esc while REC
        sep('BBBBBB', 4, 'REC', 6000.0),                                                         # end never seen
        sep('BBBBBB', 7, 'DONE', 9000.0, 9500.0),                                                # 5, 6 missing
        sep('BBBBBB', 8, 'DONE', 10000.0, 10500.0), sep('BBBBBB', 8, 'DONE', 10000.0, 10600.0),  # conflict
        sep('AAAAAA', 2, 'DONE', 50.0, 80.0, task=3), sep('AAAAAA', 1, 'DONE', 10.0, 20.0, task=3),
    ]
    episodes, problems = episodes_from_separators(readings)
    keys = [(e['sid'], e['episode'], e['status']) for e in episodes]
    assert keys == [('BBBBBB', 1, 'DONE'), ('BBBBBB', 2, 'DISCARD'), ('BBBBBB', 3, 'DISCARD'), ('BBBBBB', 7, 'DONE'),
        ('AAAAAA', 1, 'DONE'), ('AAAAAA', 2, 'DONE')], keys
    assert episodes[0] == {'sid': 'BBBBBB', 'station': STATION, 'episode': 1, 'task': 7, 'tau_start': 1000.0,
        'tau_end': 2000.0, 'status': 'DONE'}, episodes[0]
    assert episodes[2]['tau_end'] == 5100.0 and episodes[4]['task'] == 3
    summary = [(p['sid'], p['episode'], p['problem']) for p in problems]
    assert summary == [('BBBBBB', 4, 'unseen_end'), ('BBBBBB', 5, 'missing'), ('BBBBBB', 6, 'missing'),
        ('BBBBBB', 8, 'conflict')], summary
    assert problems[0]['tau_start'] == 6000.0 and problems[0]['task'] == 7
    assert len(problems[3]['values']) == 2
    assert episodes_from_separators([]) == ([], [])
    assert episodes_from_separators([sep('BBBBBB', 0, 'IDLE')]) == ([], [])
    print('test_episodes passed')


def test_decode_video():
    """
    Synthetic mp4 (59.94 fps, 8 s, slate visible 1.2-7.0 s): coarse + dense scan
    finds every visible frame, the clock line, the separator sequence and the episodes.
    """
    decode_slate = load_decode_script()
    a = 1234.5678
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'slate.mp4')
        truth = write_slate_video(path, a)
        t0 = time.time()
        scan = decode_slate.scan_video(path, coarse_sec=0.5, coarse_scale=0.5, dense_sec=2.0)
        seconds = time.time() - t0
    result = decode_slate.summarize_scan(scan, truth['readout'])
    assert scan['n_frames'] == truth['n_frames'] and result['height'] == 540
    assert abs(result['fps'] - 60000 / 1001) < 1e-6
    visible = [i for i in range(truth['n_frames']) if 1.2 <= i / truth['fps'] < 7.0]
    clock = result['clock'][SID]
    assert clock['station'] == STATION
    assert result['scan']['n_clock'] >= 0.95 * len(visible), result['scan']
    assert set(clock['frames']) <= set(visible)
    times = np.array(clock['times'])
    assert np.allclose(times, np.array(clock['frames']) / truth['fps'], atol=1e-6)
    assert np.allclose(clock['rows'], truth['row'], atol=0.01)
    line = clock['line']
    error_ms = (line['a'] - a) * 1e3
    assert abs(error_ms) < 3.0, line          # 5.8 s at 59.94 fps against 60 Hz codes: not all phases swept
    assert line['b'] == 1.0 and not line['rate_fitted'] and line['n_inliers'] == line['n']

    texts = [s['text'] for s in result['separators']]
    assert texts == [s[1] for s in truth['states']], texts
    episodes, problems = episodes_from_separators(result['separators'])
    assert problems == [], problems
    assert [(e['episode'], e['status']) for e in episodes] == [(1, 'DONE'), (2, 'DISCARD')], episodes
    t1, t2, t3, t4 = truth['marks_ms']
    assert (episodes[0]['tau_start'], episodes[0]['tau_end'], episodes[1]['tau_start'], episodes[1]['tau_end']) == (t1, t2, t3, t4)
    # episode bounds back in the video (head frame time = v')
    v_start = video_time(line, t1)
    assert abs(v_start - (t1 * 1e-3 - a)) < 0.005, v_start
    print(f"test_decode_video passed: a error {error_ms:+.2f} ms, {line['n_transitions']} transitions, "
        f"{result['scan']['n_scanned']} of {scan['n_frames']} frames scanned, "
        f"{scan['n_decoded_frames'] / seconds:.0f} decoded frames/s ({seconds:.1f}s)")


if __name__ == '__main__':
    test_payloads()
    test_clock_line()
    test_short_glance()
    test_period_estimate()
    test_inverse()
    test_episodes()
    test_decode_video()
