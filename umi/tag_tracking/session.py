"""
Videos of a session with synchronized start times: GoPro timecode start
corrected by a per-video offset (start = timecode + offset_sec), from

- <session>/sync_offsets.json (QR slate, episodes.boundary: slate): written by
  scripts_tag_tracking/00q_decode_slate.py from the slate clock QR seen in each
  video (docs/qr_slate_spec.md, "Sync without audio"); used when present, or
- <session>/audio_sync_offsets.json (audio sync,
  scripts_slam_pipeline/06a_estimate_audio_sync.py) otherwise.

Both: {"videos": {"<demo dir name>": {"offset_sec": float or null, ...}}, ...}.
A recording with a video without an offset (null: audio sync rejected it / the
video never saw the slate clock) is left out whole: all videos overlapping it
in time (camera timecode), with a warning.

list_session_videos: the demos/demo_*/raw_video.mp4 inventory without any sync
(00q_decode_slate.py runs before any offsets exist).
"""
from typing import List, Tuple
import json
import pathlib
import av
from umi.common.exiftool_util import ExifTool
from umi.common.timecode_util import mp4_get_start_datetime

SLATE_OFFSETS_FILE = 'sync_offsets.json'
AUDIO_OFFSETS_FILE = 'audio_sync_offsets.json'
_announced = set()  # (session, file) whose sync source was printed (once per process)


def unsynced_recordings(videos: List[dict]) -> set:
    """
    Names of the videos to leave out: those without a sync offset and every video
    overlapping one of them in time (same recording). videos: {'name', 'start', 'end' (camera
    timecode, s), 'synced'}.
    """
    out = set()
    for bad in [v for v in videos if not v['synced']]:
        out.update(v['name'] for v in videos if v['start'] < bad['end'] and bad['start'] < v['end'])
    return out


def list_session_videos(session: pathlib.Path) -> List[dict]:
    """
    Per demo video dir (demos/demo_*/raw_video.mp4, sorted), without any sync:
    name, dir, camera_serial, fps (Fraction), n_frames, timecode_start (s, GoPro
    timecode, mp4_get_start_datetime(...).timestamp()), timecode_end
    (timecode_start + n_frames / fps).
    """
    videos = list()
    with ExifTool() as et:
        for video_path in sorted(pathlib.Path(session).glob('demos/demo_*/raw_video.mp4')):
            meta = list(et.get_metadata(str(video_path)))[0]
            with av.open(str(video_path)) as container:
                stream = container.streams.video[0]
                fps = stream.average_rate
                n_frames = stream.frames
            timecode = mp4_get_start_datetime(str(video_path)).timestamp()
            videos.append({
                'name': video_path.parent.name,
                'dir': video_path.parent,
                'camera_serial': meta['QuickTime:CameraSerialNumber'],
                'fps': fps,
                'n_frames': n_frames,
                'timecode_start': timecode,
                'timecode_end': timecode + float(n_frames / fps),
            })
    return videos


def sync_offsets_path(session: pathlib.Path) -> Tuple[pathlib.Path, str]:
    """
    (offsets file, source) of a session: sync_offsets.json ('slate') if it exists,
    else audio_sync_offsets.json ('audio'); asserts one exists.
    """
    session = pathlib.Path(session)
    slate = session.joinpath(SLATE_OFFSETS_FILE)
    if slate.is_file():
        return slate, 'slate'
    audio = session.joinpath(AUDIO_OFFSETS_FILE)
    assert audio.is_file(), f"no {SLATE_OFFSETS_FILE} or {AUDIO_OFFSETS_FILE} in {session}: run 00q_decode_slate.py " \
        "(episodes.boundary: slate) or 06a_estimate_audio_sync.py first"
    return audio, 'audio'


def load_sync_offsets(session: pathlib.Path) -> dict:
    """
    {name: {'offset_sec': float or None, ...}} of the session's sync source (sync_offsets_path),
    printing once per process which one is used.
    """
    path, source = sync_offsets_path(session)
    if (str(path), source) not in _announced:
        _announced.add((str(path), source))
        print(f"sync: {path.name} ({source})", flush=True)
    return json.load(path.open('r'))['videos']


SYNC_METHODS = {'slate': 'slate QR clock', 'audio': 'audio cross-correlation'}


def sync_method(session: pathlib.Path, refined: bool) -> str:
    """
    Sync method of a session for the exported metadata: its sync source (sync_offsets_path),
    with ', wrist motion refinement' if the wrist clocks were corrected (03s_sync_wrists.py).
    """
    slate = pathlib.Path(session).joinpath(SLATE_OFFSETS_FILE).is_file()
    method = SYNC_METHODS['slate' if slate else 'audio']
    return method + ', wrist motion refinement' if refined else method


def get_session_videos(session: pathlib.Path) -> List[dict]:
    """
    Per demo video dir: name, dir, camera serial, fps, number of frames and
    synchronized start / end timestamp (s): start_timestamp = timecode start +
    offset_sec of the session's sync source (load_sync_offsets), the time of the
    first frame's first row on a clock common to all videos of the session.
    """
    offsets = load_sync_offsets(session)
    path, _ = sync_offsets_path(session)
    found = list_session_videos(session)
    for v in found:
        assert v['name'] in offsets, f"{v['name']} not in {path.name}: rerun " + \
            ("decode_slate (00q_decode_slate.py)" if path.name == SLATE_OFFSETS_FILE else "the audio_sync step")
    left_out = unsynced_recordings([{'name': v['name'], 'start': v['timecode_start'], 'end': v['timecode_end'],
        'synced': offsets[v['name']].get('offset_sec') is not None} for v in found])
    if left_out:
        print(f"WARNING left out, a video of the recording has no sync offset ({path.name}): {', '.join(sorted(left_out))}")

    videos = list()
    for v in found:
        if v['name'] in left_out:
            continue
        start = v['timecode_start'] + offsets[v['name']]['offset_sec']
        videos.append({
            'name': v['name'],
            'dir': v['dir'],
            'camera_serial': v['camera_serial'],
            'fps': v['fps'],
            'n_frames': v['n_frames'],
            'start_timestamp': start,
            'end_timestamp': start + float(v['n_frames'] / v['fps'])
        })
    return videos


def overlapping(videos: List[dict], reference: dict, camera_serial: str) -> List[dict]:
    """
    Videos of a camera overlapping the reference video in time.
    """
    return [x for x in videos if x['camera_serial'] == camera_serial
        and x['start_timestamp'] < reference['end_timestamp']
        and x['end_timestamp'] > reference['start_timestamp']]


def gripper_heads(videos: List[dict], head_serial: str, gripper_serials: List[str]) -> List[dict]:
    """
    The head camera videos with a wrist video of every gripper overlapping them in time, the ones
    episodes are segmented, tracked and exported from; prints a warning for each other head video
    (e.g. a short head-only clip).
    """
    out = list()
    for head in [x for x in videos if x['camera_serial'] == head_serial]:
        if all(overlapping(videos, head, s) for s in gripper_serials):
            out.append(head)
        else:
            print(f"WARNING skipped {head['name']}: no wrist video of every gripper overlaps it", flush=True)
    return out
