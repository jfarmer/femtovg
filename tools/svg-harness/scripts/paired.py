"""Persistent, order-balanced workers for the frame timing harness."""
import contextlib
import json
import math
import queue
import random
import statistics
import subprocess
import threading


def schedule(pairs, seed):
    """Randomize the first pair of each block and mirror its order in the second."""
    if pairs < 2 or pairs % 2:
        raise ValueError('pairs must be even and at least 2')
    rng = random.Random(seed)
    for _ in range(pairs // 2):
        first = rng.randrange(2)
        yield first
        yield 1 - first


def summarize(ratios, order):
    """Cancel a multiplicative position effect within each adjacent pair of runs."""
    if len(ratios) != len(order) or not order or len(order) % 2:
        raise ValueError('incomplete paired results')
    blocks = []
    for i in range(0, len(order), 2):
        if set(order[i:i + 2]) != {0, 1}:
            raise ValueError('unbalanced block')
        blocks.append(math.sqrt(ratios[i] * ratios[i + 1]))
    median = statistics.median(blocks)
    by_order = [statistics.median(r for r, first in zip(ratios, order) if first == k) for k in (0, 1)]
    return dict(change=100 * (median - 1), mad=100 * statistics.median(abs(r - median) for r in blocks),
                ab=100 * (by_order[0] - 1), ba=100 * (by_order[1] - 1),
                wins=sum(r < 1 for r in blocks), blocks=len(blocks))


@contextlib.contextmanager
def worker(command, timeout=3600):
    """Send a warmup duration per block. Keep process startup out of the measurements."""
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        lines = queue.Queue()

        def read():
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        thread = threading.Thread(target=read, daemon=True)
        thread.start()

        def run(warmup):
            process.stdin.write(f'{warmup}\n')
            process.stdin.flush()
            try:
                line = lines.get(timeout=timeout)
            except queue.Empty:
                raise TimeoutError(f'{command[0]} did not return a timing block') from None
            if line is None:
                raise RuntimeError(f'{command[0]} exited before returning a timing block')
            return json.loads(line)

        try:
            yield run
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            thread.join(timeout=1)
