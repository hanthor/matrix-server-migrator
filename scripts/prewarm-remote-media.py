#!/usr/bin/env python3
"""Optionally fill Spindle's remote media cache after cutover.

Requests each listed remote file through Spindle's authenticated download
endpoint, which fetches it from its origin and stores it. Input is a headerless
CSV of media_origin,media_id,media_length; docs/remote-media.md has the query.
Exits 0 when the list was worked through (some files may be gone from their
origin) and 2 when Spindle itself stopped the run. Rerun to resume.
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
FILE_FAILURES = {400, 404, 413, 502, 504}
# Spindle allows an origin 60 s, then 60 s more on the legacy endpoint.
TIMEOUT = 150


class Stop(Exception):
    """Spindle, rather than one origin, is not usable."""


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


def fetch(opener, base, token, origin, media_id):
    """Return whether Spindle served the file, and therefore now holds it."""
    path = '/_matrix/client/v1/media/download/{}/{}'.format(
        urllib.parse.quote(origin, safe=':'), urllib.parse.quote(media_id, safe=''))
    request = urllib.request.Request(base + path, headers={'Authorization': 'Bearer ' + token})
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            while response.read(1 << 16):
                pass
        return True
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in FILE_FAILURES:
            return False
        raise Stop(f'Spindle answered HTTP {error.code}') from None
    except TimeoutError:
        return False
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
                served = fetch_one(*row)
            except Stop as error:
                with lock:
                    reasons.append(str(error))
                stopping.set()
                return
            with lock:
                if served:
                    counts['warmed'] += 1
                    failures[row[0]] = 0
                    state.write(json.dumps(row) + '\n')
                    state.flush()
                else:
                    counts['failed'] += 1
                    failures[row[0]] += 1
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
    parser.add_argument('--max-item-bytes', type=positive, default=100 * 2**20,
                        help='skip larger files (default: 100 MiB)')
    parser.add_argument('--workers', type=positive, default=2)
    parser.add_argument('--delay', type=seconds, default=0.5,
                        help='seconds each worker waits between files (default: 0.5)')
    parser.add_argument('--origin-failures', type=positive, default=10,
                        help='skip an origin after this many failures in a row (default: 10)')
    args = parser.parse_args(argv)

    token = args.token_file.read_text().strip()
    done = set()
    if args.state.exists():
        done = {tuple(json.loads(line)) for line in args.state.read_text().splitlines()}
    rows = []
    already = too_large = 0
    with args.media.open(newline='') as file:
        for origin, media_id, length in csv.reader(file):
            if (origin, media_id) in done:
                already += 1
            elif length and int(length) > args.max_item_bytes:
                too_large += 1
            else:
                rows.append((origin, media_id))
    rows = rows[:args.limit]

    # No proxy: the token goes only to the given server.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with args.state.open('a') as state:
        counts, stopped = prewarm(
            rows, state, lambda *row: fetch(opener, args.base_url, token, *row),
            args.workers, args.delay, args.origin_failures)
    print(json.dumps({
        'selected': len(rows), 'warmed': counts['warmed'], 'failed': counts['failed'],
        'origin_skipped': counts['origin_skipped'], 'already_warmed': already,
        'too_large': too_large, 'stopped': stopped}, indent=2))
    return 2 if stopped else 0


if __name__ == '__main__':
    sys.exit(main())
