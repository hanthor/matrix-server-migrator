#!/usr/bin/env python3
"""Optionally fill Spindle's remote media cache after cutover.

Requests each listed remote file through Spindle's authenticated download
endpoint, which fetches it from its origin and stores it. Input is a headerless
CSV of media_origin,media_id,media_length; docs/remote-media.md has the query.
Exits 0 when the list was worked through (some files may be gone from their
origin) and 2 when the input was unusable or a problem with Spindle or the state
file stopped the run. Rerun to resume.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
import http.client
import json
from pathlib import Path
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

# Spindle's answers about one file. Anything else (a rejected token, rate
# limiting, a storage error) would repeat for every file, so it ends the run.
FILE_FAILURES = {400, 404}
# The origin delivered the file, but it is over Spindle's media.max_upload_bytes.
TOO_LARGE = 413
# From a proxy in front of Spindle: either one slow file, or Spindle is down.
GATEWAY_FAILURES = {502, 504}
# Spindle allows an origin 60 s, then 60 s more on the legacy endpoint.
TIMEOUT = 150
CHECK_TIMEOUT = 30
# Spindle's default media.max_upload_bytes; it does not store larger files.
MAX_ITEM_BYTES = 50 * 2**20


class Stop(Exception):
    """The run cannot continue, for a reason that is not about one origin."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def base_url(value):
    url = urllib.parse.urlsplit(value)
    loopback = url.hostname in {'localhost', '127.0.0.1', '::1'}
    if not url.hostname or not (url.scheme == 'https' or (url.scheme == 'http' and loopback)):
        raise argparse.ArgumentTypeError('use https, or http on loopback')
    if url.path not in {'', '/'} or url.query or url.fragment or url.username is not None:
        raise argparse.ArgumentTypeError('use only a scheme, host and port')
    return value.rstrip('/')


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return number


def seconds(value):
    number = float(value)
    if not 0 <= number <= 3600:
        raise argparse.ArgumentTypeError('must be from 0 to 3600')
    return number


def read_token(path):
    token = path.read_text(errors='replace').strip()
    # http.client would quote a token it cannot send in its error message.
    if not token or not all('!' <= character <= '~' for character in token):
        raise ValueError(f'{path}: expected one access token')
    return token


def read_state(path):
    """Return the warmed files, and how many damaged lines were ignored."""
    done = set()
    damaged = 0
    if path.exists():
        for line in path.read_bytes().splitlines():
            if not line.strip():
                continue
            try:
                origin, media_id = json.loads(line)
                done.add((origin, media_id))
            except (ValueError, TypeError):  # cut short when a run was killed
                damaged += 1
    return done, damaged


def open_state(path):
    """Open for appending whole lines, after ending any partial last line."""
    # Unbuffered, so that a failed write is not repeated on close.
    state = path.open('ab', buffering=0)
    if state.tell() and not path.read_bytes().endswith(b'\n'):
        state.write(b'\n')
    return state


def read_media(path):
    """Yield (origin, media ID, length or 0 if unknown) for each CSV row."""
    with path.open(newline='', encoding='utf-8-sig') as file:
        reader = csv.reader(file)
        try:
            for row in reader:
                if len(row) < 2 and not ''.join(row).strip():
                    continue
                if len(row) != 3 or not row[0] or not row[1] or not (
                        row[2] == '' or row[2].isdecimal()):
                    raise ValueError('expected media_origin,media_id,media_length')
                yield row[0], row[1], int(row[2] or 0)
        except (ValueError, csv.Error) as error:
            raise ValueError(f'{path}, line {reader.line_num}: {error}') from None


def check_spindle(opener, base, problem):
    """Stop unless Spindle still answers a request that involves no origin."""
    path = '/_matrix/client/versions'
    try:
        opener.open(base + path, timeout=CHECK_TIMEOUT).close()
    except (OSError, http.client.HTTPException) as error:
        raise Stop(f'{problem}, and then {path} failed: {error}') from None


def fetch(opener, base, token, origin, media_id):
    """Return 'warmed' if Spindle now holds the file, else 'failed' or 'too_large'."""
    path = '/_matrix/client/v1/media/download/{}/{}'.format(
        urllib.parse.quote(origin, safe=':[]'), urllib.parse.quote(media_id, safe=''))
    request = urllib.request.Request(base + path, headers={'Authorization': 'Bearer ' + token})
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            while response.read(1 << 16):
                pass
        return 'warmed'
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == TOO_LARGE:
            return 'too_large'
        if error.code in GATEWAY_FAILURES:
            check_spindle(opener, base, f'HTTP {error.code} for a file')
        elif error.code not in FILE_FAILURES:
            raise Stop(f'Spindle answered HTTP {error.code}') from None
        return 'failed'
    except TimeoutError:
        check_spindle(opener, base, 'A file timed out')
        return 'failed'
    except (OSError, http.client.HTTPException) as error:
        raise Stop(f'Spindle connection failed: {type(error).__name__}') from None


def prewarm(rows, state, fetch_one, workers, delay, origin_failures):
    """Fetch rows in order, appending each success to the open state file."""
    counts = Counter()
    failures = Counter()  # consecutive, per origin
    lock = threading.Lock()
    stopping = threading.Event()
    reasons = []
    pending = iter(rows)

    def work():
        while not stopping.is_set():
            with lock:
                row = next(pending, None)
                if row is None:
                    return
                if failures[row[0]] >= origin_failures:
                    counts['origin_skipped'] += 1
                    continue
            try:
                outcome = fetch_one(*row)
            except Stop as error:
                with lock:
                    reasons.append(str(error))
                stopping.set()
                return
            with lock:
                counts[outcome] += 1
                failures[row[0]] = failures[row[0]] + 1 if outcome == 'failed' else 0
                if outcome == 'warmed':
                    try:
                        state.write((json.dumps(row) + '\n').encode())
                    except OSError as error:
                        reasons.append(f'cannot write the state file: {error}')
                        stopping.set()
                        return
            stopping.wait(delay)

    with ThreadPoolExecutor(workers) as pool:
        tasks = [pool.submit(work) for _ in range(workers)]
        try:
            for task in tasks:
                task.result()
        finally:
            stopping.set()
    return counts, reasons[0] if reasons else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('media', type=Path, help='CSV of media_origin,media_id,media_length')
    parser.add_argument('--base-url', type=base_url, required=True, help='Spindle client API')
    parser.add_argument('--token-file', type=Path, required=True, help='file holding an access token')
    parser.add_argument('--state', type=Path, required=True, help='record of warmed files, for resuming')
    parser.add_argument('--limit', type=positive, help='request at most this many files')
    parser.add_argument('--max-item-bytes', type=positive, default=MAX_ITEM_BYTES,
                        help='skip larger files (default: 50 MiB)')
    parser.add_argument('--workers', type=positive, default=2)
    parser.add_argument('--delay', type=seconds, default=0.5,
                        help='seconds each worker waits between files (default: 0.5)')
    parser.add_argument('--origin-failures', type=positive, default=10,
                        help='skip an origin after this many failures in a row (default: 10)')
    args = parser.parse_args(argv)

    rows = []
    already = too_large = 0
    try:
        token = read_token(args.token_file)
        done, damaged = read_state(args.state)
        for origin, media_id, length in read_media(args.media):
            if (origin, media_id) in done:
                already += 1
            elif length > args.max_item_bytes:
                too_large += 1
            else:
                rows.append((origin, media_id))
        state_file = open_state(args.state)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if damaged:
        print(f'{args.state}: ignored {damaged} damaged line(s)', file=sys.stderr)
    rows = rows[:args.limit]

    # No proxy: the token goes only to the given server.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with state_file as state:
        counts, stopped = prewarm(
            rows, state, lambda *row: fetch(opener, args.base_url, token, *row),
            args.workers, args.delay, args.origin_failures)
    print(json.dumps({
        'selected': len(rows), 'warmed': counts['warmed'], 'failed': counts['failed'],
        'origin_skipped': counts['origin_skipped'], 'already_warmed': already,
        'too_large': too_large + counts['too_large'], 'stopped': stopped}, indent=2))
    return 2 if stopped else 0


if __name__ == '__main__':
    sys.exit(main())
