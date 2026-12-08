"""
Segment each continuous head camera take into episodes, before tag tracking
(umi.tag_tracking.episodes.segment_take, rules in umi.tag_tracking.wrist_events):
docked (both wrist IMUs still, head sees both cubes at the dock tags)
-> bang -> task -> bang -> docked. A bang: spikes in both wrist IMUs at once,
with the click in the head camera audio, not at the dock.
Diagnostic: per wrist video, its audio clock against the head audio from the
bang clicks (umi.tag_tracking.wrist_events.click_offset, wrist_clock_line);
not applied (GoPro audio is not locked to the video), the wrist clocks are
corrected from motion by 03s_sync_wrists.py.
Settings: the 'episodes' section of the tag tracking config.

Requires: wrist demos/*/imu_data.json (01_extract_gopro_imu.py),
audio_sync_offsets.json (06a_estimate_audio_sync.py),
head demos/*/tag_corners.pkl (00_detect_tag_corners.py).
Fails if <session>/sync_offsets.json (slate sync, 00q_decode_slate.py) exists: get_session_videos
would use it instead of the audio sync.
Writes <session>/tag_tracking/episodes.json, times in seconds of each head video:
{
  "parameters": {...},
  "videos": {
    "<head video dir>": {
      "episodes": [{"start", "end", "active_start", "active_end", "n_bangs",
                    "audio_clock": {"<wrist video dir>": {"gripper", "offset_ms", "residual_ms",
                                    "bang_offsets_ms"} or null}}, ...],
      "rejected": [{"active_start", "active_end", "status", "n_bangs"}, ...],
      "idle": [{"start", "end", "n_docked_frames", "idle"}, ...],
      "bangs": [...], "bang_strengths": [...], "bang_wrist_dt_ms": [...],
      "audio_clock": {"<wrist video dir>": {"gripper", "offset_ms", "drift_ms_per_min",
                     "n_bangs", "n_used", "n_inliers", "residual_ms", "bangs": [...]} or null},
      "audio_lag", "n_lag_pairs", "n_clicks"
    }
  }
}
Plots and per-bang details: scripts_tag_tracking/check_wrist_events.py.

QR slate (episodes.boundary: slate, docs/qr_slate_spec.md): instead of all the above, the episodes
come from tag_tracking/slate.json (00q_decode_slate.py) only (umi.tag_tracking.episodes.segment_slate):
the separator QR codes seen in any video give the episodes in slate time, each placed in the head
video whose clock line covers it; no wrist IMU, audio or tag corners read. Every episode gets its
task interval ("task_start", "task_end" from the separator's start / end keypress, so
03t_trim_docking.py is not run), "start" / "end" = task -/+ slate_pad_sec, and "episode_id",
"task_id", "slate_sid", "slate_residual_ms"; "n_bangs" 0, "audio_clock" {}, "idle" and "bangs" [];
"rejected" with the status discard, unseen_end, no_slate_line, spans_videos (and "episode_id",
"task_id", "slate_sid"); per head video "slate_lines" (its clock lines per SID); top level
"unplaced": episodes / problems (missing, conflict) not in any head video.
The video start times come from sync_offsets.json (00q_decode_slate.py, the slate clock), not from
audio_sync_offsets.json.

python scripts_tag_tracking/00b_segment_episodes.py -i data_workspace/session -c umi_calib/tag_tracking.yaml
"""
# %%
import sys
import os

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
sys.path.append(ROOT_DIR)
os.chdir(ROOT_DIR)

# %%
import json
import pathlib
import click
import numpy as np
from umi.tag_tracking.config import load_tag_tracking_config
from umi.tag_tracking.session import get_session_videos, overlapping, gripper_heads, SLATE_OFFSETS_FILE
from umi.tag_tracking.episodes import segment_take, segment_slate


def mmss(t):
    return f"{int(t // 60):02d}:{t % 60:04.1f}"


def take_inputs(config):
    """
    Gripper names (robot order), cube tags, wrist serials, dock tags.
    """
    names = [name for _, name in sorted((b['robot_index'], name)
        for name, b in config['bodies'].items() if 'gripper_camera' in b)]
    dock_tags = config['episodes']['dock_tags']
    return {
        'names': names,
        'cube_tags': [config['bodies'][name]['tags'] for name in names],
        'serials': [config['bodies'][name]['gripper_camera'] for name in names],
        'dock_tags': dock_tags
    }


def print_summary(name, result):
    episodes = result['episodes']
    durations = [e['end'] - e['start'] for e in episodes]
    lag = result['audio_lag']
    print(f"{name}: {len(episodes)} episodes"
        + (f" ({min(durations):.1f}-{max(durations):.1f}s, total {sum(durations):.0f}s)" if durations else '')
        + f", {sum(p['idle'] for p in result['idle'])} idle periods, {len(result['bangs'])} bangs, "
        f"{len(result['rejected'])} rejected stretches; wrist IMU to head audio lag "
        + (f"{lag * 1000:.0f} ms {result['audio_lag_drift_ms_per_min']:+.2f} ms/min ({result['n_lag_pairs']} pairs)"
            if lag is not None else "not estimated")
        + f"; wrist-to-wrist {result['wrist_dt_ms'][0]:+.1f} ms {result['wrist_dt_ms'][1]:+.2f} ms/min")
    for wrist_name, line in result.get('audio_clock', dict()).items():
        print(f"  audio clock (diagnostic) {wrist_name}: " + ('no clock line (fewer than 2 bangs matched)' if line is None else
            f"{line['offset_ms']:+.1f} ms {line['drift_ms_per_min']:+.2f} ms/min from {line['n_inliers']} of "
            f"{line['n_bangs']} bangs ({line['n_bangs'] - line['n_used']} correlated below the threshold, "
            f"{line['n_used'] - line['n_inliers']} outliers), residual RMS {line['residual_ms']:.2f} ms"
            + ('' if 'imu_to_audio' not in line else "; own IMU spike to own audio click {:+.1f} ms {:+.2f} ms/min "
                "(residual RMS {:.1f} ms, {} bangs)".format(line['imu_to_audio']['offset_ms'],
                line['imu_to_audio']['drift_ms_per_min'], line['imu_to_audio']['residual_ms'],
                line['imu_to_audio']['n_inliers']))))
    bangs = np.array(result['bangs'])
    raw_dt, corrected_dt = list(), list()
    for k, e in enumerate(episodes):
        sync = e.get('audio_clock', dict())
        items = [name.split('_')[1][-6:] + ' ' + ('none' if x is None else '{:+.1f} ms (bangs {})'.format(
            x['offset_ms'], ' '.join('{:+.1f}'.format(v) for v in x['bang_offsets_ms']) or '-'))
            for name, x in sync.items()]
        print(f"  episode {k + 1}: {mmss(e['start'])}-{mmss(e['end'])} ({e['end'] - e['start']:.1f}s, {e['n_bangs']} bangs)"
            + (f"; audio clock {', '.join(items)}" if items else ''))
        # cross-check: wrist-to-wrist IMU spike time difference before / after the correction
        offsets = {x['gripper']: x['offset_ms'] for x in sync.values() if x is not None}
        if len(offsets) == 2:
            for j in np.flatnonzero((bangs >= e['start']) & (bangs <= e['end'])):
                raw_dt.append(result['bang_wrist_dt_ms'][j])
                corrected_dt.append(result['bang_wrist_dt_ms'][j] + offsets[1] - offsets[0])
    if raw_dt:
        print(f"  wrist-to-wrist IMU spike difference at the bangs, {len(raw_dt)} bangs: "
            f"audio sync only {np.min(raw_dt):+.1f} to {np.max(raw_dt):+.1f} ms (std {np.std(raw_dt):.1f}), "
            f"with the audio clock lines {np.min(corrected_dt):+.1f} to {np.max(corrected_dt):+.1f} ms "
            f"(std {np.std(corrected_dt):.1f}); a constant remainder is the cameras' fixed IMU timing difference")
    for r in result['rejected']:
        print(f"  rejected {mmss(r['active_start'])}-{mmss(r['active_end'])}: {r['status']}")
    for p in result['idle']:
        if not p['idle']:
            print(f"  both still, head did not see the dock: {mmss(p['start'])}-{mmss(p['end'])}")


def print_slate_summary(name, result):
    """
    A head video's slate episodes: the episode lines as 03t_trim_docking.py prints them (report_yield.py
    reads both), rejected lines as for segment_take.
    """
    episodes = result['episodes']
    durations = [e['task_end'] - e['task_start'] for e in episodes]
    lines = result.get('slate_lines', dict())
    print(f"{name}: {len(episodes)} episodes"
        + (f" ({min(durations):.1f}-{max(durations):.1f}s, total {sum(durations):.0f}s)" if durations else '')
        + f", {len(result['rejected'])} rejected stretches; slate clock lines: "
        + (', '.join(f"{sid} {mmss(x['first'])}-{mmss(x['last'])} residual {x['residual_ms']:.1f} ms"
            for sid, x in lines.items()) or 'none'))
    for k, e in enumerate(episodes):
        print(f"  episode {k + 1} {mmss(e['start'])}-{mmss(e['end'])}: task {mmss(e['task_start'])}-{mmss(e['task_end'])} "
            f"({e['task_end'] - e['task_start']:.1f}s; slate {e['slate_sid']} episode {e['episode_id']}, task {e['task_id']})")
    for r in result['rejected']:
        print(f"  rejected {mmss(r['active_start'])}-{mmss(r['active_end'])}: {r['status']}; "
            f"slate {r['slate_sid']} episode {r['episode_id']}, task {r['task_id']}")


def segment_session_slate(session, config, videos):
    """
    Episodes from tag_tracking/slate.json (episodes.boundary: slate); returns (videos, unplaced).
    """
    slate_path = session.joinpath('tag_tracking', 'slate.json')
    assert slate_path.is_file(), f"episodes boundary slate: no {slate_path}, run 00q_decode_slate.py first"
    slate = json.load(slate_path.open('r'))
    serials = [b['gripper_camera'] for b in config['bodies'].values() if 'gripper_camera' in b]
    heads = gripper_heads(videos, config['head_camera'], serials)
    missing = [h['name'] for h in heads if h['name'] not in slate['videos']]
    if missing:
        print(f"WARNING not in slate.json (no slate clock line, no episodes): {', '.join(missing)}; rerun 00q_decode_slate.py")
    params = {k: config['episodes'][k] for k in ('slate_pad_sec', 'slate_max_extrapolate_sec')}
    result = segment_slate(slate, {h['name']: float(h['n_frames'] / h['fps']) for h in heads}, params)
    for name, x in result['videos'].items():
        print_slate_summary(name, x)
    for u in result['unplaced']:
        when = '' if u['tau_start'] is None else f" at slate time {u['tau_start'] / 1e3:.1f}" + \
            ('' if u['tau_end'] is None else f"-{u['tau_end'] / 1e3:.1f}") + ' s'
        print(f"not in any head video: slate {u['slate_sid']} episode {u['episode_id']}{when}: {u['status']}")
    n = sum(len(x['episodes']) for x in result['videos'].values())
    total = sum(e['task_end'] - e['task_start'] for x in result['videos'].values() for e in x['episodes'])
    print(f"slate: {n} episodes in {len(result['videos'])} head videos (total {total:.0f}s), "
        f"{sum(len(x['rejected']) for x in result['videos'].values())} rejected, {len(result['unplaced'])} not placed")
    return result['videos'], result['unplaced']


# %%
@click.command()
@click.option('-i', '--input', required=True, help='Session directory')
@click.option('-c', '--config', required=True, help='Tag tracking config yaml')
def main(input, config):
    session = pathlib.Path(os.path.expanduser(input)).absolute()
    config = load_tag_tracking_config(config)
    assert 'episodes' in config, "tag tracking config needs an episodes section"
    slate_offsets = session.joinpath(SLATE_OFFSETS_FILE)
    if config['episodes']['boundary'] != 'slate' and slate_offsets.is_file():
        raise click.ClickException(f"{SLATE_OFFSETS_FILE} (slate) present but episodes.boundary is not slate: "
            f"delete it or set boundary: slate ({slate_offsets})")
    videos = get_session_videos(session)
    output = session.joinpath('tag_tracking', 'episodes.json')
    if config['episodes']['boundary'] == 'slate':
        results, unplaced = segment_session_slate(session, config, videos)
        json.dump({'parameters': config['episodes'], 'videos': results, 'unplaced': unplaced}, output.open('w'), indent=2)
        print(f"Saved to {output}")
        return
    params = {k: v for k, v in config['episodes'].items() if k not in ('dock_tags', 'max_gap_sec', 'dock_exit_distance', 'fixed_trim_sec')}
    inputs = take_inputs(config)

    results = dict()
    for head in gripper_heads(videos, config['head_camera'], inputs['serials']):
        gripper_wrists = [overlapping(videos, head, serial) for serial in inputs['serials']]
        result = segment_take(head, gripper_wrists, inputs['cube_tags'], inputs['dock_tags'],
            config['tag_sizes'], config['cameras'][config['head_camera']], params)
        result.pop('diagnostics')
        results[head['name']] = result
        print_summary(head['name'], result)

    output.parent.mkdir(parents=True, exist_ok=True)
    json.dump({'parameters': config['episodes'], 'videos': results}, output.open('w'), indent=2)
    print(f"Saved to {output}")

# %%
if __name__ == "__main__":
    main()
