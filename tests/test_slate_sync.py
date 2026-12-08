"""
Sync without audio from the QR slate clock (umi.tag_tracking.slate_sync, 00q_decode_slate.py,
umi.tag_tracking.session.get_session_videos): video start offsets from clock lines and slate
epochs, GoPro chapters inheriting the start forward / backward, a gap too large -> no offset,
sync_offsets.json preferred over audio_sync_offsets.json (and the source printed), a recording
with a video that never saw the clock left out whole. No ExifTool / video files: the inventory
(list_session_videos) is monkeypatched.

python tests/test_slate_sync.py
"""
import sys
import os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts_tag_tracking'))

import contextlib
import importlib
import io
import json
import pathlib
import tempfile
from fractions import Fraction
import numpy as np
from umi.tag_tracking import session as session_module
from umi.tag_tracking.slate import encode_clock
from umi.tag_tracking.slate_sync import clock_epoch, session_epochs, slate_sync_offsets

FPS = Fraction(60000, 1001)
EPOCH_MS = 1765190000000.0      # unix ms of tau = 0 (page load)


def inventory_video(name, serial, timecode_start, n_frames, fps=FPS):
    return {'name': name, 'dir': pathlib.Path('/nonexistent', name), 'camera_serial': serial, 'fps': fps,
        'n_frames': n_frames, 'timecode_start': timecode_start, 'timecode_end': timecode_start + float(n_frames / fps)}


def line(a, n_inliers=100, residual_ms=0.5, b=1.0):
    return {'a': a, 'b': b, 'residual_ms': residual_ms, 'n': n_inliers, 'n_inliers': n_inliers}


def test_clock_epoch():
    taus = np.arange(0, 5000, 50.0)
    jitter = np.tile([0.0, 1.0, 2.0, 1.0], len(taus) // 4)
    epoch, spread = clock_epoch(taus, EPOCH_MS + taus + jitter)
    assert abs(epoch - (EPOCH_MS + 1.0)) < 1e-6 and spread == 0.5, (epoch, spread)
    assert clock_epoch([], []) == (None, None)
    epochs = session_epochs({'x': {'clock': {'AAAAAA': {'epoch_ms': EPOCH_MS}}},
        'y': {'clock': {'AAAAAA': {'epoch_ms': EPOCH_MS + 2}}}, 'z': {'clock': {'AAAAAA': {'epoch_ms': EPOCH_MS + 3}}}})
    assert epochs['AAAAAA']['epoch_ms'] == EPOCH_MS + 2 and epochs['AAAAAA']['spread_ms'] == 2 and epochs['AAAAAA']['n_videos'] == 3


def test_offsets_from_lines():
    # true unix starts 1000.0 (head), 1003.25 (right), 1002.5 (left); camera timecodes off by +0.3 / -0.2 / +0.05 s
    starts = {'head': 1765190100.0, 'right': 1765190103.25, 'left': 1765190102.5}
    tc_error = {'head': 0.3, 'right': -0.2, 'left': 0.05}
    inventory = [inventory_video(n, n.upper(), starts[n] + tc_error[n], 6000) for n in starts]
    # a = tau (s) at v' = 0 = start - epoch; right also saw a second SID (page reloaded) with its own epoch
    epoch2 = EPOCH_MS + 60000.0
    slate_videos = {n: {'clock': {'AAAAAA': {'epoch_ms': EPOCH_MS + (0.4 if n == 'left' else 0.0),
        'line': line(starts[n] - EPOCH_MS / 1e3, residual_ms=0.2 if n == 'head' else 1.0)}}} for n in starts}
    slate_videos['right']['clock']['BBBBBB'] = {'epoch_ms': epoch2, 'line': line(starts['right'] - epoch2 / 1e3 + 0.002, 50)}
    sync = slate_sync_offsets(inventory, slate_videos)
    assert sync['source'] == 'slate' and sync['never_saw_clock'] == [] and sync['disagreements'] == []
    assert sync['epochs']['AAAAAA']['epoch_ms'] == EPOCH_MS    # median over the 3 videos
    v = sync['videos']
    session_start = {n: inventory[i]['timecode_start'] + v[n]['offset_sec'] for i, n in enumerate(starts)}
    for n in starts:
        assert v[n]['source'] == 'line' and v[n]['sid'] == 'AAAAAA' and v[n]['rate'] == 1.0
        assert abs((session_start[n] - session_start['head']) - (starts[n] - starts['head'])) < 1e-5, n
        assert abs(v[n]['slate_start_unix'] - starts[n]) < 1e-5
    # offsets near 0: the common shift is the median of (slate start - timecode start)
    assert abs(sync['clock_shift_sec'] - (-0.05)) < 1e-5, sync['clock_shift_sec']
    assert abs(v['head']['offset_sec'] - (-0.3 + 0.05)) < 1e-5, v['head']['offset_sec']
    assert abs(v['right']['sid_disagreement_ms'] - 2.0) < 1e-3
    # a 7 ms disagreement between SIDs is reported
    slate_videos['right']['clock']['BBBBBB']['line']['a'] += 0.005
    sync = slate_sync_offsets(inventory, slate_videos)
    assert [d['name'] for d in sync['disagreements']] == ['right']
    assert abs(sync['disagreements'][0]['starts_ms']['BBBBBB'] - 7.0) < 1e-3


def test_chapters():
    # head: 3 chapters of one recording (contiguous timecodes), only the middle one saw the clock;
    # a 4th head file 30 s later (new recording) without a line; a wrist file 1.9 s after the last chapter
    n = 1000
    d = float(n / FPS)
    tc0 = 5000.0
    inventory = [inventory_video('h1', 'H', tc0, n), inventory_video('h2', 'H', tc0 + d + 0.01, n),
        inventory_video('h3', 'H', tc0 + 2 * d + 0.02, n), inventory_video('h4', 'H', tc0 + 3 * d + 30, n),
        inventory_video('w1', 'W', tc0 + 1, 2 * n), inventory_video('w2', 'W', tc0 + 1 + 2 * d + 1.9, n)]
    start_h2 = 1765195000.0
    slate_videos = {'h2': {'clock': {'AAAAAA': {'epoch_ms': EPOCH_MS, 'line': line(start_h2 - EPOCH_MS / 1e3)}}},
        'w1': {'clock': {'AAAAAA': {'epoch_ms': EPOCH_MS, 'line': line(start_h2 - d + 1 - EPOCH_MS / 1e3)}}}}
    sync = slate_sync_offsets(inventory, slate_videos)
    v = sync['videos']
    assert v['h2']['source'] == 'line'
    assert v['h3']['source'] == 'chapter' and v['h3']['chapter_of'] == 'h2'          # forward
    assert v['h1']['source'] == 'chapter' and v['h1']['chapter_of'] == 'h2'          # backward
    assert abs(v['h3']['slate_start_unix'] - (start_h2 + d)) < 1e-6
    assert abs(v['h1']['slate_start_unix'] - (start_h2 - d)) < 1e-6
    assert v['w2']['source'] == 'chapter' and v['w2']['chapter_of'] == 'w1'         # 1.9 s <= 2.0 s
    assert v['h4']['source'] is None and v['h4']['offset_sec'] is None               # 30 s gap: not a chapter
    assert sync['never_saw_clock'] == ['h4']
    # recursive: only h1 has a line -> h2, h3 forward
    slate_videos = {'h1': {'clock': {'AAAAAA': {'epoch_ms': EPOCH_MS, 'line': line(start_h2 - d - EPOCH_MS / 1e3)}}}}
    v = slate_sync_offsets(inventory, slate_videos)['videos']
    assert v['h3']['chapter_of'] == 'h2' and abs(v['h3']['slate_start_unix'] - (start_h2 + d)) < 1e-6
    # gap too large with a smaller chapter_gap_sec: w2 not a chapter
    sync = slate_sync_offsets(inventory, {'w1': slate_videos['h1']}, chapter_gap_sec=1.0)
    assert sync['videos']['w2']['offset_sec'] is None and 'w2' in sync['never_saw_clock']


def test_decode_summary_to_offsets():
    # summarize_scan of synthetic detections (00q) -> epochs and lines -> offsets recover the true starts
    decode = importlib.import_module('00q_decode_slate')
    rng = np.random.default_rng(0)
    starts = {'head': 1765190100.0, 'right': 1765190103.2468}
    tc_error = {'head': 0.3, 'right': -0.2}
    results, inventory = dict(), list()
    for name, start in starts.items():
        n_frames = int(20 * FPS)
        detections = list()
        for j in range(n_frames):
            v = float(j / FPS)
            tau_now = (start + v) * 1e3 - EPOCH_MS
            tau_k = np.floor(tau_now / 50.0) * 50.0
            unix = EPOCH_MS + tau_k + rng.uniform(0, 2)      # Date.now() a little after the rAF timestamp
            detections.append({'frame': j, 'time': v, 'text': encode_clock('AAAAAA', 'S4', tau_k, int(round(unix))),
                'x': 100.0, 'y': 50.0, 'size': 40.0})
        scan = {'fps': float(FPS), 'n_frames': n_frames, 'height': 100, 'n_scanned': n_frames, 'detections': detections}
        results[name] = {'camera_serial': name.upper(), **decode.summarize_scan(scan, 0.0)}
        assert results[name]['clock']['AAAAAA']['epoch_ms'] is not None
        assert results[name]['clock']['AAAAAA']['epoch_spread_ms'] < 1.5
        inventory.append(inventory_video(name, name.upper(), start + tc_error[name], n_frames))
    results = json.loads(json.dumps(results))       # as read back from slate.json
    sync = slate_sync_offsets(inventory, results)
    starts_sync = {x['name']: x['timecode_start'] + sync['videos'][x['name']]['offset_sec'] for x in inventory}
    error_ms = 1e3 * ((starts_sync['right'] - starts_sync['head']) - (starts['right'] - starts['head']))
    assert abs(error_ms) < 3.0, error_ms
    print(f'decode -> offsets: head-to-right start error {error_ms:.2f} ms')
    with contextlib.redirect_stdout(io.StringIO()) as out:
        decode.print_sync_summary(sync)
    assert '2/2 videos synced' in out.getvalue()


def _session(tmp, offsets_files):
    session = pathlib.Path(tmp)
    for file, videos in offsets_files.items():
        json.dump({'source': 'test', 'videos': videos}, session.joinpath(file).open('w'))
    return session


def test_get_session_videos_source():
    inventory = [inventory_video('head3', 'H', 0.0, int(49 * FPS)), inventory_video('right3', 'R', 21.0, int(30 * FPS)),
        inventory_video('head4', 'H', 91.0, int(31 * FPS)), inventory_video('right4', 'R', 93.0, int(33 * FPS))]
    original = session_module.list_session_videos
    session_module.list_session_videos = lambda session: [dict(v) for v in inventory]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # audio only
            session = _session(tmp, {'audio_sync_offsets.json': {v['name']: {'offset_sec': 0.001} for v in inventory}})
            session_module._announced.clear()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                videos = session_module.get_session_videos(session)
                session_module.get_session_videos(session)
            assert out.getvalue().count('sync: audio_sync_offsets.json (audio)') == 1, out.getvalue()
            assert abs(videos[0]['start_timestamp'] - 0.001) < 1e-9

            # slate file present too: preferred; right3 never saw the clock -> recording 3 left out
            slate = {v['name']: {'offset_sec': -0.25} for v in inventory}
            slate['right3']['offset_sec'] = None
            _session(tmp, {'sync_offsets.json': slate})
            session_module._announced.clear()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                videos = session_module.get_session_videos(session)
            text = out.getvalue()
            assert 'sync: sync_offsets.json (slate)' in text and 'audio_sync' not in text, text
            assert 'left out' in text and 'head3' in text and 'right3' in text
            assert [v['name'] for v in videos] == ['head4', 'right4']
            assert abs(videos[0]['start_timestamp'] - (91.0 - 0.25)) < 1e-9
            assert abs(videos[1]['end_timestamp'] - videos[1]['start_timestamp'] - float(int(33 * FPS) / FPS)) < 1e-9
            assert set(videos[0]) == {'name', 'dir', 'camera_serial', 'fps', 'n_frames', 'start_timestamp', 'end_timestamp'}

            # a video missing from the slate offsets: clear error
            del slate['head4']
            _session(tmp, {'sync_offsets.json': slate})
            try:
                session_module.get_session_videos(session)
                assert False, 'expected an AssertionError'
            except AssertionError as e:
                assert 'head4 not in sync_offsets.json' in str(e) and 'decode_slate' in str(e), e
        with tempfile.TemporaryDirectory() as tmp:
            try:
                session_module.get_session_videos(pathlib.Path(tmp))
                assert False, 'expected an AssertionError'
            except AssertionError as e:
                assert 'sync_offsets.json' in str(e) and 'audio_sync_offsets.json' in str(e)
    finally:
        session_module.list_session_videos = original
        session_module._announced.clear()


if __name__ == '__main__':
    test_clock_epoch()
    test_offsets_from_lines()
    test_chapters()
    test_decode_summary_to_offsets()
    test_get_session_videos_source()
    print('all passed')
