"""
Session sync from the QR slate clock, without audio (docs/qr_slate_spec.md,
"Sync without audio"): per video a start time on one clock common to all videos
of the session, written by 00q_decode_slate.py to <session>/sync_offsets.json
and read by umi.tag_tracking.session.get_session_videos in place of
audio_sync_offsets.json.

Each clock code carries tau (ms, slate page clock, per SID) and U (unix ms when
drawn). Per video and SID the slate epoch is median(U - tau); the session epoch
of a SID is the median over the videos. A video's clock line tau_s = a + b * v'
gives the unix time of video time v' = 0 (frame time 0, first row):
(epoch_SID + 1000 a) / 1000. Every video of a SID uses the same epoch, so the
epoch's error cancels between videos of that SID; only videos synced to
different SIDs (a page reload) carry the epoch error (Date.now() jitter, ~1 ms
after the median).

GoPro chapters (a long recording split into files, frame-contiguous on the same
camera clock): a video without a clock line inherits its start from the
previous file of the same camera if that one's timecode end is within
chapter_gap_sec of this one's timecode start (start = previous start + previous
n_frames / fps), or from the next file (start = next start - n_frames / fps),
recursively.
"""
from typing import Dict, List, Optional, Sequence, Tuple
import numpy as np

CHAPTER_GAP_SEC = 2.0       # timecode end of a file to start of the next file of the same camera: a chapter
SID_DISAGREE_MS = 5.0       # a video's lines of different SIDs disagreeing by more than this (after epochs): reported


def clock_epoch(taus_ms: Sequence[float], unix_ms: Sequence[float]) -> Tuple[Optional[float], Optional[float]]:
    """
    (epoch_ms, spread_ms) of decoded clock codes: median(U - tau) and the median absolute
    deviation of U - tau; (None, None) without codes.
    """
    d = np.asarray(unix_ms, dtype=float) - np.asarray(taus_ms, dtype=float)
    if len(d) == 0:
        return None, None
    epoch = float(np.median(d))
    return epoch, float(np.median(np.abs(d - epoch)))


def session_epochs(slate_videos: Dict[str, dict]) -> Dict[str, dict]:
    """
    Per SID: {'epoch_ms': median over the videos' epoch_ms, 'spread_ms': largest deviation of a
    video's epoch from it, 'n_videos'}. slate_videos: slate.json 'videos'.
    """
    per_sid = dict()
    for x in slate_videos.values():
        for sid, c in x.get('clock', dict()).items():
            if c.get('epoch_ms') is not None:
                per_sid.setdefault(sid, list()).append(c['epoch_ms'])
    out = dict()
    for sid, epochs in sorted(per_sid.items()):
        e = float(np.median(epochs))
        out[sid] = {'epoch_ms': e, 'spread_ms': float(np.max(np.abs(np.array(epochs) - e))), 'n_videos': len(epochs)}
    return out


def _chapters(inventory: List[dict], gap_sec: float) -> List[Tuple[dict, dict]]:
    """
    (previous, next) consecutive files of the same camera that are chapters of one recording.
    """
    pairs = list()
    for serial in sorted({v['camera_serial'] for v in inventory}):
        files = sorted([v for v in inventory if v['camera_serial'] == serial], key=lambda v: v['timecode_start'])
        for p, n in zip(files[:-1], files[1:]):
            if abs(n['timecode_start'] - p['timecode_end']) <= gap_sec:
                pairs.append((p, n))
    return pairs


def slate_sync_offsets(inventory: List[dict], slate_videos: Dict[str, dict],
        chapter_gap_sec: float = CHAPTER_GAP_SEC, disagree_ms: float = SID_DISAGREE_MS) -> dict:
    """
    sync_offsets.json content. inventory: umi.tag_tracking.session.list_session_videos
    ('name', 'camera_serial', 'fps', 'n_frames', 'timecode_start', 'timecode_end');
    slate_videos: slate.json 'videos' ({name: {'clock': {sid: {'epoch_ms', 'line'}}}}).
    Returns {'source': 'slate', 'clock_shift_sec', 'chapter_gap_sec', 'epochs': session_epochs,
    'videos': {name: {'camera_serial', 'offset_sec', 'slate_start_unix', 'sid', 'residual_ms', 'rate',
    'source': 'line' | 'chapter' | None, 'chapter_of', 'sid_disagreement_ms'}},
    'never_saw_clock': [names], 'disagreements': [{'name', 'starts_ms'}]}.
    Session clock = unix time - clock_shift_sec, clock_shift_sec the median over the videos with a
    line of (slate start - timecode start): offsets stay near 0 (camera clock errors) as with the
    audio sync; start_timestamp = timecode start + offset_sec = slate start - clock_shift_sec.
    """
    epochs = session_epochs(slate_videos)
    by_name = {v['name']: v for v in inventory}
    entries, starts = dict(), dict()
    disagreements = list()
    for v in inventory:
        entry = {'camera_serial': v['camera_serial'], 'offset_sec': None, 'slate_start_unix': None, 'sid': None,
            'residual_ms': None, 'rate': None, 'source': None, 'chapter_of': None, 'sid_disagreement_ms': None}
        entries[v['name']] = entry
        clock = slate_videos.get(v['name'], dict()).get('clock', dict())
        lines = [(sid, c['line'], (epochs[sid]['epoch_ms'] + 1e3 * c['line']['a']) / 1e3)
            for sid, c in clock.items() if c.get('line') is not None and sid in epochs]
        if not lines:
            continue
        sid, line, start = min(lines, key=lambda x: (-x[1].get('n_inliers', x[1].get('n', 0)), x[1]['residual_ms']))
        entry.update({'slate_start_unix': start, 'sid': sid, 'residual_ms': line['residual_ms'],
            'rate': line['b'], 'source': 'line'})
        starts[v['name']] = start
        if len(lines) > 1:
            spread = 1e3 * (max(x[2] for x in lines) - min(x[2] for x in lines))
            entry['sid_disagreement_ms'] = spread
            if spread > disagree_ms:
                disagreements.append({'name': v['name'],
                    'starts_ms': {s: 1e3 * (t - start) for s, _, t in lines}})

    # chapters: forward from the previous file, backward from the next one, until nothing changes
    pairs = _chapters(inventory, chapter_gap_sec)
    changed = True
    while changed:
        changed = False
        for p, n in pairs:
            if p['name'] in starts and n['name'] not in starts:
                starts[n['name']] = starts[p['name']] + float(p['n_frames'] / p['fps'])
                src = p['name']
            elif n['name'] in starts and p['name'] not in starts:
                starts[p['name']] = starts[n['name']] - float(p['n_frames'] / p['fps'])
                src = n['name']
            else:
                continue
            changed = True
            target = n['name'] if src == p['name'] else p['name']
            origin = entries[src]
            entries[target].update({'slate_start_unix': starts[target], 'sid': origin['sid'],
                'residual_ms': origin['residual_ms'], 'rate': origin['rate'], 'source': 'chapter',
                'chapter_of': src})

    lined = [n for n in starts if entries[n]['source'] == 'line']
    shift = float(np.median([starts[n] - by_name[n]['timecode_start'] for n in lined])) if lined else None
    for name, start in starts.items():
        entries[name]['offset_sec'] = start - shift - by_name[name]['timecode_start']
    return {
        'source': 'slate',
        'clock_shift_sec': shift,
        'chapter_gap_sec': chapter_gap_sec,
        'epochs': epochs,
        'videos': entries,
        'never_saw_clock': sorted(n for n, e in entries.items() if e['source'] is None),
        'disagreements': disagreements,
    }
