"""
scripts_tag_tracking/process_station.py cleanup: deletes the local videos and MCAP files
only when every MCAP file is on S3 with the same size; keeps everything else.

python tests/test_process_station.py
"""
import sys
import os
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts_tag_tracking'))

import pathlib
import tempfile
import time
import process_station

# no S3 in the tests: no session finished before unless a test says so
process_station.fetch_log = lambda url: None
posted = list()
process_station.put_text = lambda url, text: posted.append((url, text)) or True


def make_session(root: pathlib.Path) -> pathlib.Path:
    s = root.joinpath('task01')
    for d in ['raw_videos/gripper_calibration', 'demos/demo_A', 'demos/gripper_calibration_A', 'dataset_mcap',
            'tag_tracking', 'logs']:
        s.joinpath(d).mkdir(parents=True)
    s.joinpath('demos/demo_A/raw_video.mp4').write_bytes(b'v' * 100)
    s.joinpath('demos/demo_A/tag_corners.pkl').write_bytes(b'x')
    s.joinpath('demos/gripper_calibration_A/raw_video.mp4').write_bytes(b'v' * 50)
    s.joinpath('raw_videos/GX01.MP4').symlink_to('../demos/demo_A/raw_video.mp4')
    s.joinpath('raw_videos/gripper_calibration/GX02.MP4').symlink_to('../../demos/gripper_calibration_A/raw_video.mp4')
    s.joinpath('raw_videos/pairs.csv').write_text('type\n')
    s.joinpath('dataset_mcap/episode_000000.mcap').write_bytes(b'm' * 10)
    s.joinpath('dataset_mcap/episode_000001.mcap').write_bytes(b'm' * 20)
    s.joinpath('dataset_plan.pkl').write_bytes(b'p')
    return s


def test_cleanup():
    with tempfile.TemporaryDirectory() as tmp:
        s = make_session(pathlib.Path(tmp))
        # one MCAP file missing on S3: nothing deleted
        process_station.s3_sizes = lambda url: {'episode_000000.mcap': 10}
        assert 'skipped' in process_station.cleanup(s, 's3://b/x/task01')
        # a size differs: nothing deleted
        process_station.s3_sizes = lambda url: {'episode_000000.mcap': 10, 'episode_000001.mcap': 19}
        assert 'skipped' in process_station.cleanup(s, 's3://b/x/task01')
        assert s.joinpath('demos/demo_A/raw_video.mp4').is_file() and len(list(s.rglob('*.mcap'))) == 2
        # all there: videos, raw_videos entries and MCAP files deleted, the rest kept
        process_station.s3_sizes = lambda url: {'episode_000000.mcap': 10, 'episode_000001.mcap': 20, 'other': 1}
        done = process_station.cleanup(s, 's3://b/x/task01')
        assert 'deleted 2 videos, 2 raw_videos entries, 2 MCAP files' in done, done
        assert not list(s.rglob('*.mp4')) and not list(s.rglob('*.MP4')) and not list(s.rglob('*.mcap'))
        for kept in ['raw_videos/pairs.csv', 'demos/demo_A/tag_corners.pkl', 'dataset_plan.pkl']:
            assert s.joinpath(kept).is_file(), kept
        # nothing local any more: skipped, not an error
        assert 'skipped' in process_station.cleanup(s, 's3://b/x/task01')


def test_station_job():
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp, 'station3', 'industrial_data')
        for t in ['task01', 'task02']:
            root.joinpath(t, 'raw_videos').mkdir(parents=True)
        root.joinpath('notes').mkdir()
        config = pathlib.Path(tmp, 'config.yaml')
        config.write_text('setup_calibration: setup_x\n')
        job = process_station.station_job(str(root), str(config), None, None, True, None, False)
        assert job['name'] == 'station3' and job['names'] == ['task01', 'task02'] and not job['on_s3']
        assert process_station.station_job(str(root), str(config), None, ['task02'], True, None, False)['names'] == ['task02']
        for bad in [dict(tasks='task03'), dict(cleanup_after=True), dict(upload='s3://b/x', mcap=False)]:
            args = dict(tasks=None, mcap=True, upload=None, cleanup_after=False)
            args.update(bad)
            try:
                process_station.station_job(str(root), str(config), None, args['tasks'], args['mcap'], args['upload'],
                    args['cleanup_after'])
                raise RuntimeError(f"accepted {bad}")
            except AssertionError:
                pass


def test_batched_mcap():
    import pickle
    with tempfile.TemporaryDirectory() as tmp:
        s = make_session(pathlib.Path(tmp))
        pickle.dump([{}] * 23, s.joinpath('dataset_plan.pkl').open('wb'))
        uploaded, exports = dict(), list()

        def fake_run(cmd, log):
            cmd = [str(c) for c in cmd]
            if '07_export_mcap.py' in ' '.join(cmd):
                batch = [int(k) for k in cmd[cmd.index('-e') + 1].split(',')]
                exports.append(batch)
                assert len(list(s.joinpath('dataset_mcap').glob('*.mcap'))) == 0, "earlier batch not deleted"
                for k in batch:
                    s.joinpath('dataset_mcap', f'episode_{k:06d}.mcap').write_bytes(b'm' * (k + 1))
            elif cmd[:3] == ['aws', 's3', 'sync']:
                for p in s.joinpath('dataset_mcap').glob('*.mcap'):
                    uploaded[p.name] = p.stat().st_size
            return 0, []
        process_station.run = fake_run
        process_station.s3_sizes = lambda url: dict(uploaded)
        job = {'name': 'station1', 'sessions': tmp, 'config': 'c.yaml', 'on_s3': False, 'root': s.parent,
            'names': ['task01'], 'upload': 's3://b/x'}
        summary = process_station.process(job, False, True, True, None, start_from='mcap', batch_size=10)
        assert exports == [list(range(10)), list(range(10, 20)), list(range(20, 23))], exports
        name, status, failed, plan_yield, _ = summary[0]
        assert status == 'ok', failed
        assert len(uploaded) == 23 and '23 MCAP files' in plan_yield and 'cleanup: deleted 2 videos' in plan_yield, plan_yield
        assert not list(s.rglob('*.mcap')) and not list(s.rglob('*.mp4'))
        # an upload that does not arrive: the batch stays local, the session fails, videos kept
        s2 = make_session(pathlib.Path(tmp, 'other'))
        pickle.dump([{}] * 5, s2.joinpath('dataset_plan.pkl').open('wb'))
        s = s2
        uploaded.clear()
        process_station.s3_sizes = lambda url: {}
        job.update({'root': s2.parent})
        summary = process_station.process(job, False, True, True, None, start_from='mcap', batch_size=10)
        assert summary[0][1] == 'failed' and 'not on S3' in summary[0][2], summary
        assert len(list(s2.rglob('*.mcap'))) == 5 and s2.joinpath('demos/demo_A/raw_video.mp4').is_file()


def test_download_space_check():
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp, 'sessions')
        calls = list()
        process_station.run = lambda cmd, log: calls.append(cmd) or (0, [])
        process_station.s3_total_bytes = lambda url: 10 ** 15   # 1 PB: never fits
        job = {'name': 'station3', 'sessions': 's3://b/station3/industrial_data', 'config': 'c.yaml', 'on_s3': True,
            'root': root, 'names': ['task01', 'task02'], 'upload': 's3://b/up'}
        summary = process_station.process(job, False, True, True, None)
        assert [x[1] for x in summary] == ['skipped', 'skipped'] and 'enlarge the disk' in summary[0][2], summary
        assert calls == [], "nothing may run (no download) when the session does not fit"


def test_videos_only():
    assert process_station.task_path('s3://b/UMI_Collection/station3/industrial_data/2026-11-22', 'task01') \
        == 'station3/2026-11-22/task01'
    assert process_station.task_path('/data/station1/industrial_data', 'task02') == 'station1/task02'
    assert process_station.task_path('/data/x', 'task02') == 'task02'
    assert process_station.task_path('s3://b/UMI_Collection/station1/industrial_data_2026-11-22', 'task06') \
        == 'station1/2026-11-22/task06'
    assert process_station.task_path('s3://b/UMI_Collection/station1/industrial_data', 'task01', '2026-11-20') \
        == 'station1/2026-11-20/task01'
    assert process_station.task_path('s3://b/UMI_Collection/station3/industrial_data/2026-11-22', 'task01', '2026-11-20') \
        == 'station3/2026-11-22/task01'      # a date in the path wins
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp, 'work')
        s = make_session(root)
        calls = list()

        def fake_run(cmd, log):
            cmd = [str(c) for c in cmd]
            calls.append(cmd)
            if '15_export_episode_videos.py' in ' '.join(cmd):
                return 0, ['1/2 ...', 'done: 2 ok, 0 failed, 0 skipped (rerun to retry ...)']
            if 'run_tag_tracking_pipeline.py' in ' '.join(cmd):
                return 0, ['2 episodes, 30.0s of 40.0s used (75%)']
            return 0, []
        process_station.run = fake_run
        process_station.s3_total_bytes = lambda url: 0
        job = {'name': 'station3', 'sessions': 's3://b/UMI_Collection/station3/industrial_data/2026-11-22',
            'config': 'c.yaml', 'on_s3': True, 'root': root, 'names': ['task01'], 'upload': None,
            'mp4': 's3://b/umi_data/industrial_data_mp4'}
        summary = process_station.process(job, False, False, True, None, n_mosaic=1000, mp4_jobs=4)
        steps = [c[1] if c[0] != 'aws' else 'aws' for c in calls]
        assert steps == ['aws', 'run_tag_tracking_pipeline.py', 'scripts_tag_tracking/15_export_episode_videos.py', 'aws'], steps
        # the logs next to the output, after the session
        assert calls[3][3].endswith('task01/logs') and \
            calls[3][4] == 's3://b/umi_data/industrial_data_mp4/station3/2026-11-22/task01/logs/', calls[3]
        assert '--videos_only' in calls[1]
        export = calls[2]
        assert export[export.index('--task') + 1] == 'station3/2026-11-22/task01' and export[export.index('-o') + 1] == \
            's3://b/umi_data/industrial_data_mp4' and export[export.index('--mosaic') + 1] == '1000', export
        name, status, failed, plan_yield, _ = summary[0]
        assert status == 'ok', failed
        assert 'episode videos 2 ok, 0 failed, 0 skipped' in plan_yield and 'cleanup: deleted 2 videos' in plan_yield \
            and 'episode videos on s3://b/umi_data/industrial_data_mp4/station3/2026-11-22/task01' in plan_yield, plan_yield
        assert not list(s.rglob('*.mp4')) and not list(s.rglob('*.MP4'))
        # --videos_only replaces --mcap / --upload
        config = pathlib.Path(tmp, 'config.yaml')
        config.write_text('setup_calibration: setup_x\n')
        local = pathlib.Path(tmp, 'local', 'station3', 'industrial_data')
        local.joinpath('task01', 'raw_videos').mkdir(parents=True)
        try:
            process_station.station_job(str(local), str(config), None, None, True, None, False, mp4='s3://b/x')
            raise RuntimeError('accepted --mcap with --mp4')
        except AssertionError:
            pass


def test_jobs_videos_only():
    # --jobs with --videos_only --mp4 --cleanup: every job, its own work folder, dated output folders,
    # the videos deleted after each session's export
    from click.testing import CliRunner
    with tempfile.TemporaryDirectory() as tmp:
        config = pathlib.Path(tmp, 'config.yaml')
        config.write_text('setup_calibration: setup_x\n')
        jobs = pathlib.Path(tmp, 'jobs.yaml')
        jobs.write_text(f"""
- sessions: s3://b/UMI_Collection/station1/industrial_data
  config: {config}
  workdir: {tmp}/w1
  tasks: [task01]
  date: 2026-11-20
- sessions: s3://b/UMI_Collection/station1/industrial_data_2026-11-22
  config: {config}
  workdir: {tmp}/w2
  tasks: [task06]
""")
        calls = list()

        def fake_run(cmd, log):
            cmd = [str(c) for c in cmd]
            calls.append(cmd)
            if cmd[:3] == ['aws', 's3', 'sync'] and cmd[3].startswith('s3://'):     # download: a session with videos
                s = pathlib.Path(cmd[4])
                for d in ['demos/demo_A', 'raw_videos']:
                    s.joinpath(d).mkdir(parents=True, exist_ok=True)
                s.joinpath('demos/demo_A/raw_video.mp4').write_bytes(b'v' * 100)
                s.joinpath('raw_videos/GX01.MP4').write_bytes(b'v' * 100)
            if '15_export_episode_videos.py' in ' '.join(cmd):
                return 0, ['done: 3 ok, 0 failed, 0 skipped']
            return 0, []
        process_station.run = fake_run
        process_station.s3_sessions = lambda url: ['task01', 'task06']
        process_station.s3_total_bytes = lambda url: 0
        result = CliRunner().invoke(process_station.main, ['--jobs', str(jobs), '--videos_only', '--mp4', 's3://b/mp4',
            '--mosaic', '1000', '--cleanup'])
        assert result.exit_code == 0, (result.output, result.exception)
        exports = [c for c in calls if '15_export_episode_videos.py' in ' '.join(c)]
        assert [c[c.index('--task') + 1] for c in exports] == ['station1/2026-11-20/task01', 'station1/2026-11-22/task06'], exports
        assert exports[0][exports[0].index('-i') + 1] == f'{tmp}/w1/task01' and exports[1][exports[1].index('-i') + 1] == f'{tmp}/w2/task06'
        for task in ['station1/2026-11-20/task01', 'station1/2026-11-22/task06']:
            assert f"cleanup: deleted 1 videos, 1 raw_videos entries, 0 MCAP files (0.0 GB); videos stay in the S3 session, " \
                f"episode videos on s3://b/mp4/{task}" in result.output, result.output
        assert not list(pathlib.Path(tmp).rglob('*.mp4')) and not list(pathlib.Path(tmp).rglob('*.MP4'))


def test_select_jobs():
    entries = [{'name': f'j{k}'} for k in range(1, 8)]
    names = lambda r: [e['name'] for e in process_station.select_jobs(entries, r)]
    assert names('1-3') == ['j1', 'j2', 'j3'] and names('4-7') == ['j4', 'j5', 'j6', 'j7']
    assert names('6-') == ['j6', 'j7'] and names('5') == ['j5']
    assert names('2-3,6,4') == ['j2', 'j3', 'j6', 'j4'] and names('1-2,2-3') == ['j1', 'j2', 'j3']
    for bad in ['0-2', '3-9', '5-4', '1,9']:
        try:
            process_station.select_jobs(entries, bad)
            assert False, bad
        except AssertionError as e:
            assert 'job_range' in str(e), bad


def test_intermediate_upload():
    import pickle
    with tempfile.TemporaryDirectory() as tmp:
        s = make_session(pathlib.Path(tmp))
        pickle.dump([{}] * 3, s.joinpath('dataset_plan.pkl').open('wb'))
        syncs = list()

        def fake_run(cmd, log):
            cmd = [str(c) for c in cmd]
            if '07_export_mcap.py' in ' '.join(cmd):
                for k in range(3):
                    s.joinpath('dataset_mcap', f'episode_{k:06d}.mcap').write_bytes(b'm')
            elif cmd[:3] == ['aws', 's3', 'sync']:
                syncs.append(cmd)
            return 0, []
        process_station.run = fake_run
        process_station.s3_sizes = lambda url: {f'episode_{k:06d}.mcap': 1 for k in range(3)}
        job = {'name': 'station1', 'sessions': tmp, 'config': 'c.yaml', 'on_s3': False, 'root': s.parent,
            'names': ['task01'], 'upload': 's3://b/mcap/station1/2026-12-05',
            'intermediate': 's3://b/inter/station1/2026-12-05'}
        summary = process_station.process(job, False, True, False, None, start_from='mcap', batch_size=10)
        assert summary[0][1] == 'ok', summary
        inter = [c for c in syncs if c[4] == 's3://b/inter/station1/2026-12-05/task01/']
        assert len(inter) == 1 and inter[0][3] == str(s), syncs
        excluded = [inter[0][k + 1] for k, x in enumerate(inter[0]) if x == '--exclude']
        assert set(excluded) >= {'*.mp4', '*.MP4', '*.mcap', 'dataset_mcap/*'}, excluded
        assert any(c[4] == 's3://b/mcap/station1/2026-12-05/task01/logs/' for c in syncs), syncs
        # without intermediate: no such upload
        syncs.clear()
        job['intermediate'] = None
        process_station.process(job, False, True, False, None, start_from='mcap', batch_size=10)
        assert not [c for c in syncs if '/inter/' in c[4]], syncs


def test_skip_done():
    import pickle
    done_log = "\n===== 2026-12-09 01:00:00 =====\n$ x\n12 episodes, 300.0s of 600.0s used (50%)\n" \
        "cleanup: deleted 6 videos, 6 raw_videos entries, 0 MCAP files (4.5 GB); ...\n"
    failed_again = done_log + "\n===== 2026-12-09 03:00:00 =====\n$ x\nAssertionError: 01_extract_gopro_imu.py failed\n"
    assert process_station.session_done(done_log)
    assert process_station.session_done("\n===== t =====\nsession done: 3 episodes\n")
    assert not process_station.session_done(failed_again), "the last run decides"
    assert not process_station.session_done("\n===== t =====\n$ aws s3 sync ...\n") and not process_station.session_done(None)
    with tempfile.TemporaryDirectory() as tmp:
        s = make_session(pathlib.Path(tmp))
        pickle.dump([{}] * 3, s.joinpath('dataset_plan.pkl').open('wb'))
        calls, fetched = list(), list()

        def fake_run(cmd, log):
            cmd = [str(c) for c in cmd]
            calls.append(cmd)
            if '07_export_mcap.py' in ' '.join(cmd):
                for k in range(3):
                    s.joinpath('dataset_mcap', f'episode_{k:06d}.mcap').write_bytes(b'm')
            return 0, []
        process_station.run = fake_run
        process_station.s3_sizes = lambda url: {f'episode_{k:06d}.mcap': 1 for k in range(3)}
        logs = {'s3://b/up/task01/logs/process_station.log': done_log}
        process_station.fetch_log = lambda url: fetched.append(url) or logs.get(url)
        job = {'name': 'station1', 'sessions': tmp, 'config': 'c.yaml', 'on_s3': False, 'root': s.parent,
            'names': ['task01'], 'upload': 's3://b/up'}
        # finished before (its log on S3): nothing runs
        summary = process_station.process(job, False, True, True, None, start_from='mcap')
        assert summary[0][1] == 'done before' and calls == [], (summary, calls)
        assert fetched == ['s3://b/up/task01/logs/process_station.log'], fetched
        # --redo: runs, and its log ends with the done line
        summary = process_station.process(job, False, True, False, None, start_from='mcap', redo=True)
        assert summary[0][1] == 'ok' and calls, summary
        text = s.joinpath('logs', 'process_station.log').read_text()
        assert process_station.session_done(text) and 'session done: 3 MCAP files' in text, text
        # last run failed: runs again
        calls.clear()
        logs['s3://b/up/task01/logs/process_station.log'] = failed_again
        assert process_station.process(job, False, True, False, None, start_from='mcap')[0][1] == 'ok' and calls
        # without upload: the local log decides
        calls.clear()
        job['upload'] = None
        assert process_station.process(job, False, False, False, None, start_from='mcap')[0][1] == 'done before' and not calls
    process_station.fetch_log = lambda url: None


def test_status_heartbeat():
    import json
    import pickle
    import jobs_status
    with tempfile.TemporaryDirectory() as tmp:
        s = make_session(pathlib.Path(tmp))
        pickle.dump([{}] * 3, s.joinpath('dataset_plan.pkl').open('wb'))
        s.joinpath('logs', '05_head_tags.log').write_text('x\ndemo_A (32 chunks):  3%| 1/32\rdemo_A (32 chunks):  50%| 16/32\r')

        def fake_run(cmd, log):
            if '07_export_mcap.py' in ' '.join(str(c) for c in cmd):
                for k in range(3):
                    s.joinpath('dataset_mcap', f'episode_{k:06d}.mcap').write_bytes(b'm')
            return 0, ['3 episodes, 90.0s of 120.0s used (75%)'] if 'plan' in ' '.join(str(c) for c in cmd) else []
        process_station.run = fake_run
        process_station.s3_sizes = lambda url: {f'episode_{k:06d}.mcap': 1 for k in range(3)}
        posted.clear()
        job = {'name': 'station1_2026-11-24', 'sessions': tmp, 'config': 'c.yaml', 'on_s3': False, 'root': s.parent,
            'names': ['task01'], 'upload': 's3://b/up'}
        assert process_station.process(job, False, True, False, None, start_from='plan')[0][1] == 'ok'
        states = [json.loads(t) for u, t in posted]
        assert all(u == 's3://b/up/task01/logs/status.json' for u, _ in posted), posted
        assert states[0]['state'] == 'running' and states[-1]['state'] == 'done', [x['state'] for x in states]
        assert any(x['step'].startswith('mcap episodes 0-2') for x in states), [x['step'] for x in states]
        assert states[0]['log'] == '05_head_tags.log' and states[0]['progress'].endswith('16/32'), states[0]
        assert '3 episodes, 90.0s' in states[-1]['yield'], states[-1]
        # jobs_status: done from the status; running, stopped, the old log formats, waiting
        now = time.time()
        files = {'s3://b/up/task01/logs/status.json': posted[-1][1],
            's3://b/up/task02/logs/status.json': json.dumps(dict(states[0], updated=now - 60)),
            's3://b/up/task03/logs/status.json': json.dumps(dict(states[0], updated=now - 3600)),
            's3://b/up/task04/logs/process_station.log': '\n===== t =====\n12 episodes, 300.0s of 600.0s used (50%)\ncleanup: deleted 1 videos\n',
            's3://b/up/task05/logs/process_station.log': '\n===== t =====\nAssertionError: 01_extract_gopro_imu.py failed, see x.log\n',
            's3://b/up/task06/logs/process_station.log': '\n===== t =====\n$ aws s3 sync\n'}
        process_station.fetch_log = lambda url: files.get(url)
        entries = [{'name': 'station1_2026-11-24', 'sessions': 's3://b/s', 'upload': 's3://b/up',
            'tasks': [f'task0{k}' for k in range(1, 8)]}]
        rows = {r['task']: r for r in jobs_status.collect(entries, [2], stale_min=10)}
        got = {t: r['state'] for t, r in rows.items()}
        assert got == {'task01': 'done', 'task02': 'running', 'task03': 'STOPPED', 'task04': 'done', 'task05': 'failed',
            'task06': 'interrupted', 'task07': 'waiting'}, got
        assert rows['task01']['yield_'] == (3, 90.0) and rows['task04']['yield_'] == (12, 300.0), rows
        text = jobs_status.report(list(rows.values()))
        assert '2 done' in text and '15 episodes, 0.11 h' in text and 'STOPPED' in text, text
        process_station.fetch_log = lambda url: None


if __name__ == '__main__':
    test_status_heartbeat()
    test_skip_done()
    test_intermediate_upload()
    test_select_jobs()
    test_jobs_videos_only()
    test_videos_only()
    test_download_space_check()
    test_batched_mcap()
    test_station_job()
    test_cleanup()
    print('all passed')
