# Every suite, in parallel, quiet unless something fails.
#
#   python run_tests.py              every *_test.py, plus qr_judge.py as a script
#   python run_tests.py gate qr_     only the suites whose name contains a word
#   python run_tests.py -v           also list each pass with its time
#   python run_tests.py -j 4         at most 4 at once (default: one per core)
#
# Each suite runs in its OWN EMPTY temp directory with every PT_* variable
# removed, so nothing reaches a real data dir — qr_judge.py run as a script
# (CLAUDE.md: the import-only suite cannot see script-mode breakage) judges a
# freshly initialised, empty db with no token, and can move no money. A suite printing NOT RUN is
# reported as not run, never as a pass. The slowest suites start first (times
# remembered in the system temp dir), so a run lasts about as long as the
# slowest suite. Exit status is 1 if anything failed or timed out.

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
TIMES = os.path.join(tempfile.gettempdir(), 'qpa-test-times.json')
TIMEOUT_S = 600
TAIL_LINES = 40
JUDGE_SCRIPT = 'qr_judge.py'


def suites(words):
    names = sorted(f for f in os.listdir(HERE) if f.endswith('_test.py')) + [JUDGE_SCRIPT]
    if words:
        names = [n for n in names if any(w in n for w in words)]
    return names


def run(name):
    cwd = tempfile.mkdtemp(prefix='qpa-t-')
    env = {k: v for k, v in os.environ.items() if not k.startswith('PT_')}
    env['PYTHONIOENCODING'] = 'utf-8'
    start = time.time()
    if name == JUDGE_SCRIPT:
        # The judge runs in a data dir that has a db; give it an empty one.
        subprocess.run([sys.executable, '-c', 'import sys; sys.path.insert(0, sys.argv[1]); '
                        'import storage; storage.init_db()', HERE],
                       cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        p = subprocess.run([sys.executable, os.path.join(HERE, name)], cwd=cwd, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=TIMEOUT_S)
        out, code = p.stdout, p.returncode
    except subprocess.TimeoutExpired as e:
        out, code = e.stdout or b'', None
    shutil.rmtree(cwd, ignore_errors=True)
    out = out.decode('utf-8', 'replace')
    if code is None:
        verdict = 'TIMEOUT'
    elif code != 0:
        verdict = 'FAIL'
    elif 'NOT RUN' in out:
        verdict = 'NOT RUN'
    else:
        verdict = 'pass'
    return name, verdict, time.time() - start, out


def main(argv):
    verbose = '-v' in argv
    jobs = os.cpu_count() or 4
    words = []
    i = 0
    while i < len(argv):
        if argv[i] == '-j':
            jobs = int(argv[i + 1])
            i += 1
        elif argv[i] != '-v':
            words.append(argv[i])
        i += 1
    names = suites(words)
    if not names:
        print('no suite matches', ' '.join(words))
        return 1
    try:
        with open(TIMES) as f:
            times = json.load(f)
    except (OSError, ValueError):
        times = {}
    names.sort(key=lambda n: -times.get(n, 999))

    start = time.time()
    results = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for fut in as_completed([pool.submit(run, n) for n in names]):
            name, verdict, secs, out = fut.result()
            results.append((name, verdict, secs, out))
            times[name] = round(secs, 1)
            if verdict in ('FAIL', 'TIMEOUT'):
                tail = out.rstrip().splitlines()[-TAIL_LINES:]
                print(f'\n=== {verdict}  {name}  ({secs:.0f}s)')
                print('\n'.join('    ' + line for line in tail))
            elif verbose:
                print(f'{verdict:8} {secs:5.1f}s  {name}')
    with open(TIMES, 'w') as f:
        json.dump(times, f)

    counts = {}
    for _, verdict, _, _ in results:
        counts[verdict] = counts.get(verdict, 0) + 1
    for name, verdict, _, out in sorted(results):
        if verdict == 'NOT RUN':
            why = next((line.strip() for line in out.splitlines() if 'NOT RUN' in line), '')
            print(f'NOT RUN  {name}: {why}')
    slow = sorted(results, key=lambda r: -r[2])[:3]
    print(f'\n{len(results)} suites in {time.time() - start:.0f}s: '
          + ', '.join(f'{n} {v}' for v, n in sorted(counts.items()))
          + '   (slowest: ' + ', '.join(f'{n} {s:.0f}s' for n, _, s, _ in slow) + ')')
    return 1 if counts.get('FAIL') or counts.get('TIMEOUT') else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
