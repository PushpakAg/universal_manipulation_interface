"""
umi/tag_tracking/episodes.py segment_slate (episodes.boundary: slate, docs/qr_slate_spec.md):
a synthetic tag_tracking/slate.json (two head videos, one wrist video, two slate sessions with a
page reload in the second head video) -> per head video the episodes with their task interval
(exact from the clock lines), padding clipped to the video, rejected discard / unseen_end /
no_slate_line / spans_videos, unplaced missing / conflict / no_slate_line; the entries have the
keys the episodes.json consumers read.

python tests/test_segment_slate.py
"""
# %%
import sys
import os

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
sys.path.append(ROOT_DIR)
os.chdir(ROOT_DIR)

# %%
import json
import numpy as np
from umi.tag_tracking.slate import encode_separator, parse_payload
from umi.tag_tracking.episodes import segment_slate, frame_labels
from umi.tag_tracking.windows import episode_windows

S1, S2 = 'AAAAA1', 'BBBBB2'          # second: the slate page reloaded (new SID, tau from 0 again)
HEAD_A, HEAD_B, HEAD_C = 'demo_HEAD_2026.12.01_10.00.00.000000', 'demo_HEAD_2026.12.01_10.15.00.000000', \
    'demo_HEAD_2026.12.01_10.40.00.000000'
WRIST = 'demo_WRIST_2026.12.01_10.00.00.000000'
DURATION = 600.0
# clock lines tau_s = a + b * v; first / last: v of the first / last code seen
LINE_A1 = {'a': 100.0, 'b': 1.0, 'first': 5.0, 'last': 590.0, 'residual_ms': 2.0}
LINE_B1 = {'a': 1000.0, 'b': 1.0001, 'first': 0.5, 'last': 100.0, 'residual_ms': 3.0}
LINE_B2 = {'a': -110.0, 'b': 1.0, 'first': 120.0, 'last': 350.0, 'residual_ms': 4.0}


def separator(sid, n, task, ts, te, status, frame=0):
    """
    A slate.json separator entry (taus in s).
    """
    text = encode_separator(sid, 'S4', n, task, None if ts is None else ts * 1e3, None if te is None else te * 1e3, status)
    return {'text': text, 'first_frame': frame, 'last_frame': frame + 10, 'first_time': frame / 60, 'last_time': (frame + 10) / 60,
        'n_frames': 11, **parse_payload(text)}


def clock(line):
    return {'station': 'S4', 'frames': [], 'times': [], 'taus': [], 'rows': [], 'line': {**line, 'n': 100,
        'n_inliers': 100, 'n_transitions': 50, 'rate_fitted': line['b'] != 1.0}}


def video(lines, separators):
    return {'camera_serial': 'X', 'fps': 59.94, 'n_frames': 35964, 'height': 2028, 'readout': 0.0,
        'scan': {'n_scanned': 0, 'n_clock': 0, 'n_separator': len(separators)},
        'clock': {sid: clock(line) for sid, line in lines.items()}, 'separators': separators}


def make_slate():
    head_a = [
        separator(S1, 0, 3, None, None, 'IDLE'),
        separator(S1, 1, 3, 100.5, None, 'REC'),
        separator(S1, 1, 3, 100.5, 120.0, 'DONE'),           # start 0.5 s into head A: padding clipped at 0
        separator(S1, 2, 7, 130.0, 170.0, 'DONE'),
        separator(S1, 3, 7, 200.0, 210.0, 'DONE'),
        separator(S1, 3, 7, 200.0, 210.0, 'DISCARD'),        # D pressed after the end: discarded
        # episode 4 never seen (missing)
        separator(S1, 5, 7, 690.0, None, 'REC'),             # ends in head B: spans_videos
    ]
    head_b = [
        separator(S1, 5, 7, 690.0, 1005.0, 'DONE'),
        separator(S1, 6, 8, 1010.0, 1050.0, 'DONE'),         # head B, clock line with a rate
        separator(S1, 7, 8, 1080.0, None, 'REC'),            # page reloaded while recording: unseen_end
        separator(S2, 0, 0, None, None, 'IDLE'),
        separator(S2, 1, 2, 20.0, 60.0, 'DONE'),
        separator(S2, 3, 2, 380.0, 400.0, 'DONE'),           # beyond the extrapolation: no_slate_line
        separator(S2, 4, 2, 420.0, 430.0, 'DONE'),
        separator(S2, 4, 2, 420.0, 431.0, 'DONE'),           # conflict
    ]
    wrist = [
        separator(S1, 2, 7, 130.0, None, 'REC'),
        separator(S1, 2, 7, 130.0, 170.0, 'DONE'),           # duplicate of head A's
        separator(S2, 2, 2, 300.0, 350.0, 'DONE'),           # seen by the wrist camera only
    ]
    return {'parameters': {}, 'videos': {
        HEAD_A: video({S1: LINE_A1}, head_a),
        HEAD_B: video({S1: LINE_B1, S2: LINE_B2}, head_b),
        WRIST: video({S1: {'a': 100.2, 'b': 1.0, 'first': 1.0, 'last': 595.0, 'residual_ms': 2.0}}, wrist),
    }}


def v(line, tau_s):
    return (tau_s - line['a']) / line['b']


def close(x, y, tol=1e-6):
    return abs(x - y) <= tol


def test_segment_slate():
    slate = json.loads(json.dumps(make_slate()))         # as read from slate.json
    durations = {HEAD_A: DURATION, HEAD_B: DURATION, HEAD_C: DURATION}
    out = segment_slate(slate, durations, {'slate_pad_sec': 1.0, 'slate_max_extrapolate_sec': 120.0})
    videos = out['videos']
    assert set(videos) == set(durations), videos.keys()     # the wrist video is no head video
    a, b, c = videos[HEAD_A], videos[HEAD_B], videos[HEAD_C]

    # head A: episodes 1 and 2
    assert [(e['slate_sid'], e['episode_id'], e['task_id']) for e in a['episodes']] == [(S1, 1, 3), (S1, 2, 7)], a['episodes']
    e1, e2 = a['episodes']
    assert close(e1['task_start'], 0.5) and close(e1['task_end'], 20.0), e1
    assert e1['start'] == 0.0 and close(e1['end'], 21.0), e1                     # padding clipped at the video start
    assert close(e2['task_start'], 30.0) and close(e2['task_end'], 70.0) and close(e2['start'], 29.0) \
        and close(e2['end'], 71.0), e2
    assert e2['active_start'] == e2['task_start'] and e2['active_end'] == e2['task_end']
    assert e2['n_bangs'] == 0 and e2['audio_clock'] == {} and e2['slate_residual_ms'] == 2.0
    assert close(e1['task_removed'][0], 0.5) and close(e1['task_removed'][1], 1.0), e1
    # head A rejected: discard (episode 3), the part of episode 5 in head A (spans_videos)
    assert [(r['status'], r['episode_id']) for r in a['rejected']] == [('discard', 3), ('spans_videos', 5)], a['rejected']
    assert close(a['rejected'][0]['active_start'], 100.0) and close(a['rejected'][0]['active_end'], 110.0)
    assert close(a['rejected'][1]['active_start'], 590.0) and a['rejected'][1]['active_end'] == DURATION

    # head B: S1 episode 6 (line with a rate: exact inverse), S2 episodes 1 and 2 (2 from the wrist video
    # only, 110 s beyond its head clock line's last code: within slate_max_extrapolate_sec)
    assert [(e['slate_sid'], e['episode_id']) for e in b['episodes']] == [(S1, 6), (S2, 1), (S2, 2)], b['episodes']
    e6, f1, f2 = b['episodes']
    assert close(e6['task_start'], v(LINE_B1, 1010.0), 1e-9) and close(e6['task_end'], v(LINE_B1, 1050.0), 1e-9), e6
    assert e6['task_start'] != 10.0                                              # the rate is used
    assert close(f1['task_start'], 130.0) and close(f1['task_end'], 170.0) and f1['slate_residual_ms'] == 4.0, f1
    assert close(f2['task_start'], 410.0) and close(f2['task_end'], 460.0) and close(f2['end'], 461.0), f2
    rejected_b = sorted((r['status'], r['slate_sid'], r['episode_id']) for r in b['rejected'])
    assert rejected_b == [('spans_videos', S1, 5), ('unseen_end', S1, 7)], b['rejected']
    spans = [r for r in b['rejected'] if r['status'] == 'spans_videos'][0]
    assert spans['active_start'] == 0.0 and close(spans['active_end'], v(LINE_B1, 1005.0), 1e-9), spans
    unseen = [r for r in b['rejected'] if r['status'] == 'unseen_end'][0]
    assert close(unseen['active_start'], v(LINE_B1, 1080.0), 1e-9) and unseen['active_end'] == 100.0, unseen

    # not in any head video: S1 episode 4 (missing), S2 episode 3 (beyond the extrapolation), S2 episode 4 (conflict)
    unplaced = sorted((u['slate_sid'], u['episode_id'], u['status']) for u in out['unplaced'])
    assert unplaced == [(S1, 4, 'missing'), (S2, 3, 'no_slate_line'), (S2, 4, 'conflict')], out['unplaced']

    # head C (not in slate.json): an empty entry
    assert c['episodes'] == [] and c['rejected'] == [] and c['slate_lines'] == {}

    # the keys the consumers read (03, 03s, 04, 06, 08, 10, 11, 12, 13, render_episodes, check_frame_table)
    for x in (a, b, c):
        for key in ('episodes', 'rejected', 'idle', 'bangs', 'audio_clock'):
            assert key in x, key
        assert x['idle'] == [] and x['bangs'] == []
        for e in x['episodes']:
            assert e['start'] <= e['task_start'] < e['task_end'] <= e['end'] and 0.0 <= e['start'] and e['end'] <= DURATION
            for key in ('start', 'end', 'active_start', 'active_end', 'task_start', 'task_end', 'task_boundary',
                    'task_removed', 'task_review', 'n_bangs', 'audio_clock', 'episode_id', 'task_id', 'slate_sid',
                    'slate_residual_ms'):
                assert key in e, key
        for r in x['rejected']:
            for key in ('active_start', 'active_end', 'status', 'n_bangs'):
                assert key in r, key
    json.dumps(out)                                     # serializable
    times = np.arange(0.0, DURATION, 0.5)
    labels = frame_labels(times, a)
    assert labels[int(10 / 0.5)] == 'EPISODE 1' and labels[int(105 / 0.5)] == 'REJECTED (discard)', labels[:5]
    assert episode_windows(times, b['episodes'], 0.5)[0][0] == int(np.searchsorted(times, e6['start'] - 0.5))


def test_extrapolation_limit():
    # the same slate, a shorter extrapolation limit: head B's S2 episode 2 (ends 110 s beyond the line) is no longer placed
    out = segment_slate(make_slate(), {HEAD_A: DURATION, HEAD_B: DURATION}, {'slate_max_extrapolate_sec': 100.0})
    b = out['videos'][HEAD_B]
    assert [(e['slate_sid'], e['episode_id']) for e in b['episodes']] == [(S1, 6), (S2, 1)], b['episodes']
    # its start is covered: rejected there, to the end of the video
    r = [r for r in b['rejected'] if r['status'] == 'no_slate_line']
    assert len(r) == 1 and r[0]['episode_id'] == 2 and close(r[0]['active_start'], 410.0) and r[0]['active_end'] == DURATION, r
    # default padding (slate_pad_sec 1.0)
    assert close(b['episodes'][1]['start'], 129.0) and close(b['episodes'][1]['end'], 171.0)


if __name__ == '__main__':
    test_segment_slate()
    test_extrapolation_limit()
    print('all passed')
