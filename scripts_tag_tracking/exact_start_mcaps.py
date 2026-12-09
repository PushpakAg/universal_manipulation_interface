"""
Episode MCAP files (07_export_mcap.py without --exact_start: each camera's video starts at the
keyframe before the episode) rewritten as with --exact_start, from the MCAP alone (no session, no
GoPro videos): every camera's video starts exactly at its frame of the episode's first step and has
one frame per step.

Per camera, the frame nearest the first step (robot0/gripper/state) is the start; the frames from it
to the next keyframe are re-encoded (07's re-encode, umi.common.hevc_util.cut_from: libx265, no
B-frames, full range), the rest is the original stream; frames after the episode's last step are
dropped. Message times and every other topic stay as they are. Metadata, one layout whichever
export wrote the input: recording with video_start exact, the camera records; no sync record (its
camera{j}_sync_frame is frame 0 for every video now, the clock offsets are in the message times) and
no source record. MCAP files already exported with --exact_start keep their video (metadata as
above). --swap_list: the listed files (recorded with the grippers in the other hands than the config said)
also get robot0 / robot1 exchanged (topics, wrist videos, camera records except role, per-robot
recording values; as swap_left_right.py does for the episode videos). Every output is checked
against its input before it is kept: the same channels, every other
topic's messages unchanged, per camera one frame per step at the input frame's time, the frames after
the re-encoded ones the input's.

Input: an MCAP file, a folder or s3:// prefix with MCAP files below it, or a paths CSV of
describe_mcaps.py --list_only. Output: a local folder or an s3:// prefix, with the input's task
folders below it (s3://in/station1/task02/episode_000003.mcap -> <output>/station1/task02/...).
S3 files are downloaded to --workdir one at a time per job and deleted after; S3 output is uploaded,
its size checked, then the local file deleted. Files already in the output are skipped (--overwrite
to redo).

python scripts_tag_tracking/exact_start_mcaps.py s3://bucket/umi_data/industrial_data/station1 -o s3://bucket/umi_data/industrial_data_exact/station1 -w ~/exact_work
python scripts_tag_tracking/exact_start_mcaps.py ~/data/station1/task02/dataset_mcap/episode_000003.mcap -o ~/data/exact
python scripts_tag_tracking/exact_start_mcaps.py s3://bucket/umi_data/industrial_data/station1/2026-11-22/task06/episode_000001.mcap \\
    --swap_list left_right_switch_mcap.csv -o ~/exact_check -w ~/exact_check/work      # grippers in the other hands
"""
# %%
import sys
import os

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(ROOT_DIR)
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

# %%
import base64
import concurrent.futures
import json
import pathlib
import re
import shutil
import subprocess
from fractions import Fraction
import click
import numpy as np
from mcap.reader import make_reader
from mcap.writer import Writer, CompressionType
from umi.common.hevc_util import cut_to_steps

# not in the output: sync (camera{j}_sync_frame is frame 0 of every video after the cut; the clock
# offsets are already in the message times), source (provenance of the newer exports only)
DROP_RECORDS = ('sync', 'source')


def swap_left_right(messages: list, channels: dict, metadata: dict) -> tuple:
    """
    An episode recorded with the grippers in the other hands than the config said: robot0 and robot1
    exchanged. Messages of robot0/* go to robot1/* and back, /cameras/camera0/* to camera1/* (video
    frame_id with them); recording robot0_* / robot1_* values exchanged; camera0 / camera1 records
    exchanged except their role (right_wrist / left_wrist stays with the position). Returns
    (messages, metadata).
    """
    topic_id = {c.topic: i for i, c in channels.items()}
    partner = dict()
    for i, c in channels.items():
        for a, b in (('robot0/', 'robot1/'), ('robot1/', 'robot0/'),
                ('/cameras/camera0/', '/cameras/camera1/'), ('/cameras/camera1/', '/cameras/camera0/')):
            if c.topic.startswith(a):
                other = b + c.topic[len(a):]
                assert other in topic_id, f"swap: {c.topic} has no {other}"
                partner[i] = topic_id[other]
    assert partner, "swap: no robot0 / robot1 topics"
    frame_ids = {'camera0': 'camera1', 'camera1': 'camera0'}

    def moved(cid, t, p, d):
        if cid not in partner:
            return cid, t, p, d
        topic = channels[cid].topic
        if topic.startswith('/cameras/') and topic.endswith('/video'):
            m = json.loads(d)
            m['frame_id'] = frame_ids.get(m.get('frame_id'), m.get('frame_id'))
            d = json.dumps(m).encode()
        return partner[cid], t, p, d
    messages = [moved(*m) for m in messages]

    metadata = {name: dict(record) for name, record in metadata.items()}
    recording = metadata.get('recording', {})
    for key in list(recording):
        if key.startswith('robot0_') and 'robot1_' + key[len('robot0_'):] in recording:
            other = 'robot1_' + key[len('robot0_'):]
            recording[key], recording[other] = recording[other], recording[key]
    if 'camera0' in metadata and 'camera1' in metadata:
        a, b = metadata['camera0'], metadata['camera1']
        metadata['camera0'] = {k: (a[k] if k == 'role' else b[k]) for k in a if k in b}
        metadata['camera1'] = {k: (b[k] if k == 'role' else a[k]) for k in b if k in a}
    return messages, metadata


def exact_start(in_path: str, out_path: str, swap: bool = False) -> str:
    """
    Rewrite one episode MCAP with every camera video starting at the episode's first step
    (swap: also robot0 / robot1 exchanged, see swap_left_right). Returns a one-line summary.
    """
    with open(in_path, 'rb') as f:
        reader = make_reader(f)
        header = reader.get_header()
        summary = reader.get_summary()
        metadata = {m.name: dict(m.metadata) for m in reader.iter_metadata()}
        attachments = list(reader.iter_attachments())
        messages = [(channel.id, message.log_time, message.publish_time, message.data)
            for _, channel, message in reader.iter_messages(log_time_order=True)]
    channels = summary.channels
    original_metadata = metadata
    if swap:
        messages, metadata = swap_left_right(messages, channels, metadata)
    recording = metadata.get('recording', {})
    already_exact = recording.get('video_start') == 'exact'
    assert not (swap and already_exact), \
        f"{in_path}: already exact start and listed for the left / right swap: possibly swapped before, not swapped again"

    topic_id = {c.topic: i for i, c in channels.items()}
    gripper = topic_id.get('robot0/gripper/state')
    assert gripper is not None, f"{in_path}: no robot0/gripper/state"
    steps = np.array([t for c, t, _, _ in messages if c == gripper], dtype=np.int64)
    n = len(steps)
    fps = float(recording['video_fps']) if recording.get('video_fps') else 1e9 / float(np.median(np.diff(steps)))
    rate = Fraction(fps).limit_denominator(1001)

    video_ids = sorted(i for i, c in channels.items() if c.topic.startswith('/cameras/') and c.topic.endswith('/video'))
    assert video_ids, f"{in_path}: no camera video"
    new_video, starts, reencoded = dict(), dict(), dict()
    for cid in ([] if already_exact else video_ids):
        cam = channels[cid].topic.split('/')[2]
        frames = [(t, p, json.loads(d)) for c, t, p, d in messages if c == cid]
        try:
            start, reencoded[cam], cut = cut_to_steps([t for t, _, _ in frames],
                [base64.b64decode(m['data']) for _, _, m in frames], steps, rate)
        except AssertionError as e:
            raise AssertionError(f"{in_path} {cam}: {e}") from None
        new_video[cid] = [(cid, frames[i][0], frames[i][1],
            json.dumps({**frames[i][2], 'data': base64.b64encode(annexb).decode()}).encode()) for i, annexb in cut]
        starts[cam] = start

    others = [m for m in messages if m[0] not in new_video]
    merged = sorted(others + [m for out in new_video.values() for m in out], key=lambda m: m[1])

    for name in DROP_RECORDS:
        metadata.pop(name, None)
    metadata['recording'] = with_exact_start(recording)

    with open(out_path, 'wb') as f:
        writer = Writer(f, compression=CompressionType.ZSTD)
        writer.start(profile=header.profile, library=header.library)
        schema_ids = {i: writer.register_schema(name=s.name, encoding=s.encoding, data=s.data)
            for i, s in summary.schemas.items()}
        channel_ids = {i: writer.register_channel(topic=c.topic, message_encoding=c.message_encoding,
            schema_id=schema_ids.get(c.schema_id, 0), metadata=dict(c.metadata)) for i, c in channels.items()}
        sequence = dict()
        for cid, t, p, d in merged:
            sequence[cid] = sequence.get(cid, -1) + 1
            writer.add_message(channel_ids[cid], log_time=t, publish_time=p, data=d, sequence=sequence[cid])
        for name, record in metadata.items():
            writer.add_metadata(name, record)
        for a in attachments:
            writer.add_attachment(create_time=a.create_time, log_time=a.log_time, name=a.name,
                media_type=a.media_type, data=a.data)
        writer.finish()
    problems = check(messages, channels, steps, starts if not already_exact else None, out_path)
    if swap:
        problems += check_swap(original_metadata, out_path)
    assert not problems, f"{in_path}: output differs from the input: {'; '.join(problems)}"
    swapped = '; left / right swapped' if swap else ''
    if already_exact:
        return f"already exact start, video kept, metadata in the layout{swapped}; checked"
    return f"{n} frames per camera from the episode start; start frame " + \
        ', '.join(f"{cam} {starts[cam]}" + (' (re-encoded to the next keyframe)' if reencoded[cam] else ' (keyframe)')
            for cam in sorted(starts)) + f"{swapped}; checked"


def check_swap(before: dict, out_path: str) -> list:
    """
    Swapped output against the input's metadata: camera0 / camera1 calibrations and the robot0 /
    robot1 TCPs exchanged, roles kept.
    """
    with open(out_path, 'rb') as f:
        after = {m.name: dict(m.metadata) for m in make_reader(f).iter_metadata()}
    problems = list()
    for a, b in (('camera0', 'camera1'), ('camera1', 'camera0')):
        if after[a].get('serial') != before[b].get('serial') or after[a].get('fx') != before[b].get('fx'):
            problems.append(f"swap: {a} is not the input's {b} camera")
        if after[a].get('role') != before[a].get('role'):
            problems.append(f"swap: {a} role changed")
    rec_a, rec_b = after['recording'], before['recording']
    for g, h in ((0, 1), (1, 0)):
        key, other = f'robot{g}_tcp_in_camera_m', f'robot{h}_tcp_in_camera_m'
        if key in rec_b and rec_a.get(key) != rec_b.get(other):
            problems.append(f"swap: {key} is not the input's {other}")
    return problems


def with_exact_start(recording: dict) -> dict:
    """
    The recording record with video_start exact, at 07_export_mcap.py's place (before eef_frame),
    so the keys are in the same order whichever export wrote the input.
    """
    keys = [k for k in recording if k != 'video_start']
    at = keys.index('eef_frame') if 'eef_frame' in keys else len(keys)
    keys.insert(at, 'video_start')
    return {k: 'exact' if k == 'video_start' else recording[k] for k in keys}


def check(messages: list, channels: dict, steps: np.ndarray, starts, out_path: str) -> list:
    """
    The written file against the input (messages (channel id, log time, publish time, data) and
    channels): same topics, every non-video topic's messages unchanged, per camera one frame per
    step at the input frame's time from its start frame, the frames from the first input keyframe
    after the start byte-identical, the first frame decodable alone, metadata in the layout.
    starts: camera -> start frame (None: video kept as it was). Returns the problems found.
    """
    import av
    from umi.common.hevc_util import is_keyframe
    with open(out_path, 'rb') as f:
        reader = make_reader(f)
        out_channels = reader.get_summary().channels
        metadata = {m.name: dict(m.metadata) for m in reader.iter_metadata()}
        out = [(c.topic, m.log_time, m.publish_time, m.data) for _, c, m in reader.iter_messages(log_time_order=True)]
    problems = list()
    topics = sorted(c.topic for c in channels.values())
    if sorted(c.topic for c in out_channels.values()) != topics:
        problems.append('channels differ')
    by_topic = lambda ms: {t: [m[1:] for m in ms if m[0] == t] for t in topics}
    before = by_topic([(channels[c].topic, t, p, d) for c, t, p, d in messages])
    after = by_topic(out)
    for topic in topics:
        video = topic.startswith('/cameras/') and topic.endswith('/video')
        if not video or starts is None:
            if before[topic] != after[topic]:
                problems.append(f"{topic} messages changed")
            continue
        cam, start = topic.split('/')[2], starts[topic.split('/')[2]]
        src, dst = before[topic][start:start + len(steps)], after[topic]
        if len(dst) != len(steps) or len(src) != len(steps):
            problems.append(f"{cam}: {len(dst)} frames, {len(steps)} steps")
            continue
        if [m[:2] for m in src] != [m[:2] for m in dst]:
            problems.append(f"{cam}: frame times not the input's")
        frame = lambda m: base64.b64decode(json.loads(m[2])['data'])
        first_key = next((i for i, m in enumerate(src) if is_keyframe(frame(m))), len(src))
        if any(frame(a) != frame(b) for a, b in zip(src[first_key:], dst[first_key:])):
            problems.append(f"{cam}: frames after the re-encoded start changed")
        codec = av.CodecContext.create('hevc', 'r')
        if len(codec.decode(av.Packet(frame(dst[0]))) + codec.decode(None)) != 1:
            problems.append(f"{cam}: first frame does not decode alone")
    if set(metadata) & set(DROP_RECORDS) or metadata.get('recording', {}).get('video_start') != 'exact':
        problems.append(f"metadata not in the layout: {list(metadata)}")
    return problems


def listed(path: str) -> list:
    """
    The .mcap URIs / paths in a CSV or text file (any column), in order.
    """
    return re.findall(r'[^\s,"]+\.mcap\b', open(os.path.expanduser(path)).read())


def s3_size(url: str):
    bucket, _, key = url[len('s3://'):].partition('/')
    out = subprocess.run(['aws', 's3api', 'head-object', '--bucket', bucket, '--key', key, '--query', 'ContentLength'],
        capture_output=True, text=True)
    return int(out.stdout) if out.returncode == 0 else None


def process(path: str, task: str, output: str, workdir: pathlib.Path, overwrite: bool, swap: bool = False,
        in_place: bool = False) -> str:
    name = os.path.basename(path)
    rel = '/'.join(p for p in (task or '').split('/') if p and p != '.')
    target = path if in_place else '/'.join(x for x in (output.rstrip('/'), rel, name) if x)
    if in_place:
        rel = os.path.dirname(path)
    elif not overwrite and (s3_size(target) is not None if target.startswith('s3://') else os.path.isfile(target)):
        return f"{rel}/{name}: in the output, skipped"
    stem = (rel.replace('/', '_') + '_' if rel else '') + name
    local_in, local_out = path, target
    temporary = list()                      # downloads and staged uploads, deleted at the end
    if path.startswith('s3://'):
        local_in = str(workdir.joinpath(f".{stem}.in"))
        temporary.append(local_in)
    if target.startswith('s3://') or in_place:
        local_out = str(workdir.joinpath(f".{stem}.exact"))
        temporary.append(local_out)
    temporary.append(local_out + '.part')
    try:
        if path.startswith('s3://'):
            subprocess.run(['aws', 's3', 'cp', path, local_in, '--only-show-errors'], check=True)
        os.makedirs(os.path.dirname(local_out), exist_ok=True)
        done = exact_start(local_in, local_out + '.part', swap)
        os.replace(local_out + '.part', local_out)
        if target.startswith('s3://'):
            subprocess.run(['aws', 's3', 'cp', local_out, target, '--only-show-errors'], check=True)
            assert s3_size(target) == os.path.getsize(local_out), f"{target}: uploaded size differs"
        elif in_place:
            shutil.copyfile(local_out, target + '.part')
            os.replace(target + '.part', target)
        return f"{rel}/{name}: {done}"
    finally:
        for p in temporary:
            if os.path.exists(p):
                os.remove(p)


# %%
@click.command()
@click.argument('source', required=False)
@click.option('--list', 'list_file', default=None, help='CSV / text file with the .mcap URIs or paths (any column), '
    'instead of SOURCE (e.g. a sheet of episodes)')
@click.option('-o', '--output', default=None, help='Local folder or s3:// prefix; task folders of the input below it')
@click.option('--in_place', is_flag=True, default=False, help='Replace each input with its output (after the check); '
    'done files are listed in <workdir>/done.txt and skipped on the next run (keep -w)')
@click.option('-w', '--workdir', default=None, help='Local folder for downloads and uploads (needed with S3)')
@click.option('-j', '--jobs', type=int, default=2, help='MCAP files at a time (each holds one MCAP in memory)')
@click.option('--overwrite', is_flag=True, default=False, help='Redo files already in the output')
@click.option('--swap_list', default=None, help='CSV / text file with the .mcap URIs or paths (any column) recorded with '
    'the grippers in the other hands: robot0 / robot1 exchanged in those (see swap_left_right)')
def main(source, list_file, output, in_place, workdir, jobs, overwrite, swap_list):
    from report_episodes import list_mcaps
    from describe_mcaps import read_paths_csv
    assert bool(source) != bool(list_file), "give SOURCE or --list"
    assert bool(output) != in_place, "give -o or --in_place"
    assert workdir or not in_place, "--in_place: give -w (done files are listed there)"
    if output and not output.startswith('s3://'):
        output = str(pathlib.Path(os.path.expanduser(output)).absolute())
    if list_file:
        files = [(p, None, '.') for p in dict.fromkeys(listed(list_file))]
    elif source.endswith('.csv'):
        files = read_paths_csv(source)
    elif source.endswith('.mcap') and not source.startswith('s3://'):
        files = [(os.path.abspath(os.path.expanduser(source)), os.path.getsize(os.path.expanduser(source)), '.')]
    elif source.endswith('.mcap'):
        files = [(source, s3_size(source), '.')]
    else:
        files = list_mcaps(source)
    assert files, f"no MCAP files in {source}"
    needs_workdir = (output or '').startswith('s3://') or any(p.startswith('s3://') for p, _, _ in files)
    assert workdir or not needs_workdir, "S3 input or output: give a local --workdir"
    workdir = pathlib.Path(os.path.expanduser(workdir or output)).absolute()
    workdir.mkdir(parents=True, exist_ok=True)
    swap = set(listed(swap_list)) if swap_list else set()
    done_list = workdir.joinpath('done.txt')
    done = set(done_list.read_text().split()) if in_place and done_list.exists() else set()
    n_done = sum(path in done for path, _, _ in files)
    files = [f for f in files if f[0] not in done]
    n_swap = sum(path in swap for path, _, _ in files)
    print(f"{len(files)} MCAP files -> {'in place' if in_place else output}" +
        (f", {n_swap} with left / right swapped ({swap_list})" if swap_list else '') +
        (f"; {n_done} done before ({done_list}), skipped" if n_done else ''), flush=True)

    failed = 0
    with concurrent.futures.ProcessPoolExecutor(jobs) as pool:
        futures = {pool.submit(process, path, task, output, workdir, overwrite, path in swap, in_place): (path, task)
            for path, _, task in sorted(files, key=lambda f: (f[2], f[0]))}
        for k, future in enumerate(concurrent.futures.as_completed(futures), 1):
            path, task = futures[future]
            try:
                print(f"{k}/{len(files)} {future.result()}", flush=True)
                if in_place:
                    with done_list.open('a') as f:
                        f.write(path + '\n')
            except Exception as e:
                failed += 1
                print(f"{k}/{len(files)} {task}/{os.path.basename(path)}: FAILED {type(e).__name__}: {e}", flush=True)
    print(f"done: {len(files) - failed} ok, {failed} failed (rerun to retry; " +
        (f"done files in {done_list} are skipped)" if in_place else "files in the output are skipped)"))

# %%
if __name__ == "__main__":
    main()
