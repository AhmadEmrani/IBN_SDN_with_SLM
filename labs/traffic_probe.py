"""Bounded traffic probes via the active lab's Mininet network namespaces."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import subprocess
import tempfile
import time

SESSION = Path('/tmp/llnet-stage6-session.json')


def start_time(pid):
    return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]


def validate_session(epoch):
    s = json.loads(SESSION.read_text())
    if s['epoch'] != epoch or start_time(s['owner']) != s['start']:
        raise RuntimeError('stale lab session')
    for row in s['hosts'].values():
        if start_time(row['pid']) != row['start']:
            raise RuntimeError('stale host namespace')
    return s


def _receiver_measurement(row):
    """Validate a receiver-only aggregate, including a genuine zero result."""
    if not isinstance(row, dict) or row.get('sender') is not False:
        raise RuntimeError('missing receiver-only iperf3 measurement')
    seconds, byte_count = row.get('seconds'), row.get('bytes')
    if (type(seconds) not in (int, float) or not math.isfinite(seconds)
            or seconds <= 0 or type(byte_count) is not int or byte_count < 0):
        raise RuntimeError('invalid iperf3 receiver bytes or duration')
    return seconds, byte_count


def receiver_summary(result):
    """Read the forward UDP receiver report; never use sender throughput.

    Legacy iperf3 (e.g. 3.9) writes total_sent to the UDP end.sum JSON
    aggregate even on the receiver. The server's interval sums use the
    actual received byte count. Sum bytes and elapsed time, not interval rates.
    """
    if 'error' in result:
        raise RuntimeError(result['error'])
    end = result.get('end')
    if not isinstance(end, dict):
        raise RuntimeError('missing iperf3 end report')
    if 'sum_received' in end:
        received = end['sum_received']
        seconds, byte_count = _receiver_measurement(received)
        return {**received, 'bits_per_second': 8 * byte_count / seconds,
                'measurement_source': 'server.end.sum_received'}

    # Require a receiver-side legacy UDP summary, but do not trust its rate.
    legacy = end.get('sum')
    if not isinstance(legacy, dict) or legacy.get('sender') is not False:
        raise RuntimeError('missing legacy UDP receiver summary')
    intervals = result.get('intervals')
    if not isinstance(intervals, list) or not intervals:
        raise RuntimeError('missing receiver intervals in legacy iperf3 report')
    total_seconds, total_bytes = 0.0, 0
    for interval in intervals:
        row = interval.get('sum') if isinstance(interval, dict) else None
        if not isinstance(row, dict) or row.get('sender') is not False:
            raise RuntimeError('missing receiver interval aggregate')
        if row.get('omitted') is True:
            continue
        seconds, byte_count = _receiver_measurement(row)
        total_seconds += seconds
        total_bytes += byte_count
    if total_seconds <= 0 or not math.isfinite(total_seconds):
        raise RuntimeError('no usable receiver intervals')
    return {'sender': False, 'seconds': total_seconds, 'bytes': total_bytes,
            'bits_per_second': 8 * total_bytes / total_seconds,
            'measurement_source': 'server.intervals.sum'}


def run_probe(session, streams, bandwidth, seconds, port, pair=('h1', 'h4')):
    src, dst = (session['hosts'][x]['pid'] for x in pair)
    destination = {'h4': '10.6.0.4', 'h3': '10.6.0.3'}[pair[1]]
    with tempfile.TemporaryFile(mode='w+t') as output:
        server = subprocess.Popen(['mnexec', '-a', str(dst), 'iperf3', '-s', '-1', '-p', str(port), '-J'],
                                  stdout=output, stderr=subprocess.STDOUT, text=True)
        try:
            time.sleep(.6)
            if server.poll() is not None:
                output.seek(0)
                raise RuntimeError('iperf3 server exited before test: ' + output.read())
            proc = subprocess.run(['mnexec', '-a', str(src), 'iperf3', '-c', destination, '-u',
                                   '-b', f'{bandwidth}K', '-P', str(streams), '-t', str(seconds),
                                   '-p', str(port), '-J'], capture_output=True, text=True, timeout=seconds + 20)
            if proc.returncode:
                raise RuntimeError(proc.stderr + proc.stdout)
            client = json.loads(proc.stdout)
            if 'error' in client:
                raise RuntimeError(client['error'])
            if server.wait(timeout=10) != 0:
                output.seek(0)
                raise RuntimeError(output.read())
            output.seek(0)
            receiver = json.load(output)
            summary = receiver_summary(receiver)
            return {'receiver_mbps': summary['bits_per_second'] / 1e6, 'streams': streams,
                    'receiver_summary': summary, 'server': receiver, 'client': client}
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    server.kill(); server.wait()


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--epoch', type=int, required=True)
    p.add_argument('--mode', choices=('rate', 'group', 'switch', 'control'), required=True)
    p.add_argument('--port', type=int, default=5206)
    args = p.parse_args()
    if not 5206 <= args.port <= 5299:
        p.error('reserved lab test port range: 5206..5299')
    session = validate_session(args.epoch)
    # iperf3 -b is per stream. Group: 32 x 500 kbps = 16 Mbps total offered.
    if args.mode == 'switch':
        if args.port + 30 > 5299:
            p.error('switch probe requires secondary test port within 5206..5299')
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run_probe, session, 1, 20000, 10, args.port)
            second = pool.submit(run_probe, session, 1, 20000, 10, args.port + 30, ('h2', 'h3'))
            results = [first.result(), second.result()]
        result = {'receiver_mbps': sum(x['receiver_mbps'] for x in results), 'pairs': results}
    else:
        spec = (32, 500, 12) if args.mode == 'group' else (1, 20000, 10)
        pair = ('h2', 'h3') if args.mode == 'control' else ('h1', 'h4')
        result = run_probe(session, *spec, args.port, pair)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
