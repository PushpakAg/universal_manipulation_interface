"""
scripts_tag_tracking/normalize_mcap.py: 'source' and 'video_start' removed, optionally the TCP key per
robot; messages, schemas, channels and the other metadata unchanged; files already in the layout skipped.

python tests/test_normalize_mcap.py
"""
import sys
import os
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts_tag_tracking'))

import json
import pathlib
import tempfile
from mcap.reader import make_reader
from mcap.writer import CompressionType, Writer
import normalize_mcap


def make_mcap(path, recording: dict, source=True):
    with open(path, 'wb') as stream:
        w = Writer(stream, compression=CompressionType.ZSTD)
        w.start(profile='umi', library='umi tag tracking')
        s1 = w.register_schema('umi.msg.EefState', 'jsonschema', b'{"type": "object"}')
        s2 = w.register_schema('foxglove.CompressedVideo', 'jsonschema', b'{"type": "object", "x": 1}')
        c1 = w.register_channel('robot0/eef/state', 'json', s1, {})
        for k in range(500):
            w.add_message(c1, log_time=k * 1000, publish_time=k * 1000, data=json.dumps({'k': k}).encode())
            if k == 100:
                c2 = w.register_channel('/cameras/camera0/video', 'json', s2, {'a': 'b'})
            if k >= 100:
                w.add_message(c2, log_time=k * 1000 + 1, publish_time=k * 1000 + 1, data=os.urandom(3000))
        w.add_metadata('recording', recording)
        w.add_metadata('camera0', {'model': 'GoPro HERO12 Black'})
        w.add_metadata('sync', {'method': 'audio'})
        if source:
            w.add_metadata('source', {'camera0_source_video': 'demo_x', 'camera0_source_first_frame': '1'})
        w.finish()


def metadata(path):
    with open(path, 'rb') as f:
        return [(m.name, dict(m.metadata)) for m in make_reader(f).iter_metadata()]


def test_normalize():
    new = {'episode_index': '0', 'n_grippers': '2', 'world_frame': 'tag32', 'video_start': 'keyframe',
        'eef_frame': 'tcp', 'tcp_in_camera_m': '0,0.075,0.192', 'rotation': 'axis_angle'}
    with tempfile.TemporaryDirectory() as tmp:
        src, dst, dst2 = (pathlib.Path(tmp, n) for n in ('in.mcap', 'out.mcap', 'out2.mcap'))
        make_mcap(src, new)
        assert normalize_mcap.needs_change(dict(metadata(src)), False) == ["'source' record", "recording 'video_start'"]
        normalize_mcap.rewrite(src, dst, per_robot_tcp=False)
        assert normalize_mcap.check(src, dst, False) == []
        got = metadata(dst)
        assert [n for n, _ in got] == ['recording', 'camera0', 'sync'], got
        assert list(got[0][1]) == ['episode_index', 'n_grippers', 'world_frame', 'eef_frame', 'tcp_in_camera_m', 'rotation']
        a, b = normalize_mcap.content(src), normalize_mcap.content(dst)
        assert all(a[k] == b[k] for k in ('header', 'schemas', 'channels', 'counts', 'hash')), 'messages changed'
        assert normalize_mcap.needs_change(dict(got), False) == []
        # per robot TCP keys, in the shared key's place
        normalize_mcap.rewrite(src, dst2, per_robot_tcp=True)
        assert normalize_mcap.check(src, dst2, True) == []
        rec = metadata(dst2)[0][1]
        assert list(rec) == ['episode_index', 'n_grippers', 'world_frame', 'eef_frame', 'robot0_tcp_in_camera_m',
            'robot1_tcp_in_camera_m', 'rotation'] and rec['robot1_tcp_in_camera_m'] == '0,0.075,0.192', rec
        # a check against another file's messages fails
        other = pathlib.Path(tmp, 'other.mcap')
        make_mcap(other, new)
        assert 'hash' in normalize_mcap.check(src, other, False)
        # whole run: rewritten to -o, the already normalized output skipped when run again
        out_dir = pathlib.Path(tmp, 'o')
        results = [normalize_mcap.process_file(str(src), src.stat().st_size, str(out_dir / 'in.mcap'), False, False, tmp)]
        assert results[0][1] == 'ok', results
        assert normalize_mcap.process_file(str(out_dir / 'in.mcap'), 0, str(out_dir / 'x.mcap'), False, False, tmp)[1] == 'same'
        # an old export (no source, no video_start) is already in the layout
        old = pathlib.Path(tmp, 'old.mcap')
        make_mcap(old, {k: v for k, v in new.items() if k != 'video_start'}, source=False)
        assert normalize_mcap.needs_change(dict(metadata(old)), False) == []
        assert normalize_mcap.needs_change(dict(metadata(old)), True) == ["recording 'tcp_in_camera_m' -> per robot"]


if __name__ == '__main__':
    test_normalize()
    print('all passed')
