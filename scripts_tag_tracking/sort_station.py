"""
Sort every recording day of a station (or of several) into sessions: sort_recordings.py per day.

A station folder holds one folder per day, named YYYY-MM-DD, each with head/, left/, right/ as
uploaded from the cameras (other folders, e.g. industrial_data/, are not days). Per day, files in
<workdir>/<station>/<date>/: inventory.json, tasks.yaml and sort.log (sort_recordings.py output).

1. Propose (default): sort_recordings.py --save --propose for every day without a tasks.yaml yet,
   so a rerun continues where a stopped one ended and never overwrites a reviewed tasks.yaml
   (--redo: propose again). At the end, per day: tasks, recordings left out, unreadable videos.
2. Check / edit the tasks.yaml files (as for one day, README step 0).
3. Build (--build): sort_recordings.py --tasks for every day with a tasks.yaml, sessions in
   <output>/<date>/<task>/raw_videos/ (default output: <station>/industrial_data), the layout
   process_station.py and the exports expect. Videos already there are skipped.

A day that fails does not stop the others; its log says why.

python scripts_tag_tracking/sort_station.py s3://my-bucket/UMI_Collection/station3 -w ~/umi_data/sort
python scripts_tag_tracking/sort_station.py s3://my-bucket/UMI_Collection/station3 -w ~/umi_data/sort --build
python scripts_tag_tracking/sort_station.py s3://my-bucket/UMI_Collection/station1 s3://my-bucket/UMI_Collection/station3 \\
    -w ~/umi_data/sort --days 2026-11-20,2026-11-21
python scripts_tag_tracking/sort_station.py s3://my-bucket/UMI_Collection/station1 -w ~/umi_data/sort --since 2026-11-25
"""
# %%
import sys
import os

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(ROOT_DIR)

# %%
import json
import pathlib
import re
import subprocess
from typing import List, Optional
import click
import yaml

SORT = os.path.join(ROOT_DIR, 'scripts_tag_tracking', 'sort_recordings.py')
DAY = re.compile(r'\d{4}-\d{2}-\d{2}')


def list_days(station: str) -> List[str]:
    """
    The day folders (YYYY-MM-DD) of a station folder, local or s3://, in date order.
    """
    if station.startswith('s3://'):
        bucket, _, prefix = station[len('s3://'):].partition('/')
        prefix = prefix.rstrip('/') + '/'
        out = subprocess.run(['aws', 's3api', 'list-objects-v2', '--bucket', bucket, '--prefix', prefix,
            '--delimiter', '/', '--query', 'CommonPrefixes[].Prefix', '--output', 'json'],
            check=True, capture_output=True, text=True).stdout
        names = [p[len(prefix):].rstrip('/') for p in (json.loads(out) or [])]
    else:
        names = [p.name for p in pathlib.Path(os.path.expanduser(station)).iterdir() if p.is_dir()]
    return sorted(n for n in names if DAY.fullmatch(n))


def station_name(station: str) -> str:
    return station.rstrip('/').split('/')[-1]


def run_logged(cmd: List[str], log_path: pathlib.Path) -> int:
    """
    Run a command, its output to the log only (sort_recordings.py prints every video); returns the return code.
    """
    with open(log_path, 'w') as log:
        log.write('$ ' + ' '.join(cmd) + '\n')
        log.flush()
        return subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT_DIR).returncode


def tasks_summary(tasks_yaml: pathlib.Path) -> str:
    """
    Tasks, recordings left out and unreadable videos of a tasks.yaml, for the summary.
    """
    text = tasks_yaml.read_text()
    tasks = yaml.safe_load(text) or {}
    lines = text.splitlines()
    left_out = 0
    if '# left out:' in lines:
        left_out = sum(1 for l in lines[lines.index('# left out:') + 1:] if l.startswith('#   recording'))
    unreadable = sum(1 for l in lines if 'unreadable' in l)
    return f"{len(tasks)} tasks, {left_out} recordings left out" + (f", {unreadable} unreadable" if unreadable else '')


def propose_day(station: str, day: str, out_dir: pathlib.Path, redo: bool, options: List[str]) -> str:
    tasks_yaml = out_dir.joinpath('tasks.yaml')
    if tasks_yaml.exists() and not redo:
        return 'kept (tasks.yaml exists): ' + tasks_summary(tasks_yaml)
    out_dir.mkdir(parents=True, exist_ok=True)
    code = run_logged([sys.executable, SORT, f"{station.rstrip('/')}/{day}",
        '--save', str(out_dir.joinpath('inventory.json')), '--propose', str(tasks_yaml)] + options,
        out_dir.joinpath('sort.log'))
    if code != 0:
        return f"FAILED (see {out_dir.joinpath('sort.log')})"
    return 'proposed: ' + tasks_summary(tasks_yaml)


def build_day(station: str, day: str, out_dir: pathlib.Path, output: str) -> str:
    tasks_yaml = out_dir.joinpath('tasks.yaml')
    if not tasks_yaml.exists():
        return 'no tasks.yaml (propose first)'
    sessions = f"{output.rstrip('/')}/{day}"
    code = run_logged([sys.executable, SORT, f"{station.rstrip('/')}/{day}", '--tasks', str(tasks_yaml),
        '-o', sessions], out_dir.joinpath('build.log'))
    if code != 0:
        return f"FAILED (see {out_dir.joinpath('build.log')})"
    return f"built {len(yaml.safe_load(tasks_yaml.read_text()) or {})} sessions in {sessions}"


# %%
@click.command()
@click.argument('stations', nargs=-1, required=True)  # station folders (local or s3://) with the day folders
@click.option('-w', '--workdir', required=True, help='Local folder for <station>/<date>/ inventory.json, tasks.yaml, logs')
@click.option('--days', default=None, help='Comma separated days (YYYY-MM-DD), default all')
@click.option('--since', default=None, help='Only days from this one on (YYYY-MM-DD, included)')
@click.option('--build', is_flag=True, default=False, help='Build the sessions from the tasks.yaml files')
@click.option('-o', '--output', default=None,
    help='--build: sessions folder, <output>/<date>/<task>/ (default <station>/industrial_data; one station only)')
@click.option('--redo', is_flag=True, default=False, help='Propose again for days that have a tasks.yaml')
@click.option('--take_sec', type=float, default=60.0, help='Recordings at least this long are takes (sort_recordings.py)')
@click.option('--min_sec', type=float, default=5.0, help='Videos shorter than this are flagged (sort_recordings.py)')
@click.option('-j', '--jobs', type=int, default=8, help='Videos read in parallel per day (sort_recordings.py)')
@click.option('--clip_timeout', type=float, default=300.0,
    help='A short clip not read in this many seconds is tried again (sort_recordings.py)')
def main(stations, workdir, days, since, build, output, redo, take_sec, min_sec, jobs, clip_timeout):
    assert not (output and len(stations) > 1), "-o with one station only (default: <station>/industrial_data)"
    workdir = pathlib.Path(os.path.expanduser(workdir)).absolute()
    wanted: Optional[set] = set(days.split(',')) if days else None
    assert since is None or DAY.fullmatch(since), f"--since {since}: not YYYY-MM-DD"
    options = ['--take_sec', str(take_sec), '--min_sec', str(min_sec), '-j', str(jobs), '--clip_timeout', str(clip_timeout)]

    plan = list()
    for station in stations:
        found = list_days(station)
        if wanted:
            missing = sorted(wanted - set(found))
            if missing:
                print(f"{station}: no day folder {', '.join(missing)}")
            found = [d for d in found if d in wanted]
        if since:
            found = [d for d in found if d >= since]
        print(f"{station}: {len(found)} days" + (f" ({found[0]} .. {found[-1]})" if found else ''))
        plan += [(station, d) for d in found]

    results = list()
    for k, (station, day) in enumerate(plan):
        out_dir = workdir.joinpath(station_name(station), day)
        print(f"[{k + 1}/{len(plan)}] {station_name(station)} {day} ...", flush=True)
        if build:
            status = build_day(station, day, out_dir, output or f"{station.rstrip('/')}/industrial_data")
        else:
            status = propose_day(station, day, out_dir, redo, options)
        print(f"  {status}", flush=True)
        results.append((station_name(station), day, status))

    print('\nSummary:')
    for name, day, status in results:
        print(f"  {name} {day}: {status}")
    if not build and results:
        print(f"\nCheck / edit the tasks.yaml files in {workdir}/<station>/<date>/, then rerun with --build.")
    if any(s.startswith('FAILED') for _, _, s in results):
        sys.exit(1)


# %%
if __name__ == "__main__":
    main()
