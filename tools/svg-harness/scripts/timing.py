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

MiB = 1024 * 1024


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

    @classmethod
    def from_json(cls, output, frames):
        data = json.loads(output)
        if data['frames'] != frames:
            raise ValueError('unexpected frame count')
        timing = cls(data['wall']['median_ms'], data['encode']['median_ms'], data['steady_cpu_ms'], data['first_ms'])
        if not all(math.isfinite(x) and x >= 0 for x in timing):
            raise ValueError('invalid timing')
        return timing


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
        raise ValueError('expected one (before, after) row per pair')
    # A missing counter becomes NaN. Keep both arms unavailable for this metric.
    if not np.isfinite(samples).all() or (samples <= 0).any():
        return None
    before, after = samples.T
    with np.errstate(divide='raise', invalid='raise', over='raise'):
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
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=True)


def run_time(build, path, framing, frames) -> Timing:
    r = checked_run([build_binary(build), 'time', *FRAMINGS[framing].args(), '--frames', str(frames), path], timeout=3600)
    try:
        return Timing.from_json(r.stdout, frames)
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f'{build} time {path}: invalid output ({error})') from error


def paired(a, b, framing, paths, pairs, frames):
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
        counts = re.findall(r'(\d+)\s+(instructions retired|cycles elapsed)', r.stderr)
        found = {name.split()[0]: int(value) for value, name in counts}
    else:
        r = checked_run(['perf', 'stat', '-x,', '-e', 'instructions,cycles', '--', *cmd])
        found = {}
        for line in r.stderr.splitlines():
            parts = line.split(',')
            if len(parts) > 2 and parts[0].strip().isdigit():
                found[parts[2].split(':')[0]] = int(parts[0])
    if 'instructions' not in found:
        raise ValueError(f'no instruction counts for {build} on {path}: {r.stderr.strip()[-300:]}')
    return Counters(found['instructions'], found.get('cycles'))


def instr(a, b, framing, paths, repeats, lo, hi):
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
    """A file name may hold commas, so take the eleven numeric fields from the right."""
    with open(path) as csv:
        lines = csv.read().splitlines()
    if len(lines) < 2:
        raise ValueError(f'{path}: no soak observations')
    header = lines[0].split(',')
    if len(header) != 13 or header[:5] != ['pass', 'file', 'zoom', 'wall_ms', 'cpu_ms']:
        raise ValueError(f'{path}: unexpected soak header')
    rows = []
    for line in lines[1:]:
        parts = line.split(',')
        if len(parts) < len(header):
            raise ValueError(f'{path}: incomplete soak frame')
        row = dict(zip(header, [parts[0], ','.join(parts[1:-11])] + parts[-11:]))
        for name in ('cpu_ms', 'wall_ms'):
            row[name] = float(row[name])
            if not math.isfinite(row[name]) or row[name] < 0:
                raise ValueError(f'{path}: invalid {name}')
        rows.append(row)
    return rows


def soak_percentiles(before, after):
    """Match Rust's median and nearest-rank upper percentiles for each build."""
    samples = np.stack((before, after), axis=1)
    p50 = np.median(samples, axis=0)
    p95, p99 = np.percentile(samples, [95, 99], axis=0, method='inverted_cdf')
    return ('p50', p50), ('p95', p95), ('p99', p99)


def soak_memory(rows, name) -> Optional[float]:
    """Peak over all frames or the final frame's footprint, in MiB."""
    if name == 'footprint_after':
        rows = rows[-1:]
    if any(row.get(name) in (None, '') for row in rows):
        return None
    unit = 1024 if name == 'maxrss' and platform.system() != 'Darwin' else 1
    return max(int(row[name]) for row in rows) * unit / MiB


def soak(a, b, framing, rest, runs, opts):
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

    def measure(build, arm, i):
        out = os.path.join(OUT, 'soak', f'{build}.{arm}.{i}.csv')
        checked_run([build_binary(build), 'soak', *args, '--passes', opts.get('passes', '3'), '--zooms',
                     opts.get('zooms', '1,2,4'), listing, out])
        return [{**row, 'pass': (i, int(row['pass']))} for row in read_soak(out)]

    def keys(rows):
        return [(r['pass'], r['file'], r['zoom']) for r in rows]

    data = {'A': [], 'B': []}
    for left, right in paired_runs(a, b, runs, measure):
        if keys(left) != keys(right):
            raise ValueError('mismatched soak frames')
        data['A'].extend(left)
        data['B'].extend(right)

    def col(build, name):
        return [r[name] for r in data[build]]

    def pass_medians(build, name):
        by = {}
        for r in data[build]:
            by.setdefault(r['pass'], []).append(r[name])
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
        xa, xb = soak_memory(data['A'], name), soak_memory(data['B'], name)
        if xa is None or xb is None:
            rows.append((f'{label} (MiB)', '-', '-', '-', '-'))
            continue
        change = '-'
        if xa > 0:
            ch = 100 * (xb / xa - 1)
            change = bold(f'{ch:+.1f}', abs(ch) >= MAJOR_MEMORY_PCT)
        rows.append((f'{label} (MiB)', f'{xa:.1f}', f'{xb:.1f}', change, '-'))
    la, lb = build_info(a)['label'], build_info(b)['label']
    print(f'## Soak: {len(data["A"])} frames per build over {runs} runs ({listing}), {la} -> {lb}\n')
    print(table(['measure', 'A', 'B', 'change (%)', 'range over runs and passes (%)'], rows))
    print('\nA and B pool all frames per build. For p50, change and range give the median and range of '
          'percentage changes between paired pass medians. For p95 and p99, change compares the two '
          'nearest-rank percentiles before rounding.')
    print('Memory peaks require all frames. Retained memory uses the final frame. '
          'A dash means unavailable or inapplicable.')


def main():
    argv = sys.argv[1:]
    mode = argv[0] if argv and argv[0] in ('instr', 'soak') else 'paired'
    if mode != 'paired':
        argv = argv[1:]
    count_key, default, options = {
        'paired': ('pairs', 14, ('frames',)),
        'instr': ('repeats', 3, ('lo', 'hi')),
        'soak': ('runs', 2, ('passes', 'zooms', 'group', 'keys')),
    }[mode]
    arity = (2, 3) if mode == 'soak' else (3, None)
    (a, b, *rest), opts, _ = cli(__doc__, arity, (count_key, 'framing', *options), argv=argv)
    count = int(opts.get(count_key, default))
    if count < 1:
        raise ValueError(f'{count_key} must be positive')
    framing = framing_list([opts.get('framing', 'z1' if mode == 'soak' else 'hd')])[0]
    build_binary(a), build_binary(b)
    if mode == 'soak':
        return soak(a, b, framing, rest, count, opts)
    paths = [resolve(p) for p in rest]
    if mode == 'instr':
        lo, hi = int(opts.get('lo', 200)), int(opts.get('hi', 1200))
        if not 2 <= lo < hi:
            raise ValueError('expected 2 <= lo < hi')
        return instr(a, b, framing, paths, count, lo, hi)
    paired(a, b, framing, paths, count, int(opts.get('frames', 200)))


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        die(error.stderr.strip()[-300:] or str(error))
    except (ValueError, OSError, subprocess.TimeoutExpired, FloatingPointError) as error:
        die(str(error))
