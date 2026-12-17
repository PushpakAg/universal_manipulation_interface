"""
Quick check of the QR slate on loose camera files (no session, no config):
decodes the clock and separator QR codes in each video (the scan of
scripts_tag_tracking/00q_decode_slate.py), fits each video's clock line, and
prints per video what it saw, the start time offsets between the videos (same
slate session SID) and the episodes with their times in every video.

python tools/slate/check_videos.py head/GX010123.MP4 left/GX010456.MP4 right/GX010789.MP4
python tools/slate/check_videos.py *.MP4 --readout_ms 8.0 --json slate_check.json
python tools/slate/check_videos.py head/*.MP4 -j 16       # videos scanned in parallel (default: all cores)

--readout_ms: rolling shutter readout (GoPro SensorReadoutTime); default read
with ExifTool when available, else 0 (sub-ms offsets then carry readout * QR row).
"""
import sys
import os
import concurrent.futures
import importlib.util
import json
import multiprocessing
import pathlib

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(ROOT_DIR)

import click
import numpy as np
from umi.tag_tracking.slate import episodes_from_separators, video_time


def load_decoder():
    spec = importlib.util.spec_from_file_location(
        'decode_slate', os.path.join(ROOT_DIR, 'scripts_tag_tracking', '00q_decode_slate.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def readout_seconds(path: str, readout_ms):
    if readout_ms is not None:
        return readout_ms * 1e-3, 'given'
    try:
        from umi.common.exiftool_util import ExifTool
        with ExifTool() as et:
            meta = list(et.get_metadata(path))[0]
        value = meta.get('QuickTime:SensorReadoutTime')
        if value not in (None, ''):
            return float(value) * 1e-3, 'SensorReadoutTime'
    except Exception:
        pass
    return 0.0, 'unknown (0)'


def mmss(t: float) -> str:
    return f"{int(t // 60):02d}:{t % 60:06.3f}"


def scan_one(path: str, readout_ms, coarse_sec: float):
    """
    One video's slate codes (00q_decode_slate.scan_video) and their summary; in a worker process.
    A video that cannot be read returns its error as text (PyAV errors do not survive the trip
    back from a worker process), so the others are still checked.
    """
    try:
        dq = load_decoder()
        readout, readout_source = readout_seconds(path, readout_ms)
        scan = dq.scan_video(path, coarse_sec=coarse_sec)
        return scan, dq.summarize_scan(scan, readout), readout, readout_source
    except Exception as e:
        return f"{type(e).__name__}: {e}"


@click.command()
@click.argument('videos', nargs=-1, required=True)
@click.option('--readout_ms', type=float, default=None, help='Rolling shutter readout (ms), default from metadata or 0')
@click.option('--coarse_sec', type=float, default=0.5, help='Coarse pass: one frame scanned every this many s')
@click.option('--json', 'json_path', default=None, help='Write the per video results to this json')
@click.option('-j', '--jobs', type=int, default=None, help='Videos scanned in parallel, default all cores')
def main(videos, readout_ms, coarse_sec, json_path, jobs):
    # absolute paths first: loading the decoder (00q_decode_slate.py) changes into the repository folder
    videos = [os.path.abspath(os.path.expanduser(v)) for v in videos]
    if json_path:
        json_path = os.path.abspath(os.path.expanduser(json_path))
    dq = load_decoder()
    results = dict()
    jobs = max(1, min(jobs or multiprocessing.cpu_count(), len(videos)))
    print(f"scanning {len(videos)} videos, {jobs} at a time", flush=True)
    with concurrent.futures.ProcessPoolExecutor(max_workers=jobs, mp_context=multiprocessing.get_context('spawn')) as pool:
        futures = [pool.submit(scan_one, path, readout_ms, coarse_sec) for path in videos]
        scanned = [f.result() for f in futures]          # printed in the order given
    failed = dict()
    for path, out in zip(videos, scanned):
        if isinstance(out, str):
            failed[path] = out
            print(f"\n== {path}\n   NOT READ: {out}")
            continue
        scan, r, readout, readout_source = out
        name = pathlib.Path(path).name
        results[path] = r
        print(f"\n== {path}  ({scan['fps']:.3f} fps, {scan['n_frames']} frames, "
              f"{scan['n_frames'] / scan['fps']:.1f} s, scanned {scan['n_scanned']} frames in {scan['seconds']:.0f} s, "
              f"readout {readout * 1e3:.2f} ms {readout_source})")
        if not r['clock']:
            print("   clock QR: never decoded")
        for sid, c in r['clock'].items():
            line = c['line']
            t = np.array(c['times'])
            seen = f"{len(t)} frames, {mmss(t.min())}-{mmss(t.max())}"
            if line is None:
                print(f"   clock SID {sid} station {c['station']}: {seen}, no line (too few codes)")
                continue
            print(f"   clock SID {sid} station {c['station']}: {seen}; line a {line['a']:.6f} s, b {line['b']:.8f}"
                  f"{' (fitted)' if line['rate_fitted'] else ' (fixed 1)'}, residual {line['residual_ms']:.2f} ms, "
                  f"{line['n_inliers']}/{line['n']} inliers, {line['n_transitions']} transitions, "
                  f"code period {line.get('period_ms', float('nan')):.2f} ms")
        for s in r['separators']:
            print(f"   separator {mmss(s['first_time'])}-{mmss(s['last_time'])} ({s['n_frames']} frames): {s['text']}")

    # start offsets between videos of the same SID: video time 0 in slate time
    sids = sorted({sid for r in results.values() for sid in r['clock']})
    for sid in sids:
        starts = {p: r['clock'][sid]['line']['a'] for p, r in results.items()
                  if sid in r['clock'] and r['clock'][sid]['line'] is not None}
        if len(starts) < 2:
            continue
        ref = next(iter(starts))
        print(f"\nstart offsets (SID {sid}), video time 0 relative to {pathlib.Path(ref).name}:")
        for p, a in starts.items():
            print(f"   {pathlib.Path(p).name}: {(a - starts[ref]) * 1e3:+.2f} ms")

    readings = [s for r in results.values() for s in r['separators']]
    episodes, problems = episodes_from_separators(readings)
    print(f"\nepisodes: {len(episodes)}")
    for e in episodes:
        print(f"   SID {e['sid']} episode {e['episode']} task {e['task']} {e['status']}: "
              f"{(e['tau_end'] - e['tau_start']) / 1e3:.2f} s")
        for p, r in results.items():
            c = r['clock'].get(e['sid'])
            if c is None or c['line'] is None:
                continue
            a, b = video_time(c['line'], e['tau_start']), video_time(c['line'], e['tau_end'])
            print(f"      {pathlib.Path(p).name}: {mmss(a)} - {mmss(b)}")
    for q in problems:
        print(f"   problem: {q}")
    for path, err in failed.items():
        print(f"   not read: {pathlib.Path(path).name}: {err}")

    if json_path:
        json_path = os.path.expanduser(json_path)
        os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
        json.dump({'videos': results, 'episodes': episodes, 'problems': problems, 'not_read': failed},
            open(json_path, 'w'), indent=1, default=float)
        print(f"\nwritten {json_path}")


if __name__ == '__main__':
    main()
