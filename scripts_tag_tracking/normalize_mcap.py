"""
Episode MCAP files to one metadata layout, whichever export wrote them. Exports from 2026-11-23 on
(07_export_mcap.py c7e11c9) also write the metadata record 'source' (per camera the original GoPro
video and the episode's frame range in it) and 'recording' key 'video_start'; earlier exports have
neither. This removes both, so every file has the same metadata records and keys. With
--per_robot_tcp also the TCP offset: 'tcp_in_camera_m' (one key when all grippers share it) becomes
robot{i}_tcp_in_camera_m per gripper (same value), as files with different offsets per gripper have.

Everything else is kept as written: the header (profile, library), the schemas and channels (same
ids, registered in the same order), every message (channel, log and publish time, sequence, data,
in file order), the metadata records in their order and the other keys in theirs; written with the
exporter's writer settings (zstd chunks, the same chunk size). Each rewritten file is checked
against its original before it replaces it (or is written to --output): the same header, schemas,
channels, messages per channel and data (a hash over every message), and the metadata as intended.

Files that already have the layout are skipped (only their metadata is read: ranged reads on S3).

python scripts_tag_tracking/normalize_mcap.py s3://bucket/umi_data/industrial_data/station2/2026-11-24/task02 \\
    -o s3://bucket/umi_data/normalized_check          # rewritten files to another prefix (same layout below it)
python scripts_tag_tracking/normalize_mcap.py s3://bucket/umi_data/industrial_data --in_place -j 4
python scripts_tag_tracking/normalize_mcap.py episode_000000.mcap -o /tmp/out     # local files
python scripts_tag_tracking/normalize_mcap.py --list sheet.csv --in_place        # the .mcap URIs in a CSV / text file
"""
# %%
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# %%
import collections
import concurrent.futures
import csv
import hashlib
import re
import pathlib
import shutil
import tempfile
import click
from mcap.reader import make_reader
from mcap.records import Attachment, Channel, DataEnd, Header, Message, Metadata, Schema
from mcap.stream_reader import StreamReader
from mcap.writer import CompressionType, Writer

DROP_RECORDS = ('source',)
DROP_RECORDING_KEYS = ('video_start',)


def target_metadata(name: str, metadata: dict, per_robot_tcp: bool):
    """
    A metadata record as it should be (None: dropped).
    """
    if name in DROP_RECORDS:
        return None
    if name != 'recording':
        return dict(metadata)
    out = dict()
    n_grippers = int(metadata.get('n_grippers', 0) or 0)
    for k, v in metadata.items():
        if k in DROP_RECORDING_KEYS:
            continue
        if per_robot_tcp and k == 'tcp_in_camera_m' and n_grippers:
            # in its place, one key per gripper (the order of files that have them)
            for g in range(n_grippers):
                out[f'robot{g}_tcp_in_camera_m'] = v
            continue
        out[k] = v
    return out


def needs_change(metadata: dict, per_robot_tcp: bool) -> list:
    """
    What would change in a file with these metadata records ({name: dict}).
    """
    what = [f"'{n}' record" for n in DROP_RECORDS if n in metadata]
    recording = metadata.get('recording', {})
    what += [f"recording '{k}'" for k in DROP_RECORDING_KEYS if k in recording]
    if per_robot_tcp and 'tcp_in_camera_m' in recording:
        what.append("recording 'tcp_in_camera_m' -> per robot")
    return what


def read_metadata(path: str, size=None) -> dict:
    """
    The metadata records of a local or S3 MCAP file (S3: ranged reads).
    """
    if path.startswith('s3://'):
        from report_episodes import S3File
        with S3File(path, size) as stream:
            return {m.name: dict(m.metadata) for m in make_reader(stream).iter_metadata()}
    with open(path, 'rb') as stream:
        return {m.name: dict(m.metadata) for m in make_reader(stream).iter_metadata()}


def content(path) -> dict:
    """
    What must not change: header, schemas, channels, messages per channel and a hash over all
    messages (channel, times, sequence, data) in file order; and the metadata records.
    """
    digest, counts = hashlib.sha256(), collections.Counter()
    header, schemas, channels, metadata = None, dict(), dict(), dict()
    with open(path, 'rb') as stream:
        for record in StreamReader(stream, emit_chunks=False).records:
            if isinstance(record, Header):
                header = (record.profile, record.library)
            elif isinstance(record, Schema):
                schemas[record.id] = (record.name, record.encoding, bytes(record.data))
            elif isinstance(record, Channel):
                channels[record.id] = (record.topic, record.message_encoding, record.schema_id, tuple(record.metadata.items()))
            elif isinstance(record, Message):
                counts[record.channel_id] += 1
                digest.update(record.channel_id.to_bytes(2, 'little') + record.log_time.to_bytes(8, 'little')
                    + record.publish_time.to_bytes(8, 'little') + record.sequence.to_bytes(4, 'little'))
                digest.update(record.data)
            elif isinstance(record, Metadata):
                metadata[record.name] = dict(record.metadata)
            elif isinstance(record, DataEnd):
                break
    return {'header': header, 'schemas': schemas, 'channels': channels, 'counts': dict(counts),
        'hash': digest.hexdigest(), 'metadata': metadata}


def rewrite(src, dst, per_robot_tcp: bool) -> dict:
    """
    Rewrite one local MCAP file with the target metadata; everything else replayed in file order.
    Returns the counts of what was written.
    """
    written = collections.Counter()
    with open(src, 'rb') as stream, open(dst, 'wb') as out:
        writer = Writer(out, compression=CompressionType.ZSTD)
        schema_ids, channel_ids = dict(), dict()
        for record in StreamReader(stream, emit_chunks=False).records:
            if isinstance(record, Header):
                writer.start(profile=record.profile, library=record.library)
            elif isinstance(record, Schema):
                if record.id not in schema_ids:
                    schema_ids[record.id] = writer.register_schema(record.name, record.encoding, record.data)
                    assert schema_ids[record.id] == record.id, f"{src}: schema ids not in order"
            elif isinstance(record, Channel):
                if record.id not in channel_ids:
                    channel_ids[record.id] = writer.register_channel(record.topic, record.message_encoding,
                        schema_ids[record.schema_id], dict(record.metadata))
                    assert channel_ids[record.id] == record.id, f"{src}: channel ids not in order"
            elif isinstance(record, Message):
                writer.add_message(channel_ids[record.channel_id], log_time=record.log_time, data=record.data,
                    publish_time=record.publish_time, sequence=record.sequence)
                written['messages'] += 1
            elif isinstance(record, Attachment):
                writer.add_attachment(record.create_time, record.log_time, record.name, record.media_type, record.data)
                written['attachments'] += 1
            elif isinstance(record, Metadata):
                target = target_metadata(record.name, dict(record.metadata), per_robot_tcp)
                if target is not None:
                    writer.add_metadata(record.name, target)
                    written['metadata'] += 1
            elif isinstance(record, DataEnd):
                break
        writer.finish()
    return dict(written)


def check(src, dst, per_robot_tcp: bool) -> list:
    """
    The differences between a rewritten file and its original other than the intended ones (empty: ok).
    """
    a, b = content(src), content(dst)
    problems = [k for k in ('header', 'schemas', 'channels', 'counts', 'hash') if a[k] != b[k]]
    want = {n: t for n, m in a['metadata'].items() for t in [target_metadata(n, m, per_robot_tcp)] if t is not None}
    if list(want.items()) != list(b['metadata'].items()):
        problems.append('metadata')
    if needs_change(b['metadata'], per_robot_tcp):
        problems.append('still to change: ' + ', '.join(needs_change(b['metadata'], per_robot_tcp)))
    return problems


def list_files(location: str) -> list:
    """
    (path or URI, size) of every .mcap at or under location (local or s3://).
    """
    if location.startswith('s3://'):
        if location.endswith('.mcap'):
            from sort_recordings import aws
            size = int(aws(['s3api', 'head-object', '--bucket', location[5:].split('/', 1)[0], '--key',
                location[5:].split('/', 1)[1], '--query', 'ContentLength', '--output', 'text']).strip())
            return [(location, size)]
        from sort_recordings import s3_list
        bucket = location[5:].split('/', 1)[0]
        return sorted((f"s3://{bucket}/{k}", n) for k, n in s3_list(location.rstrip('/')) if k.endswith('.mcap'))
    p = pathlib.Path(os.path.expanduser(location))
    files = [p] if p.is_file() else sorted(p.rglob('*.mcap'))
    return [(str(f), f.stat().st_size) for f in files]


def listed(path: str) -> list:
    """
    The .mcap URIs / paths in a CSV or text file (any column), each once, in file order.
    """
    found = list()
    with open(os.path.expanduser(path), newline='') as f:
        for row in csv.reader(f):
            for cell in row:
                for m in re.findall(r'\S+\.mcap\b', cell):
                    if m not in found:
                        found.append(m)
    return found


def destination(path: str, root: str, output, in_place: bool) -> str:
    if in_place:
        return path
    rel = os.path.relpath(path, root) if not path.startswith('s3://') else path[len(root.rstrip('/')) + 1:] \
        if path != root else os.path.basename(path)
    return f"{output.rstrip('/')}/{rel}" if output.startswith('s3://') else str(pathlib.Path(os.path.expanduser(output), rel))


def process_file(path: str, size: int, dest: str, per_robot_tcp: bool, dry_run: bool, workdir: str) -> tuple:
    """
    One file: (path, status, detail). Status: ok (rewritten), same (already in the layout), would
    change (--dry_run), failed.
    """
    try:
        what = needs_change(read_metadata(path, size), per_robot_tcp)
        if not what:
            return path, 'same', ''
        if dry_run:
            return path, 'would change', ', '.join(what)
        from sort_recordings import aws
        with tempfile.TemporaryDirectory(dir=workdir) as tmp:
            src, dst = pathlib.Path(tmp, 'in.mcap'), pathlib.Path(tmp, 'out.mcap')
            if path.startswith('s3://'):
                aws(['s3', 'cp', '--only-show-errors', path, str(src)])
            else:
                shutil.copyfile(path, src)
            rewrite(src, dst, per_robot_tcp)
            problems = check(src, dst, per_robot_tcp)
            if problems:
                return path, 'failed', f"check: {', '.join(problems)} differ (not written)"
            if dest.startswith('s3://'):
                aws(['s3', 'cp', '--only-show-errors', str(dst), dest])
                remote = int(aws(['s3api', 'head-object', '--bucket', dest[5:].split('/', 1)[0], '--key',
                    dest[5:].split('/', 1)[1], '--query', 'ContentLength', '--output', 'text']).strip())
                if remote != dst.stat().st_size:
                    return path, 'failed', f"upload: {remote} bytes on S3, {dst.stat().st_size} written"
            else:
                pathlib.Path(dest).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), dest + '.tmp')
                os.replace(dest + '.tmp', dest)
            return path, 'ok', f"{', '.join(what)} ({size / 1e6:.0f} -> {pathlib.Path(dest).stat().st_size / 1e6 if not dest.startswith('s3://') else remote / 1e6:.0f} MB)"
    except Exception as e:
        return path, 'failed', f"{type(e).__name__}: {e}"


@click.command()
@click.argument('locations', nargs=-1)
@click.option('--list', 'list_file', default=None, help='CSV / text file with the .mcap URIs (any column) instead of LOCATIONS')
@click.option('-o', '--output', default=None, help='Write the rewritten files here (local or s3://), the layout below LOCATION kept')
@click.option('--in_place', is_flag=True, default=False, help='Replace the files (after the check)')
@click.option('--per_robot_tcp', is_flag=True, default=False,
    help="'tcp_in_camera_m' (shared by the grippers) as robot{i}_tcp_in_camera_m per gripper")
@click.option('--dry_run', is_flag=True, default=False, help='Only list what would change')
@click.option('-j', '--jobs', type=int, default=4, help='Files at the same time')
@click.option('-w', '--workdir', default=None, help='Local folder for the temporary copies (two per file at a time)')
def main(locations, list_file, output, in_place, per_robot_tcp, dry_run, jobs, workdir):
    assert dry_run or bool(output) != in_place, '-o OUTPUT or --in_place (or --dry_run)'
    assert bool(locations) != bool(list_file), 'LOCATIONS or --list'
    assert not (list_file and output), '--list: --in_place or --dry_run (no common folder for -o)'
    if list_file:
        locations = listed(list_file)
        print(f"{len(locations)} MCAP files listed in {list_file}", flush=True)
    if workdir:
        os.makedirs(os.path.expanduser(workdir), exist_ok=True)
        workdir = os.path.expanduser(workdir)
    tasks = list()
    if list_file:
        # sizes from one listing per folder (not one request per file)
        folders = collections.defaultdict(list)
        for path in locations:
            folders[os.path.dirname(path)].append(path)
        sizes = dict()
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            for found in pool.map(list_files, folders):
                sizes.update(found)
        missing = [p for p in locations if p not in sizes]
        assert not missing, f"{len(missing)} listed files not found, e.g. {missing[:3]}"
        tasks = [(p, sizes[p], destination(p, p, output or '', in_place)) for p in locations]
    else:
        for location in locations:
            for path, size in list_files(location):
                tasks.append((path, size, destination(path, location, output or '', in_place)))
    print(f"{len(tasks)} MCAP files", flush=True)
    counts, failed = collections.Counter(), list()
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        futures = [pool.submit(process_file, p, n, d, per_robot_tcp, dry_run, workdir) for p, n, d in tasks]
        for k, f in enumerate(concurrent.futures.as_completed(futures), 1):
            path, status, detail = f.result()
            counts[status] += 1
            if status != 'same':
                print(f"[{k}/{len(tasks)}] {status}: {path}" + (f" ({detail})" if detail else ''), flush=True)
            if status == 'failed':
                failed.append((path, detail))
    print('\n' + ', '.join(f"{n} {s}" for s, n in counts.most_common()))
    for path, detail in failed:
        print(f"  failed: {path}: {detail}")
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
