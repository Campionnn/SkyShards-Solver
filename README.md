# SkyShards local solver

Run the [greenhouse.skyshards.com](https://greenhouse.skyshards.com) greenhouse solver on your own computer.

The website normally sends your greenhouse layout to a shared server, which solves it
with a fixed time budget and a queue. This package is the same solver, running locally with
no queue, and you can give it as much time as you like.

## Setup

1. Install **64-bit Python 3.10 to 3.14** (3.13 recommended) from <https://www.python.org/downloads/>.
   On Windows tick **"Add python.exe to PATH"** in the installer.
   Python 3.15 does not work yet: OR-Tools, the solver library, has no build for it.
   It can stay installed; the start script picks a supported Python if one is there.
2. Download and unzip this package anywhere.
3. Start it:
   - **Windows:** double-click `start.bat`
   - **macOS / Linux:** run `./start.sh` in a terminal (`chmod +x start.sh` first if needed)

   The first start creates a virtual environment and installs the dependencies. Later starts are instant.
4. Leave the window open. Open <https://greenhouse.skyshards.com>, and in the calculator turn on
   **Solve locally**. The panel shows "connected" when the website can see the server.

Chrome asks once for permission to let greenhouse.skyshards.com talk to a program on your computer.
Firefox works without a prompt. Safari may block the connection entirely.

## Contributing layouts back

After each solve the local server offers the finished layout to the public server. The
public server re-checks and re-scores it independently, so a long local solve can improve the
answer everyone gets. A layout is stored when it beats the server's on the solver's own
objective: a higher score, or the same score with fewer crop priority points, or the same
score and priority points with fewer cells (the server often stops with the score settled
but an unneeded plant still in place). Only the request (grid cells, targets, priorities, effect weights)
and the layout are sent. To opt out, set `"contribute": false` in `config.json`.

Stopping a solve early still offers the best layout it had found, so a long run you
cut short is not wasted.

## Options

Edit `config.json` and restart the server. Every setting is optional; a missing
or invalid one falls back to its default and prints a note.

| Setting | Default | Meaning |
| --- | --- | --- |
| `port` | `8765` | Port the server listens on (set the same port in the website panel) |
| `solver_threads` | `8` | CP-SAT search threads; lower it on a small laptop |
| `contribute` | `true` | `false` stops uploading better layouts |
| `extra_origins` | `[]` | Extra websites allowed to use this server (skyshards.com and its subdomains always are) |

How long a solve may run is not configured here. The website sends a time limit
with each solve and it is used as given, so change it in the **Local solver**
panel on the site.

The server only listens on `127.0.0.1`; nothing outside your machine can reach it.
It keeps no solution cache, so every solve starts fresh.

## Running one solve from the command line (for scripts and AI agents)

`solve.py` runs a single solve and exits: no server, no port, no browser. Run it with the
Python of the virtual environment that `start.bat` / `start.sh` create (start the server
once first so the environment exists, then close it), from this folder:

```
.venv\Scripts\python.exe solve.py request.json       (Windows)
.venv/bin/python solve.py request.json               (macOS / Linux)
```

Use `-` or leave out the file name to read the request from stdin. `solve.py --version`
prints `{"name", "version", "ortools", "python"}` and is a quick check that the
installation works.

The request is the same JSON the website sends. A minimal one, all 100 cells and the most
gloomgourds:

```json
{
  "cells": [[0, 0], [0, 1], [0, 2], "... every [row, col] the greenhouse has, 0 to 9 ..."],
  "targets": [{"mutation": "gloomgourd", "maximize": true}]
}
```

(The `"..."` entry is a placeholder; list real `[row, col]` pairs.) The other fields are
optional: `priorities`, `effect_weights`, `buff_crops`, `locks`, `unique_crops` and
`time_limit`, all as the website sends them. The website's job body
`{"type": "greenhouse", "params": {...}}` and `{"req": {...}}` are accepted too.

**stdout** gets exactly one JSON document and nothing else: the result (`status`,
`placements`, `mutations`, `score`, `total_cells_used`, ...) with one added key, `solver`:
the version, threads used, wall time in `seconds`, the `time_limit` used, and what happened
to the contribution (`contribute`: `enabled`, `offered`, `accepted`, `detail`).
`status` is `OPTIMAL` (proven best), `FEASIBLE` (best found in the time) or `CANCELLED`
(stopped early, best layout so far).

On failure stdout gets `{"error": "...", "kind": "..."}` and the exit code says why:

| Exit code | `kind` | Meaning |
| --- | --- | --- |
| 0 | | Solved (also after Ctrl+C when a layout had been found) |
| 2 | `invalid_request` | The request is not valid JSON or not a valid solve request |
| 3 | `no_solution` | No layout satisfies the targets |
| 4 | `cancelled` | Stopped before any layout was found |
| 1 | `internal` | Something else went wrong (the traceback is on stderr) |

**stderr** gets one JSON object per line: `{"event": "start", ...}`, then
`{"event": "progress", "elapsed", "time_limit", "solutions", "best_score", "score_bound",
"stage", ...}` about every 2 seconds and whenever the layout improves, and at the end
`{"event": "done", "status", "seconds"}`. Anything else on stderr (for example OR-Tools
output) is not JSON and can be ignored.

Options:

| Option | Meaning |
| --- | --- |
| `--time-limit SECONDS` | How long to search; wins over `time_limit` in the request. Without either, the solver's own default (30 to 90 seconds, depending on the request) |
| `--threads N` | CP-SAT search threads for this run, instead of `solver_threads` in `config.json` |
| `--no-contribute` | Do not offer the layout to the public server for this run |
| `--out FILE` | Also write the result JSON to FILE |
| `--quiet` | No progress lines (errors still go to stderr) |
| `--solver-log` | Print CP-SAT's own search log on stderr, for debugging |

Ctrl+C stops the search and still prints the best layout found so far, with
`"status": "CANCELLED"`. Contributing works as in server mode (same rule, same
`"contribute": false` opt-out in `config.json`); the command waits for the upload to
finish, at most 20 seconds, before it exits.

## Same solver, same answers?

The code, objective and scoring are identical to the public server. Solves are
time-budgeted and multi-threaded, so a different CPU can explore a different part of the
search space in the same seconds and return a different (equally valid) layout. Giving the
local solver more time is the point.

## License

Copyright (C) SkyShards contributors.

This program is free software: you can redistribute it and/or modify it under the terms
of the GNU Affero General Public License as published by the Free Software Foundation,
version 3 of the License. See [LICENSE](LICENSE). If you run a modified version as a
network service, the AGPL requires you to offer its source to the users of that service.
