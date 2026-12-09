"""
Episode videos (15_export_episode_videos.py, <mp4>/<station>/<date>/<task>/episode_NNNNNN/) to episode
MCAP files (<mcap>/<station>/<date>/<task>/episode_NNNNNN.mcap) of the same session, one to one by the
time they cover. The two are numbered independently (the MCAP export drops episodes without poses,
the episode video export does not need them), so the same number is not the same episode.

Episode videos: their episodes from the session's logs of the video export (<mp4>/.../logs/:
11_trim_docking.log, 16_export_plan.log; numbered as the export numbered them: head videos in time
order, their episodes in order, the dropped ones left out), checked against report.json (frames per
episode).
MCAP files: the head video and its frame range per episode, from the MCAP export's plan
(<intermediate>/<station>/<date>/<task>/dataset_plan.pkl, process_station.py --intermediate; episode k =
episode_k.mcap), else from each MCAP file's 'source' metadata, else (MCAP files of earlier exports) its
time range (the head video's start time is in its demo folder name, the clock of the MCAP messages).
An episode video and an MCAP file match if they overlap in the same head video (the MCAP episode
can be trimmed a little: poses not valid at an edge); the largest overlap wins.
An episode video without an MCAP file: why, from the MCAP export's plan log (<mcap>/.../logs/
process_station.log, the --keep_gaps plan: e.g. no valid poses), or the session has no MCAP files yet.

Output: <output>_episodes.csv, every episode video of the sessions with its MCAP file (or why none);
with --sheet (a CSV with an episode video column, e.g. the mosaic URIs), <sheet name>_mcap.csv next to
<output>: the sheet with mcap_uri, match and note added.

python scripts_tag_tracking/map_mp4_mcap.py --sheet ~/Downloads/sindhu_day1.csv --sheet ~/Downloads/sindhu_day2.csv \\
    -o ~/mcap_map/sindhu
python scripts_tag_tracking/map_mp4_mcap.py --session station1/2026-11-24/task02 -o ~/mcap_map/s1
"""
# %%
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# %%
import collections
import concurrent.futures
import csv
import datetime
import io
import json
import pathlib
import pickle
import re
import subprocess
import click
from mcap.reader import make_reader
from report_episodes import S3File, list_mcaps
from report_yield import parse_logs, read_optional

FPS = 60000 / 1001
BUCKET = 's3://prod-mono-pipeline-v2-data/umi_data'
EPISODE_URI = re.compile(r'(station\d+)/(\d{4}-\d{2}-\d{2})/(task\d+)/(episode_\d{6})')


def demo_time(demo: str) -> float:
    """
    The start time (s, the MCAP clock) of a video from its demo folder name (demo_<serial>_2026.11.24_10.07.52.185750).
    """
    t = datetime.datetime.strptime(demo.split('_', 2)[-1], '%Y.%m.%d_%H.%M.%S.%f')
    return t.replace(tzinfo=datetime.timezone.utc).timestamp()


def mp4_episodes(folder: str) -> tuple:
    """
    The episode videos of a session: {episode_NNNNNN: (head demo, start s, end s in the head video, frames)},
    and a note (logs missing, or not matching report.json).
    """
    logs = {k: read_optional(f"{folder}/logs/{k}") or '' for k in ('11_trim_docking.log', '16_export_plan.log')}
    report = read_optional(f"{folder}/report.json")
    frames = {e['episode']: e.get('frames') for e in json.loads(report).get('episodes', [])} if report else {}
    if not logs['11_trim_docking.log']:
        return {}, f"no episode video logs in {folder}/logs/"
    parsed = parse_logs('', logs['11_trim_docking.log'], logs['16_export_plan.log'])
    out, number = dict(), 0
    # as 15_export_episode_videos.py numbered them: head videos in time order, their episodes in order
    for demo in sorted(parsed['heads'], key=lambda d: d.split('_', 2)[-1]):
        x = parsed['heads'][demo]
        for k in sorted(x['episodes']):
            if k in x['dropped']:
                continue
            a, b = x['episodes'][k]
            name = f"episode_{number:06d}"
            out[name] = (demo, a, b, frames.get(name))
            number += 1
    notes = list()
    if frames and set(frames) != set(out):
        notes.append(f"logs give {len(out)} episodes, report.json {len(frames)}")
    off = [n for n, (_, a, b, f) in out.items() if f and abs((b - a) * FPS - f) > 3]
    if off:
        notes.append(f"{len(off)} episodes' length not as in report.json ({', '.join(off[:3])})")
    return out, '; '.join(notes)


def mcap_episodes(session: str, mcap: str, intermediate: str) -> tuple:
    """
    The MCAP files of a session: {uri: (head demo or None, start, end)}: frames of the head video in
    seconds (plan, 'source' metadata) or absolute times (head demo None, earlier exports); and how.
    """
    files = {u: n for u, n, _ in list_mcaps(f"{mcap}/{session}/")}
    if not files:
        return {}, None
    raw = subprocess.run(['aws', 's3', 'cp', '--quiet', f"{intermediate}/{session}/dataset_plan.pkl", '-'],
        capture_output=True).stdout
    if raw:
        plan = pickle.loads(raw)
        if len(plan) == len(files):
            out = dict()
            for k, e in enumerate(plan):
                head = e['cameras'][-1]
                a, b = head['video_start_end']
                out[f"{mcap}/{session}/episode_{k:06d}.mcap"] = (pathlib.Path(head['video_path']).parent.name, a / FPS, b / FPS)
            if set(out) == set(files):
                return out, 'plan'

    def one(item):
        uri, size = item
        with S3File(uri, size) as stream:
            reader = make_reader(stream)
            meta = {m.name: m.metadata for m in reader.iter_metadata()}
            source, recording = meta.get('source'), meta.get('recording', {})
            if source:
                c = int(recording.get('n_cameras', 3)) - 1
                return uri, (source[f'camera{c}_source_video'], int(source[f'camera{c}_source_first_frame']) / FPS,
                    int(source[f'camera{c}_source_end_frame']) / FPS)
            end = reader.get_summary().statistics.message_end_time / 1e9
            duration = int(recording['episode_length']) / float(recording['video_fps'])
            return uri, (None, end - duration, end)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        out = dict(pool.map(one, files.items()))
    return out, 'source metadata' if all(v[0] for v in out.values()) else 'time range'


def mcap_drops(session: str, mcap: str) -> dict:
    """
    The episodes the MCAP export's plan dropped: {head demo: [(start, end, reason)]}, from the last run in
    <mcap>/<session>/logs/process_station.log (its --keep_gaps plan if there is one).
    """
    log = read_optional(f"{mcap}/{session}/logs/process_station.log") or ''
    last = log.rsplit('\n===== ', 1)[-1]
    if '--keep_gaps' in last:
        last = last.split('--keep_gaps', 1)[1]
    drops, head = collections.defaultdict(list), None
    for line in last.splitlines():
        m = re.match(r'^(demo_\S+): \d+ frames, ', line)
        if m:
            head = m.group(1)
            continue
        m = re.match(r'^\s+episode \d+ \(([\d.]+)-([\d.]+)s\): dropped, (.+)$', line)
        if m and head:
            drops[head].append((float(m.group(1)), float(m.group(2)), m.group(3).strip()))
    return drops


def overlap(a0, a1, b0, b1) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def map_session(session: str, mp4: str, mcap: str, intermediate: str) -> list:
    """
    One row per episode video of the session with its MCAP file (or why none).
    """
    station, date, task = session.split('/')
    videos, note = mp4_episodes(f"{mp4}/{session}")
    mcaps, how = mcap_episodes(session, mcap, intermediate)
    drops = mcap_drops(session, mcap) if mcaps else {}
    rows, used = list(), dict()
    for name, (demo, a, b, frames) in videos.items():
        best, best_o = None, 0.0
        for uri, (head, c, d) in mcaps.items():
            if head is None:
                t0 = demo_time(demo)
                o = overlap(t0 + a, t0 + b, c, d)
            else:
                o = overlap(a, b, c, d) if head == demo else 0.0
            if o > best_o:
                best, best_o = uri, o
        row = {'station': station, 'date': date, 'task': task, 'mp4_episode': name,
            'mp4_dir': f"{mp4}/{session}/{name}/", 'head_video': demo, 'mp4_start_s': f"{a:.2f}", 'mp4_end_s': f"{b:.2f}",
            'mp4_frames': frames or '', 'mcap_uri': '', 'mcap_start_s': '', 'mcap_end_s': '', 'overlap': '', 'match': '', 'note': note}
        if best and best_o >= 0.5 * min(b - a, mcaps[best][2] - mcaps[best][1]):
            head, c, d = mcaps[best]
            if head is None:
                c, d = c - demo_time(demo), d - demo_time(demo)
            row.update(mcap_uri=best, mcap_start_s=f"{c:.2f}", mcap_end_s=f"{d:.2f}",
                overlap=f"{best_o / (b - a):.0%}", match=how)
            if best in used:
                row['note'] = '; '.join(x for x in (note, f"same MCAP file as {used[best]}") if x)
            used.setdefault(best, name)
        elif not mcaps:
            row.update(match='none', note='; '.join(x for x in (note, 'no MCAP files for this session yet') if x))
        else:
            why = [r for c, d, r in drops.get(demo, []) if overlap(a, b, c, d) > 0.5 * (b - a)]
            row.update(match='none', note='; '.join(x for x in (note, f"no MCAP: {why[0]}" if why else
                'no MCAP file for this episode (dropped by the MCAP export)') if x))
        rows.append(row)
    return rows


@click.command()
@click.option('--sheet', 'sheets', multiple=True, help='CSV with an episode video column (s3 URI of a file in its episode_NNNNNN/ folder)')
@click.option('--session', 'sessions', multiple=True, help='station/date/task (also with --sheet: added)')
@click.option('--mp4', default=f"{BUCKET}/industrial_data_mp4", help='Episode video prefix')
@click.option('--mcap', default=f"{BUCKET}/industrial_data", help='Episode MCAP prefix')
@click.option('--intermediate', default=f"{BUCKET}/industrial_data_intermediate", help='process_station.py --intermediate prefix')
@click.option('-o', '--output', required=True, help='Output prefix: <output>_episodes.csv, sheets as <output dir>/<sheet>_mcap.csv')
def main(sheets, sessions, mp4, mcap, intermediate, output):
    output = pathlib.Path(os.path.expanduser(output))
    output.parent.mkdir(parents=True, exist_ok=True)
    wanted = set(sessions)
    tables = list()
    for path in sheets:
        rows = list(csv.DictReader(open(os.path.expanduser(path), newline='')))
        column = next((k for k in rows[0] if any(EPISODE_URI.search(r[k] or '') for r in rows)), None)
        assert column, f"{path}: no column with episode video URIs"
        for r in rows:
            m = EPISODE_URI.search(r[column] or '')
            if m:
                wanted.add('/'.join(m.groups()[:3]))
        tables.append((path, rows, column))
    assert wanted, '--sheet or --session'
    print(f"{len(wanted)} sessions", flush=True)
    mapping = list()
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        for rows in pool.map(lambda s: map_session(s, mp4, mcap, intermediate), sorted(wanted)):
            mapping += rows
            if rows:
                r = rows[0]
                n = sum(1 for x in rows if x['mcap_uri'])
                print(f"{r['station']}/{r['date']}/{r['task']}: {len(rows)} episode videos, {n} with an MCAP file "
                    f"({rows[0]['match'] or 'none'})", flush=True)
    path = pathlib.Path(f"{output}_episodes.csv")
    with path.open('w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(mapping[0]))
        w.writeheader()
        w.writerows(mapping)
    print(f"saved {path}: {len(mapping)} episode videos, {sum(1 for x in mapping if x['mcap_uri'])} with an MCAP file")
    index = {(r['station'], r['date'], r['task'], r['mp4_episode']): r for r in mapping}
    for sheet, rows, column in tables:
        counts = collections.Counter()
        for r in rows:
            m = EPISODE_URI.search(r[column] or '')
            x = index.get(m.groups()) if m else None
            if x is None:
                r.update(mcap_uri='', match='', note='no episode video URI' if not m else 'episode video not found in the logs')
            else:
                r.update(mcap_uri=x['mcap_uri'], match=x['match'], note=x['note'])
            counts['no URI' if not m else 'with MCAP' if r['mcap_uri'] else 'no MCAP'] += 1
        out = output.parent.joinpath(f"{pathlib.Path(sheet).stem}_mcap.csv")
        with out.open('w', newline='') as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        print(f"saved {out}: " + ', '.join(f"{n} {k}" for k, n in counts.most_common()))


if __name__ == '__main__':
    main()
