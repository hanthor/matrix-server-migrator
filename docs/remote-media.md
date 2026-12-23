# Remote media after cutover

The importer copies media uploaded by local users. It does not copy Synapse's
cache of other servers' media: every `remote_media_cache` row (9,557 for
`reilly.asia`) is skipped. Spindle fetches a remote file from its origin the
first time a client asks for it, then serves its own copy.

## First-load latency

Expect avatars, images and files from other servers to appear slowly the first
time they are opened after cutover, and at normal speed after that.

- The first request waits until Spindle has the whole file from the origin and
  has stored it. How long that takes depends on the origin and the file size;
  it was not measured for this migration.
- A thumbnail or avatar also needs the whole original on its first load.
- Spindle `26496c9` gives the origin 60 seconds, then up to 60 more on the
  legacy endpoint. A slow or dead origin can hold a request for about two
  minutes before it fails with 404. Failures are not cached, so each later
  request tries again.
- Media that the origin has deleted, or whose origin is gone, cannot be
  fetched. Synapse's copy may be the only one, so keep the source media
  backup if that matters.

## Optional pre-warm

[`scripts/prewarm-remote-media.py`](../scripts/prewarm-remote-media.py) moves
that wait to the background by requesting the files before users do. Skipping
it loses nothing: on-demand fetching works either way. Run it only after
cutover, when Spindle is live and its federation works.

1. List the files from the frozen or restored Synapse database, most recently
   used first. Quarantined media is left out.

   ```sh
   psql -X -d synapse -v ON_ERROR_STOP=1 -c "COPY (
     SELECT media_origin, media_id, media_length FROM remote_media_cache
     WHERE quarantined_by IS NULL
     ORDER BY last_access_ts DESC NULLS LAST
   ) TO STDOUT WITH (FORMAT csv)" > remote-media.csv
   ```

2. Check that the media store has room. The total size in bytes is:

   ```sh
   python3 -c 'import csv,sys; print(sum(int(r[2] or 0) for r in csv.reader(sys.stdin) if r))' < remote-media.csv
   ```

3. Put an access token for any local user in a file only you can read, and
   start with a small batch:

   ```sh
   python3 scripts/prewarm-remote-media.py remote-media.csv \
     --base-url https://matrix.example.org --token-file token \
     --state remote-media.state --limit 500
   ```

   Run it again to continue, without `--limit` to do the rest. Files already
   in the state file are not requested again; failed ones are. It is safe to
   interrupt a run: a damaged line in the state file is ignored, and at worst
   that file is requested once more.

It uses two workers, each pausing half a second between files, so that it does
not crowd out users or flood an origin; change this with `--workers` and
`--delay`. Files over 50 MiB are skipped. That is Spindle's default
`media.max_upload_bytes`, above which it fetches a file but refuses to store it;
if you changed that setting, set `--max-item-bytes` to the same value. After 10
failures in a row from one origin, the rest of that origin's files are skipped
for that run (`--origin-failures`).

The report counts files as `warmed`, `failed` or skipped. Some failures are
normal, since old media disappears. If nearly everything failed, check that
Spindle can reach other servers: it answers 404 for that too, so the script
cannot tell the difference.

Exit status 2 means the run did not finish. Either an input file was unusable,
which is reported before anything is requested, or the cause is in `stopped`:
for example the token expired (HTTP 401), storage failed (HTTP 500) or the state
file could not be written. Fix it and run the script again.

A reverse proxy in front of Spindle answers 502 or 504 both when Spindle is down
and when one file takes too long. After either, or a timeout, the script requests
`/_matrix/client/versions`. If that fails too, the run stops; otherwise only the
file counts as failed. If many files fail this way while Spindle is up, the
proxy's timeout is probably shorter than the two minutes a slow origin can take.
Raise it, or use a `--base-url` that reaches Spindle directly.

The list and state file show which remote media your users have viewed. Keep
them private and delete them, and the token, when finished.
