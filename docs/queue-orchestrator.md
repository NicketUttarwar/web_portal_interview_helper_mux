# Queue full-auto runner

The bridge drains `queue.txt` one entry at a time. An entry is one YouTube video, or up to five that become one episode. The public page keeps showing it until it is finished. Publishing the page stays on its usual period, and a removal is included in the next publish.

## Command

Working directory is the `interview_helper_mux` checkout (`product_dir`). The interpreter is that checkout's `.venv/bin/python`.

```bash
.venv/bin/python -m interview_mux orchestrate \
  --mode full-auto \
  --url 'https://www.youtube.com/watch?v=VIDEO_ID'
```

An entry made from several videos repeats `--url` once per video, in order.

The portal starts that command and waits for the process to exit. When a try fails after the run was created, the next try is `orchestrate --mode full-auto --run-id RUN`, so finished work is kept.

The child inherits the bridge environment so the product can find its tools. `PYTHONPATH`, `MUX_*`, and AWS credential variables are removed first. Portal secrets stay inside the publisher.

## Tries

| How the child ended | What happens to the entry |
|---|---|
| **0** | Success. Removed. |
| **2** | The command was rejected. Removed. |
| **76** | The full episode failed and only a plain fallback was made. Removed, recorded as `fallback`, not as a success. |
| **74** | Not enough disk space. Stays, and is tried again after `retry_hold_seconds`. No try is used up. |
| Killed by a signal, or the portal stopped | Stays, and the same run continues. No try is used up, up to 10 kills. |
| **75** or any other code before a run exists | Stays, and is tried again after `retry_hold_seconds`. Three tries in all. |
| Any other code after a run exists | The run is resumed up to `resume_attempts` (3) times, after 5, 10 and 15 minutes. The last try adds `--finish-plain`, which may end in a plain episode (76). Otherwise it is removed as failed. |

While an entry waits, the next one runs. `ASSETS/orchestrations/retries.json` holds the run id, the counts and the time of the next try for each entry.

## Several videos in one entry

The first field of the line holds the links separated by spaces. The title field is then a JSON list with one title per video, and the lookup field a comma list. Lines with one video keep their old format. A group is a duplicate only when the same videos are queued in the same order.

`groups_enabled` in `config/app.defaults.json` turns this off. The page then shows the form for a single link, because `status.json` says `max_videos: 1`.

## Order

- The first line of `queue.txt` that is not waiting for a later try is the episode that runs.
- After that child exits on its own, the bridge waits `orchestrate_gap_seconds` (5) before starting whatever is now first.
- The wait applies between items. An empty queue starts the next accepted URL without an extra wait.
- A line that is not a YouTube URL is recorded as a failure and removed without starting the product.
- When `.venv/bin/python` is missing, the bridge logs that once and leaves the queue unchanged.

## Records

Each attempt gets a folder under `ASSETS/orchestrations/{utc-stamp}-{video_id}-{suffix}/`:

- `request.json` — URL, product argv, working directory, start time
- `stdout.log` and `stderr.log` — the child output
- `result.json` — outcome (`success`, `fallback`, `failed`, `retry` or `interrupted`), return code, signal, reason, end time, and whether the URL was removed
- `exit_code.txt` — the product process exit code, written so a later portal process can read it

`ASSETS/orchestrations/current.json` holds the living child pid and the URL. If the portal is killed hard and that pid is still alive, the next start adopts it and does not launch a second episode. When that adopted child exits, the table above applies.

## Stopping the portal

A normal stop ends the child, writes `result.json` with outcome `interrupted`, and leaves the entry at the front of `queue.txt`. The next `./scripts/run.sh` finds no living pid and resumes the same run.
