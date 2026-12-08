"""
Decode the QR slate (docs/qr_slate_spec.md) in every video of a session: the
clock QR codes give per video and slate session (SID) a clock line
tau_s = a + b * v' (umi.tag_tracking.slate.fit_clock_line), the separator QR
codes the episode states seen.

Scan per video: a coarse pass decodes every frame but looks for QR codes only
every --coarse_sec s, on the frame downscaled by --coarse_scale; around every
coarse frame with a slate code, all frames within +- --dense_sec are scanned at
full resolution in crops around each code's last seen box (one code per crop;
the whole frame when the crops find nothing, at most every FULL_FRAME_EVERY
frames). Frame times are
PyAV frame times (pts * time_base, as in tag_corners.pkl), QR row = code
center y / image height. Codes are decoded with zxingcpp when importable,
else cv2.QRCodeDetectorAruco (detectAndDecodeMulti on whole frames,
detectAndDecode on crops).
Rolling shutter readout: umi.tag_tracking.wrist_sync.head_readout (GoPro
SensorReadoutTime), 0 with a warning when unavailable.

Requires: demos/demo_*/raw_video.mp4 only (umi.tag_tracking.session.list_session_videos,
no sync offsets: this step makes them).
Writes per video demos/<name>/slate_detections.pkl (raw detections, reused
unless --force; the clock payloads in it carry U), <session>/tag_tracking/slate.json:
{
  "parameters": {...},
  "videos": {
    "<demo dir name>": {
      "camera_serial", "fps", "n_frames", "height", "readout",
      "scan": {"n_scanned", "n_clock", "n_separator"},
      "clock": {"<SID>": {"station", "frames", "times", "taus", "rows", "line": {...} or null,
                          "epoch_ms", "epoch_spread_ms"}},
      "separators": [{"text", "first_frame", "last_frame", "first_time", "last_time", "n_frames",
                      ...parse_payload fields}]
    }
  }
}
(epoch_ms: median(U - tau) of the video's codes of that SID, unix ms of tau = 0;
epoch_spread_ms: their median absolute deviation)
and <session>/sync_offsets.json, the session sync without audio: in slate mode it
replaces audio_sync_offsets.json (06a_estimate_audio_sync.py is not run;
umi.tag_tracking.session.get_session_videos prefers sync_offsets.json whenever it
exists). Per video, from its best clock line (most inliers, then lowest residual)
and the session epoch of its SID (median over the videos), the unix time of video
time 0 = (epoch_SID + 1000 a) / 1000; GoPro chapters without a line inherit it from
the adjacent file of the same camera (timecode gap <= --chapter_gap_sec)
(umi.tag_tracking.slate_sync.slate_sync_offsets):
{
  "source": "slate", "clock_shift_sec", "chapter_gap_sec",
  "epochs": {"<SID>": {"epoch_ms", "spread_ms", "n_videos"}},
  "videos": {"<demo dir name>": {"camera_serial", "offset_sec" (float or null), "slate_start_unix",
             "sid", "residual_ms", "rate", "source": "line" | "chapter" | null, "chapter_of",
             "sid_disagreement_ms"}},
  "never_saw_clock": [...], "disagreements": [...]
}
start_timestamp = timecode start + offset_sec = slate_start_unix - clock_shift_sec. Videos with
offset_sec null (never saw the clock) leave out their whole recording.

python scripts_tag_tracking/00q_decode_slate.py -i data_workspace/session -c umi_calib/tag_tracking.yaml
"""
# %%
import sys
import os

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
sys.path.append(ROOT_DIR)
os.chdir(ROOT_DIR)

# %%
from typing import Callable, Dict, List, Optional, Tuple
import json
import math
import pathlib
import pickle
import time
import concurrent.futures
import multiprocessing
import click
import numpy as np
import cv2
from umi.tag_tracking.slate import CLOCK, SEPARATOR, parse_payload, fit_clock_line, episodes_from_separators
from umi.tag_tracking.slate_sync import CHAPTER_GAP_SEC, SID_DISAGREE_MS, clock_epoch, slate_sync_offsets

DETECTIONS_FILE = 'slate_detections.pkl'
SEEK_MARGIN_SEC = 1.0       # seek this much before a dense window, decoding starts at the keyframe before
FULL_FRAME_EVERY = 15       # dense pass: whole frame scanned at most every this many frames when the crop finds nothing
ROI_RECENT_SEC = 0.5        # dense pass: crop around codes seen this recently, else around the nearest coarse hit
ROI_MARGIN = 1.0            # crop margin, times the code size (at least ROI_MIN_MARGIN_PX)
ROI_MIN_MARGIN_PX = 48
DEFAULTS = {'coarse_sec': 0.5, 'coarse_scale': 0.5, 'dense_sec': 2.0, 'nominal_period_ms': None,
    'min_span_for_rate': 60.0}


# %% decoding
def make_qr_decoder() -> Callable[[np.ndarray, bool], List[Tuple[str, np.ndarray]]]:
    """
    Function (image (gray), multi) -> [(text, 4x2 corner points px)] of the QR
    codes found in it, text '' if found but not decoded; multi False: at most
    one code (more reliable on a crop around one code). zxingcpp if
    importable, else OpenCV (QRCodeDetectorAruco).
    """
    try:
        import zxingcpp

        def decode(image, multi=True):
            out = list()
            for r in zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode):
                p = r.position
                points = np.array([[p.top_left.x, p.top_left.y], [p.top_right.x, p.top_right.y],
                    [p.bottom_right.x, p.bottom_right.y], [p.bottom_left.x, p.bottom_left.y]], dtype=float)
                out.append((r.text, points))
            return out if multi else out[:1]
        return decode
    except ImportError:
        pass
    # the ArUco-based detector finds more codes and is faster than cv2.QRCodeDetector (OpenCV 4.11)
    detector = cv2.QRCodeDetectorAruco()

    def decode(image, multi=True):
        try:
            if multi:
                ok, texts, points, _ = detector.detectAndDecodeMulti(image)
            else:
                text, points, _ = detector.detectAndDecode(image)
                ok, texts = points is not None, [text]
        except cv2.error:
            return list()
        if not ok or points is None:
            return list()
        points = np.asarray(points, dtype=float).reshape(-1, 4, 2)
        return [(text or '', p) for text, p in zip(texts, points)]
    return decode


def crop_box(boxes: List[dict], width: int, height: int) -> Tuple[int, int, int, int]:
    """
    (x0, y0, x1, y1) px around codes {'x', 'y', 'size'} with a margin of
    ROI_MARGIN times their size (at least ROI_MIN_MARGIN_PX), within the image.
    """
    margin = [b['size'] / 2 + max(ROI_MARGIN * b['size'], ROI_MIN_MARGIN_PX) for b in boxes]
    x0 = min(b['x'] - m for b, m in zip(boxes, margin))
    x1 = max(b['x'] + m for b, m in zip(boxes, margin))
    y0 = min(b['y'] - m for b, m in zip(boxes, margin))
    y1 = max(b['y'] + m for b, m in zip(boxes, margin))
    return max(0, int(x0)), max(0, int(y0)), min(width, int(math.ceil(x1))), min(height, int(math.ceil(y1)))


def _code(text: str, points: np.ndarray) -> dict:
    side = float(np.mean(np.linalg.norm(points - np.roll(points, 1, axis=0), axis=1)))
    center = points.mean(axis=0)
    return {'text': text, 'x': float(center[0]), 'y': float(center[1]), 'size': side}


def slate_codes(decode: Callable, image: np.ndarray, scale: float = 1.0,
        boxes: Optional[List[dict]] = None) -> List[dict]:
    """
    Slate payloads in a full frame image (gray): [{'text', 'x', 'y', 'size'}]
    in full frame px (center, mean side length); other QR codes dropped.
    boxes None: all codes in the frame downscaled by scale, codes found but
    not decoded tried again alone in a crop around them at full resolution;
    else only crops around boxes ({'x', 'y', 'size'} px), one code each.
    """
    height, width = image.shape[:2]
    out, retry = list(), list()
    if boxes is None:
        small = image if scale == 1.0 else cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        for text, points in decode(small, True):
            code = _code(text, points / scale)
            (out if text else retry).append(code)
    else:
        retry = boxes
    for box in retry:
        x0, y0, x1, y1 = crop_box([box], width, height)
        out.extend(_code(text, points + np.array([x0, y0], dtype=float))
            for text, points in decode(image[y0:y1, x0:x1], False) if text)
    found = list()
    for code in out:
        if parse_payload(code['text']) is not None and code['text'] not in [c['text'] for c in found]:
            found.append(code)
    return found


def _open(path: str):
    import av
    import av.logging
    av.logging.set_level(av.logging.ERROR)
    container = av.open(path)
    stream = container.streams.video[0]
    stream.thread_type = 'AUTO'
    return container, stream


def _merge_windows(times: List[float], half: float) -> List[Tuple[float, float]]:
    windows = list()
    for t in sorted(times):
        if windows and t - half <= windows[-1][1]:
            windows[-1] = (windows[-1][0], t + half)
        else:
            windows.append((t - half, t + half))
    return windows


def scan_video(path: str, coarse_sec: float = DEFAULTS['coarse_sec'], coarse_scale: float = DEFAULTS['coarse_scale'],
        dense_sec: float = DEFAULTS['dense_sec']) -> dict:
    """
    Slate codes in one video (coarse pass, then dense windows around the coarse
    hits, see the module docstring). Returns {'fps', 'n_frames', 'width',
    'height', 'first_time', 'n_scanned', 'n_decoded_frames' (frames decoded
    from the file), 'seconds' (wall time), 'parameters', 'detections':
    [{'frame', 'time', 'text', 'x', 'y', 'size'}] (frame order)}; frame
    indices count from the first frame.
    """
    start_wall = time.time()
    decode = make_qr_decoder()
    container, stream = _open(path)
    fps = float(stream.average_rate)
    width, height = stream.codec_context.width, stream.codec_context.height

    # coarse pass: every frame decoded, every coarse_sec one scanned downscaled
    coarse, first_time, next_scan, n_frames = list(), None, -math.inf, 0
    for frame in container.decode(stream):
        t = float(frame.pts * stream.time_base)
        if first_time is None:
            first_time = t
        n_frames += 1
        if t + 0.5 / fps < next_scan:
            continue
        next_scan = t + coarse_sec
        codes = slate_codes(decode, frame.to_ndarray(format='gray'), coarse_scale)
        coarse.append((n_frames - 1, t, codes))
    container.close()
    n_decoded = n_frames
    hits = [(i, t, codes) for i, t, codes in coarse if codes]
    hit_times = np.array([t for _, t, _ in hits])

    # dense pass: every frame within dense_sec of a coarse hit, at full resolution
    dense = dict()
    windows = _merge_windows(hit_times.tolist(), dense_sec)
    if windows:
        container, stream = _open(path)
        for w0, w1 in windows:
            if w0 - SEEK_MARGIN_SEC > first_time:
                container.seek(max(0, int((w0 - SEEK_MARGIN_SEC) / stream.time_base)), stream=stream,
                    backward=True, any_frame=False)
            else:
                container.seek(0, stream=stream, backward=True, any_frame=False)
            last_seen, last_full = dict(), -math.inf
            for frame in container.decode(stream):
                t = float(frame.pts * stream.time_base)
                n_decoded += 1
                if t < w0:
                    continue
                if t > w1:
                    break
                index = int(round((t - first_time) * fps))
                if index in dense:
                    continue
                image = frame.to_ndarray(format='gray')
                # crop around each kind of code seen recently, else around the nearest coarse hit's codes
                recent = [b for b in last_seen.values() if t - b['time'] <= ROI_RECENT_SEC]
                missing = [b for b in hits[int(np.argmin(np.abs(hit_times - t)))][2]
                    if b['text'][0] not in [r['text'][0] for r in recent]]
                codes = slate_codes(decode, image, boxes=recent + missing)
                if not codes and index - last_full >= FULL_FRAME_EVERY:
                    last_full = index
                    codes = slate_codes(decode, image)
                for c in codes:
                    last_seen[c['text'][0]] = {**c, 'time': t}
                dense[index] = (t, codes)
        container.close()

    detections = list()
    scanned = set(dense)
    for i, t, codes in coarse:
        scanned.add(i)
        if i not in dense:
            dense[i] = (t, codes)
    for i in sorted(dense):
        t, codes = dense[i]
        detections.extend({'frame': i, 'time': t, **c} for c in codes)
    return {'fps': fps, 'n_frames': n_frames, 'width': width, 'height': height, 'first_time': first_time,
        'n_scanned': len(scanned), 'n_decoded_frames': n_decoded, 'seconds': time.time() - start_wall,
        'parameters': {'coarse_sec': coarse_sec, 'coarse_scale': coarse_scale, 'dense_sec': dense_sec},
        'detections': detections}


# %% summary
def summarize_scan(scan: dict, readout: float, nominal_period_ms: Optional[float] = DEFAULTS['nominal_period_ms'],
        min_span_for_rate: float = DEFAULTS['min_span_for_rate']) -> dict:
    """
    slate.json entry of one video from its scan_video result (without the
    camera_serial): fps, n_frames, height, readout, scan counts, clock codes
    and line per SID (with the slate epoch: clock_epoch of U and tau), one
    record per distinct separator payload.
    """
    clock, separators, unix_ms = dict(), dict(), dict()
    n_clock, n_separator = set(), set()
    for d in scan['detections']:
        p = parse_payload(d['text'])
        if p is None:
            continue
        if p['kind'] == CLOCK:
            n_clock.add(d['frame'])
            c = clock.setdefault(p['sid'], {'station': p['station'], 'frames': [], 'times': [], 'taus': [], 'rows': []})
            c['frames'].append(int(d['frame']))
            c['times'].append(float(d['time']))
            c['taus'].append(p['tau'])
            c['rows'].append(float(d['y']) / scan['height'])
            unix_ms.setdefault(p['sid'], list()).append(p['unix_ms'])
        else:
            n_separator.add(d['frame'])
            s = separators.get(d['text'])
            if s is None:
                separators[d['text']] = {'text': d['text'], 'first_frame': int(d['frame']), 'last_frame': int(d['frame']),
                    'first_time': float(d['time']), 'last_time': float(d['time']), 'n_frames': 1, **p}
            elif d['frame'] != s['last_frame']:
                s['last_frame'], s['last_time'] = int(d['frame']), float(d['time'])
                s['n_frames'] += 1
    for c in clock.values():
        c['line'] = fit_clock_line(np.array(c['frames']), np.array(c['times']), np.array(c['taus']),
            np.array(c['rows']), readout, nominal_period_ms, min_span_for_rate)
    for sid, c in clock.items():
        c['epoch_ms'], c['epoch_spread_ms'] = clock_epoch(c['taus'], unix_ms[sid])
    return {
        'fps': scan['fps'], 'n_frames': scan['n_frames'], 'height': scan['height'], 'readout': readout,
        'scan': {'n_scanned': scan['n_scanned'], 'n_clock': len(n_clock), 'n_separator': len(n_separator)},
        'clock': clock,
        'separators': sorted(separators.values(), key=lambda s: (s['first_frame'], s['text']))
    }


def load_or_scan(video_dir: pathlib.Path, params: dict, force: bool) -> dict:
    """
    scan_video of video_dir/raw_video.mp4, cached in video_dir/slate_detections.pkl.
    """
    cache = video_dir.joinpath(DETECTIONS_FILE)
    scan_params = {k: params[k] for k in ('coarse_sec', 'coarse_scale', 'dense_sec')}
    if cache.is_file() and not force:
        scan = pickle.load(cache.open('rb'))
        if scan.get('parameters') != scan_params:
            print(f"WARNING {video_dir.name}: {DETECTIONS_FILE} scanned with {scan.get('parameters')}, "
                f"reused (--force to scan again with {scan_params})")
        return scan
    cv2.setNumThreads(1)
    scan = scan_video(str(video_dir.joinpath('raw_video.mp4')), **scan_params)
    pickle.dump(scan, cache.open('wb'))
    return scan


def _process_video(video: dict, params: dict, force: bool) -> Tuple[dict, dict]:
    readout = 0.0
    try:
        from umi.tag_tracking.wrist_sync import head_readout
        readout = head_readout(video)
    except Exception as e:  # no SensorReadoutTime / exiftool
        print(f"WARNING {video['name']}: rolling shutter readout unknown ({type(e).__name__}: {e}), using 0")
    scan = load_or_scan(video['dir'], params, force)
    result = {'camera_serial': video['camera_serial'],
        **summarize_scan(scan, readout, params['nominal_period_ms'], params['min_span_for_rate'])}
    return result, {'seconds': scan['seconds'], 'n_decoded_frames': scan['n_decoded_frames']}


def print_summary(name: str, result: dict, timing: dict):
    scan = result['scan']
    print(f"{name} ({result['camera_serial']}): {scan['n_scanned']}/{result['n_frames']} frames scanned, "
        f"{scan['n_clock']} with a clock code, {scan['n_separator']} with a separator, readout {result['readout'] * 1e3:.1f} ms"
        + (f", scan {timing['seconds']:.0f}s ({timing['n_decoded_frames'] / max(timing['seconds'], 1e-9):.0f} frames/s)"
            if timing else ''))
    for sid, c in result['clock'].items():
        line = c['line']
        epoch = '' if c.get('epoch_ms') is None else f", epoch spread {c['epoch_spread_ms']:.1f} ms"
        if line is None:
            print(f"  clock {sid} ({c['station']}): {len(c['taus'])} codes, no line{epoch}")
            continue
        print(f"  clock {sid} ({c['station']}): {line['n']} codes, {line['n_inliers']} inliers, "
            f"{line['n_transitions']} transitions, v {line['first']:.1f}-{line['last']:.1f}s, "
            f"residual {line['residual_ms']:.2f} ms, b {line['b']:.7f}{'' if line['rate_fitted'] else ' (fixed)'}{epoch}")
    for s in result['separators']:
        print(f"  separator {s['text']}: {s['first_time']:.1f}-{s['last_time']:.1f}s, {s['n_frames']} frames")


def print_sync_summary(sync: dict, disagree_ms: float = SID_DISAGREE_MS):
    """
    Session sync from the slate (sync_offsets.json content): epochs, per video offset and source,
    lines of different SIDs disagreeing, videos that never saw the clock.
    """
    for sid, e in sync['epochs'].items():
        print(f"slate epoch {sid}: {e['n_videos']} videos, largest deviation {e['spread_ms']:.1f} ms")
    for name, x in sorted(sync['videos'].items()):
        if x['source'] is None:
            print(f"  {name} ({x['camera_serial']}): no sync")
            continue
        via = f"chapter of {x['chapter_of']}" if x['source'] == 'chapter' else 'line'
        print(f"  {name} ({x['camera_serial']}): offset {x['offset_sec'] * 1e3:.1f} ms, {via}, slate {x['sid']}, "
            f"residual {x['residual_ms']:.2f} ms")
    for d in sync['disagreements']:
        print(f"WARNING {d['name']}: its clock lines of different SIDs disagree by more than {disagree_ms:g} ms "
            f"after the epochs: " + ', '.join(f"{sid} {dt:+.1f} ms" for sid, dt in d['starts_ms'].items()))
    n = sum(x['source'] is not None for x in sync['videos'].values())
    print(f"Sync: {n}/{len(sync['videos'])} videos synced from the slate "
        f"({sum(x['source'] == 'chapter' for x in sync['videos'].values())} as chapters)")
    if sync['never_saw_clock']:
        print(f"WARNING never saw the clock: {', '.join(sync['never_saw_clock'])} — show the clock QR to every "
            "camera at least once per recording (their recordings are left out)")


# %%
@click.command()
@click.option('-i', '--input', required=True, help='Session directory')
@click.option('-c', '--config', required=True, help='Tag tracking config yaml')
@click.option('-n', '--num_workers', type=int, default=None, help='Videos scanned in parallel, default all cores')
@click.option('--coarse_sec', type=float, default=DEFAULTS['coarse_sec'], help='Coarse pass: one frame scanned every this many s')
@click.option('--coarse_scale', type=float, default=DEFAULTS['coarse_scale'], help='Coarse pass: frames downscaled by this')
@click.option('--dense_sec', type=float, default=DEFAULTS['dense_sec'], help='Every frame scanned within this many s of a coarse hit')
@click.option('--nominal_period_ms', type=float, default=DEFAULTS['nominal_period_ms'], help='Clock code period of the slate page (ms); default: estimated per video from the decoded codes')
@click.option('--min_span_for_rate', type=float, default=DEFAULTS['min_span_for_rate'], help='Clock line rate b fitted from this span (s), else 1')
@click.option('--chapter_gap_sec', type=float, default=CHAPTER_GAP_SEC,
    help='A file starting within this many s (timecode) of the end of the previous file of the same camera is its chapter')
@click.option('-f', '--force', is_flag=True, default=False, help=f'Scan again videos that have {DETECTIONS_FILE}')
def main(input, config, num_workers, coarse_sec, coarse_scale, dense_sec, nominal_period_ms, min_span_for_rate,
        chapter_gap_sec, force):
    from umi.tag_tracking.config import load_tag_tracking_config
    from umi.tag_tracking.session import list_session_videos, SLATE_OFFSETS_FILE
    session = pathlib.Path(os.path.expanduser(input)).absolute()
    head_camera = load_tag_tracking_config(config)['head_camera']
    params = {'coarse_sec': coarse_sec, 'coarse_scale': coarse_scale, 'dense_sec': dense_sec,
        'nominal_period_ms': nominal_period_ms, 'min_span_for_rate': min_span_for_rate}
    videos = list_session_videos(session)
    if num_workers is None:
        num_workers = multiprocessing.cpu_count()
    print(f"Decoding the QR slate in {len(videos)} videos ({sum(v['camera_serial'] == head_camera for v in videos)} head)")

    results, timings = dict(), dict()
    with concurrent.futures.ProcessPoolExecutor(max_workers=max(1, min(num_workers, len(videos))),
            mp_context=multiprocessing.get_context('spawn')) as executor:
        futures = {executor.submit(_process_video, video, params, force): video['name'] for video in videos}
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            results[name], timings[name] = future.result()
            print_summary(name, results[name], timings[name])

    readings = [s for name in sorted(results) for s in results[name]['separators']]
    episodes, problems = episodes_from_separators(readings)
    print(f"Separators: {sum(e['status'] == 'DONE' for e in episodes)} episodes done, "
        f"{sum(e['status'] == 'DISCARD' for e in episodes)} discarded, "
        + (', '.join(f"{p['sid']} {p['episode']}: {p['problem']}" for p in problems) or 'no problems'))

    output = session.joinpath('tag_tracking', 'slate.json')
    output.parent.mkdir(parents=True, exist_ok=True)
    json.dump({'parameters': params, 'videos': {name: results[name] for name in sorted(results)}},
        output.open('w'), indent=2)
    print(f"Saved to {output}")

    # session sync from the clock codes: replaces audio_sync_offsets.json
    sync = slate_sync_offsets(videos, results, chapter_gap_sec)
    print_sync_summary(sync)
    output = session.joinpath(SLATE_OFFSETS_FILE)
    json.dump(sync, output.open('w'), indent=2)
    print(f"Saved to {output}")

# %%
if __name__ == "__main__":
    main()
