#!/usr/bin/env python3
"""timing.py A B [pairs=14] [frames=200] [framing=hd] FILE...
timing.py instr A B [lo=200] [hi=1200] [repeats=3] [framing=hd] FILE...
timing.py soak A B [LIST] [group=G] [passes=3] [runs=2] [zooms=1,2,4] [framing=z1]

Frame cost of build B against build A. FILE is a path, a corpus key or a unique key substring.

default  Paired runs of `svg-harness time`, alternating A B, B A, ... so drift and background load fall on both
         builds alike. Per pair, B's median over frames 2..N divided by A's (frame 1 compiles pipelines and
         creates atlases, so it is reported apart); the change is the median of those ratios and the spread their
         range. Wall time runs to GPU completion; encode is the CPU's scene walk and flush.
instr    Instructions retired and cycles per frame, as a long run minus a short run so start-up cancels out
         (/usr/bin/time -l on macOS, perf stat on Linux): steadier than time when a change is small.
soak     `svg-harness soak` of every file in LIST (one path per line; default: the selected corpus files) for each
         build, `runs` times each in the order A B B A, summarized: CPU and wall time per frame (p50/p95/p99,
         spread over the runs' passes) and peak memory.

Bold marks a change beyond 3 % whose spread stays on one side of zero, and memory changes of 10 % or more.
"""
import json, math, os, platform, re, statistics, subprocess, sys
from typing import NamedTuple, Optional

import numpy as np

from common import (FRAMINGS, MAJOR_MEMORY_PCT, MAJOR_TIMING_PCT, OUT, bold, build_binary, build_info, cli, die,
                    framing_list, table)
from corpus import resolve, select

MiB = 1048576.0


def warn_if_loaded():
    load = os.getloadavg()[0]
    if load > max(1.0, (os.cpu_count() or 4) / 4):
        print(f'warning: load average {load:.1f}; background work biases timings - wait for it or compare with '
              f'`timing.py instr`', file=sys.stderr)


class Timing(NamedTuple):
    wall_ms: float
    encode_ms: float
    cpu_ms: float
    first_ms: float


class Counters(NamedTuple):
    instructions: int
    cycles: Optional[int]


class Comparison(NamedTuple):
    before: float
    after: float
    change_pct: float
    min_pct: float
    max_pct: float


def paired_runs(a, b, count, measure):
    """Alternate execution order, yielding each complete pair in A, B order even for identical builds."""
    if count < 1:
        die('expected at least one run per build')
    for i in range(count):
        if i % 2:
            right = measure(b, 'B', i)
            left = measure(a, 'A', i)
        else:
            left = measure(a, 'A', i)
            right = measure(b, 'B', i)
        yield left, right


def comparison(pairs) -> Optional[Comparison]:
    samples = np.asarray(pairs, dtype=np.float64)
    if samples.ndim != 2 or samples.shape[1] != 2 or len(samples) == 0:
        die('expected one (before, after) row per pair')
    # A missing counter becomes NaN. Keep both arms unavailable for this metric.
    if not np.isfinite(samples).all() or (samples <= 0).any():
        return None
    before, after = samples.T
    with np.errstate(all='raise'):
        changes = 100 * (after / before - 1)
        a, b = np.median(samples, axis=0)
        return Comparison(a, b, np.median(changes), changes.min(), changes.max())


def change_cells(result: Optional[Comparison]):
    if result is None:
        return '-', '-'
    major = abs(result.change_pct) > MAJOR_TIMING_PCT and (result.min_pct > 0 or result.max_pct < 0)
    return bold(f'{result.change_pct:+.1f}', major), f'{result.min_pct:+.1f} .. {result.max_pct:+.1f}'


def comparison_cells(result: Optional[Comparison]):
    if result is None:
        return '-', '-', '-', '-'
    return f'{result.before:.4f}', f'{result.after:.4f}', *change_cells(result)


def checked_run(cmd, timeout=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        die(f'{cmd[0]} exited with {r.returncode}: {r.stderr.strip()[-300:]}')
    return r


def run_time(build, path, framing, frames) -> Timing:
    r = checked_run([build_binary(build), 'time', *FRAMINGS[framing].args(), '--frames', str(frames), path], timeout=3600)
    try:
        result = json.loads(r.stdout)
        if result['frames'] != frames:
            die(f'{build} time {path}: unexpected frame count')
        sample = Timing(result['wall']['median_ms'], result['encode']['median_ms'],
                        result['steady_cpu_ms'], result['first_ms'])
        if not all(math.isfinite(x) and x >= 0 for x in sample):
            die(f'{build} time {path}: invalid timing')
        return sample
    except (ValueError, KeyError, TypeError) as error:
        die(f'{build} time {path}: invalid output ({error}). Rebuild both harness binaries.')


def paired(a, b, opts, paths):
    pairs, frames = int(opts.get('pairs', 14)), int(opts.get('frames', 200))
    if frames < 2:
        die('expected at least two frames')
    framing = framing_list([opts.get('framing', 'hd')])[0]
    warn_if_loaded()
    rows = []
    for f in paths:
        def measure(build, _arm, _i):
            return run_time(build, f['path'], framing, frames)

        runs = list(paired_runs(a, b, pairs, measure))
        first_a, first_b = (statistics.median(t.first_ms for t in side) for side in zip(*runs))
        wall = comparison([(x.wall_ms, y.wall_ms) for x, y in runs])
        encode = comparison([(x.encode_ms, y.encode_ms) for x, y in runs])
        cpu = comparison([(x.cpu_ms, y.cpu_ms) for x, y in runs])
        rows.append((f['key'], *comparison_cells(wall), *comparison_cells(encode), *change_cells(cpu),
                     f'{first_a:.1f} / {first_b:.1f}'))
    la, lb = build_info(a)['label'], build_info(b)['label']
    print(f'## {lb} against {la}: {pairs} pairs of {frames} frames at {framing}\n')
    print(table(['file', 'wall A (ms)', 'wall B (ms)', 'wall change (%)', 'wall range (%)', 'encode A (ms)',
                 'encode B (ms)', 'encode change (%)', 'encode range (%)', 'CPU change (%)', 'CPU range (%)',
                 'first frame A / B (ms)'], rows))
    print(f'\nA = {la}, B = {lb}. Frames 2..{frames} contribute median wall and encode times and mean CPU time.')
    print('A and B are separate medians. Change and range summarize paired B/A changes. '
          'A dash indicates an unavailable measurement.')


def counters(build, path, framing, frames) -> Counters:
    cmd = [build_binary(build), 'time', *FRAMINGS[framing].args(), '--frames', str(frames), path]
    if platform.system() == 'Darwin':
        r = checked_run(['/usr/bin/time', '-l', *cmd])
        g = lambda name: int(re.search(r'(\d+)\s+' + name, r.stderr).group(1))
        try:
            cycles = g('cycles elapsed') if 'cycles elapsed' in r.stderr else None
            return Counters(g('instructions retired'), cycles)
        except AttributeError:
            die(f'/usr/bin/time -l reported no instruction counts: {r.stderr.strip()[-300:]}')
    r = checked_run(['perf', 'stat', '-x,', '-e', 'instructions,cycles', '--', *cmd])
    found = {}
    for line in r.stderr.splitlines():
        parts = line.split(',')
        if len(parts) > 2 and parts[0].strip().isdigit():
            found[parts[2].split(':')[0]] = int(parts[0])
    if 'instructions' not in found:
        die(f'perf stat reported no instruction counts: {r.stderr.strip()[-300:]}')
    return Counters(found['instructions'], found.get('cycles'))


def instr(a, b, opts, paths):
    lo, hi, repeats = int(opts.get('lo', 200)), int(opts.get('hi', 1200)), int(opts.get('repeats', 3))
    framing = framing_list([opts.get('framing', 'hd')])[0]
    if not 2 <= lo < hi:
        die('expected 2 <= lo < hi')
    rows = []
    for f in paths:
        def measure(build, _arm, _i):
            short = counters(build, f['path'], framing, lo)
            long = counters(build, f['path'], framing, hi)
            cycles = None if short.cycles is None or long.cycles is None else long.cycles - short.cycles
            return Counters(long.instructions - short.instructions, cycles)

        def millions(count):
            return count / (hi - lo) / 1e6 if count is not None else None

        runs = list(paired_runs(a, b, repeats, measure))
        instructions = comparison([(millions(x.instructions), millions(y.instructions)) for x, y in runs])
        cycles = comparison([(millions(x.cycles), millions(y.cycles)) for x, y in runs])
        rows.append((f['key'], *comparison_cells(instructions), *comparison_cells(cycles)))
    la, lb = build_info(a)['label'], build_info(b)['label']
    print(f'## {lb} against {la}: per frame, {hi} frames minus {lo}, {repeats} repeats at {framing}\n')
    print(table(['file', 'instructions A (M)', 'instructions B (M)', 'change (%)', 'range (%)', 'cycles A (M)',
                 'cycles B (M)', 'cycles change (%)', 'cycles range (%)'], rows))


def read_soak(path):
    """Soak CSV rows; a file name may hold commas, so the eleven numeric fields are taken from the right."""
    with open(path) as csv:
        lines = csv.read().splitlines()
    if len(lines) < 2:
        die(f'{path}: no soak observations')
    header = lines[0].split(',')
    rows = []
    for line in lines[1:]:
        parts = line.split(',')
        if len(parts) < len(header):
            die(f'{path}: incomplete soak frame')
        row = dict(zip(header, [parts[0], ','.join(parts[1:-11])] + parts[-11:]))
        for name in ('cpu_ms', 'wall_ms'):
            value = float(row[name])
            if not math.isfinite(value) or value < 0:
                die(f'{path}: invalid {name}')
        rows.append(row)
    return rows


def soak_percentiles(before, after):
    """Match Rust's median and nearest-rank upper percentiles for each build."""
    samples = np.stack((before, after), axis=1)
    p50 = np.median(samples, axis=0)
    p95, p99 = np.percentile(samples, [95, 99], axis=0, method='inverted_cdf')
    return ('p50', p50), ('p95', p95), ('p99', p99)


def soak(a, b, opts, rest):
    framing = framing_list([opts.get('framing', 'z1')])[0]
    os.makedirs(os.path.join(OUT, 'soak'), exist_ok=True)
    if rest:
        listing = rest[0]
    else:
        listing = os.path.join(OUT, 'soak', 'list.txt')
        open(listing, 'w').write(''.join(f['path'] + '\n' for f in select(opts)))
    args = FRAMINGS[framing].args()
    i = args.index('--zoom')
    del args[i:i + 2]
    warn_if_loaded()
    # Runs in the order A B B A ...: drift and background load fall on both builds alike.
    runs = int(opts.get('runs', 2))

    def measure(build, arm, i):
        out = os.path.join(OUT, 'soak', f'{build}.{arm}.{i}.csv')
        checked_run([build_binary(build), 'soak', *args, '--passes', opts.get('passes', '3'), '--zooms',
                     opts.get('zooms', '1,2,4'), listing, out])
        return [{**row, 'pass': (i, int(row['pass']))} for row in read_soak(out)]

    def keys(rows):
        return [(r['pass'], r['file'], r['zoom']) for r in rows]

    data = {'A': [], 'B': []}
    for left, right in paired_runs(a, b, runs, measure):
        if not left or keys(left) != keys(right):
            die('empty or mismatched soak frames')
        data['A'].extend(left)
        data['B'].extend(right)

    def col(build, name, scale=1.0):
        return [float(r[name]) / scale for r in data[build] if r.get(name) not in (None, '')]

    def pass_medians(build, name):
        by = {}
        for r in data[build]:
            by.setdefault(r['pass'], []).append(float(r[name]))
        return [statistics.median(v) for _, v in sorted(by.items())]

    rows = []
    for name, label in (('cpu_ms', 'CPU'), ('wall_ms', 'wall')):
        for ql, (va, vb) in soak_percentiles(col('A', name), col('B', name)):
            if ql == 'p50':
                pairs = list(zip(pass_medians('A', name), pass_medians('B', name)))
                cell, spread = change_cells(comparison(pairs))
            else:
                cell, spread = f'{100 * (vb / va - 1):+.1f}' if va > 0 and vb > 0 else '-', '-'
            rows.append((f'{label} per frame {ql} (ms)', f'{va:.3f}', f'{vb:.3f}', cell, spread))
    for name, label in (('peak_footprint', 'peak footprint'), ('peak_graphics', 'peak graphics memory'),
                        ('maxrss', 'resident high-water mark'), ('footprint_after', 'held after the last frame')):
        va, vb = col('A', name, MiB), col('B', name, MiB)
        if not va or not vb:
            continue
        if name == 'maxrss' and platform.system() != 'Darwin':
            va, vb = [v * 1024 for v in va], [v * 1024 for v in vb]  # KiB there
        xa, xb = (va[-1], vb[-1]) if name == 'footprint_after' else (max(va), max(vb))
        if xa <= 0 or xb <= 0:
            continue
        ch = 100 * (xb / xa - 1)
        rows.append((f'{label} (MiB)', f'{xa:.1f}', f'{xb:.1f}', bold(f'{ch:+.1f}', abs(ch) >= MAJOR_MEMORY_PCT), '-'))
    la, lb = build_info(a)['label'], build_info(b)['label']
    print(f'## Soak: {len(data["A"])} frames per build over {runs} runs ({listing}), {la} -> {lb}\n')
    print(table(['measure', 'A', 'B', 'change (%)', 'range over runs and passes (%)'], rows))


def main():
    argv = sys.argv[1:]
    mode = argv[0] if argv and argv[0] in ('instr', 'soak') else 'paired'
    if mode != 'paired':
        argv = argv[1:]
    options = {'paired': ('pairs', 'frames', 'framing'), 'instr': ('lo', 'hi', 'repeats', 'framing'),
               'soak': ('passes', 'runs', 'zooms', 'framing', 'group', 'keys')}[mode]
    pos, opts, _ = cli(__doc__, (2, 3) if mode == 'soak' else (3, None), options, argv=argv)
    a, b, rest = pos[0], pos[1], pos[2:]
    build_binary(a), build_binary(b)
    if mode == 'soak':
        soak(a, b, opts, rest)
    else:
        (paired if mode == 'paired' else instr)(a, b, opts, [resolve(p) for p in rest])


if __name__ == '__main__':
    main()
