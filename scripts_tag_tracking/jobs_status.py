"""
Progress of process_station.py runs, from S3 only (no login on the boxes): per session of a jobs
yaml its state, the box running it, the step and the newest pipeline log's last line, how long
ago it was updated, and the yield of the finished ones; then a summary per box and in total.

States: done; running (status.json updated in the last --stale_min minutes); STOPPED (running
but not updated since: the run ended without finishing, e.g. its terminal was closed; run the
same process_station.py command again, finished sessions are skipped); failed / skipped (the
reason); interrupted (a log but no status and not finished: a run before status.json existed
stopped); waiting (not started).
Read: <upload>/<session>/logs/status.json (process_station.py writes it while the session
runs), else <upload>/<session>/logs/process_station.log.

python scripts_tag_tracking/jobs_status.py --jobs example/tag_tracking/process_jobs_mcap_from_mp4.yaml
    [--job_range 2-3,9] [--watch 60]
"""
# %%
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# %%
import concurrent.futures
import json
import re
import time
import click
import yaml
import process_station as ps

YIELD = re.compile(r'(\d+) episodes, ([\d.]+)s of ([\d.]+)s used')


def episode_yield(text):
    """
    (episodes, seconds) of a plan yield line, or None.
    """
    m = YIELD.search(text or '')
    return (int(m.group(1)), float(m.group(2))) if m else None


def session_state(logs_url: str, now: float, stale_min: float) -> dict:
    """
    One session's state from its status.json, else its process_station.log.
    """
    text = ps.fetch_log(logs_url + ps.STATUS_FILE)
    status = None
    if text:
        try:
            status = json.loads(text)
        except ValueError:
            status = None
    if status:
        age = (now - status.get('updated', 0)) / 60
        state = status.get('state')
        row = {'host': status.get('host'), 'age_min': age, 'step': status.get('step'),
            'log': status.get('log'), 'progress': status.get('progress'),
            'minutes': (status.get('updated', now) - status.get('started', now)) / 60}
        if state == 'running':
            row['state'] = 'running' if age <= stale_min else 'STOPPED'
        elif state == 'done':
            row.update(state='done', yield_=episode_yield(status.get('yield')))
        else:
            row.update(state=state, detail=status.get('failed'))
        return row
    log = ps.fetch_log(logs_url + 'process_station.log')
    if not log:
        return {'state': 'waiting'}
    last = log.rsplit('\n===== ', 1)[-1]
    if ps.session_done(log):
        found = [episode_yield(l) for l in last.splitlines() if episode_yield(l) and re.match(r'\s*\d+ episodes, ', l)]
        return {'state': 'done', 'yield_': found[-1] if found else None}
    reason = [l for l in last.splitlines() if 'failed, see' in l or l.startswith('AssertionError')]
    if reason:
        return {'state': 'failed', 'detail': reason[-1].split('AssertionError: ')[-1][:150]}
    return {'state': 'interrupted'}


def collect(entries: list, numbers: list, stale_min: float) -> list:
    rows, now = list(), time.time()
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        futures = list()
        for k, e in zip(numbers, entries):
            job = {'upload': e.get('upload'), 'mp4': None, 'sessions': e['sessions'], 'date': e.get('date')}
            for task in e.get('tasks') or []:
                url = ps.logs_url_of(job, task)
                futures.append(((k, e.get('name', e['sessions']), task), pool.submit(session_state, url, now, stale_min)))
        for key, f in futures:
            rows.append(dict(zip(('job', 'name', 'task'), key), **f.result()))
    return rows


def report(rows: list) -> str:
    out = list()
    order = {'running': 0, 'STOPPED': 1, 'failed': 2, 'crashed': 2, 'skipped': 3, 'interrupted': 4, 'waiting': 5, 'done': 6}
    out.append(f"{'#':>3} {'session':<32} {'state':<11} {'box':<16} {'updated':>8}  detail")
    for r in rows:
        if r['state'] == 'done':
            y = r.get('yield_')
            detail = f"{y[0]} episodes, {y[1] / 60:.1f} min" if y else ''
        elif r['state'] in ('running', 'STOPPED'):
            detail = f"{r.get('step')} | {r.get('log') or ''}: {r.get('progress') or ''}"[:150]
        else:
            detail = r.get('detail') or ''
        age = f"{r['age_min']:.0f} min" if r.get('age_min') is not None and r['state'] != 'done' else ''
        out.append(f"{r['job']:>3} {r['name'] + ' ' + r['task']:<32} {r['state']:<11} {r.get('host') or '':<16} "
            f"{age:>8}  {detail}")
    counts = {s: sum(r['state'] == s for r in rows) for s in sorted({r['state'] for r in rows}, key=lambda s: order.get(s, 9))}
    done = [r['yield_'] for r in rows if r['state'] == 'done' and r.get('yield_')]
    out.append('')
    out.append(f"{len(rows)} sessions: " + ', '.join(f"{n} {s}" for s, n in counts.items()))
    out.append(f"done: {sum(y[0] for y in done)} episodes, {sum(y[1] for y in done) / 3600:.2f} h")
    boxes = sorted({r['host'] for r in rows if r['state'] in ('running', 'STOPPED') and r.get('host')})
    for b in boxes:
        for r in rows:
            if r.get('host') == b and r['state'] in ('running', 'STOPPED'):
                out.append(f"  {b}: {r['state']} {r['name']} {r['task']} ({r.get('minutes', 0):.0f} min in, "
                    f"updated {r['age_min']:.0f} min ago), {r.get('step')}")
    return '\n'.join(out)


@click.command()
@click.option('--jobs', 'jobs_yaml', required=True, help='The jobs yaml of the process_station.py runs')
@click.option('--job_range', default=None, help='Only these entries (as process_station.py --job_range)')
@click.option('--stale_min', type=float, default=10.0,
    help='A running session not updated for this long is shown as STOPPED (status.json is updated every minute)')
@click.option('--watch', type=float, default=0, help='Refresh every this many seconds (Ctrl-C to stop)')
def main(jobs_yaml, job_range, stale_min, watch):
    entries = yaml.safe_load(open(os.path.expanduser(jobs_yaml), 'r'))
    numbers = list(range(1, len(entries) + 1))
    if job_range:
        selected = ps.select_jobs(entries, job_range)
        numbers = [entries.index(e) + 1 for e in selected]
        entries = selected
    while True:
        text = report(collect(entries, numbers, stale_min))
        if watch:
            print('\033[2J\033[H' + time.strftime('%H:%M:%S') + f'  (every {watch:.0f} s, Ctrl-C to stop)\n', flush=True)
        print(text, flush=True)
        if not watch:
            break
        time.sleep(watch)


if __name__ == '__main__':
    main()
