# remote-perfetto

Open PyTorch profiler traces that live on a remote machine, in your local
browser, **without downloading them** and with only **one** forwarded port.

[中文文档](README.zh-CN.md)

A rank of a PyTorch profile is routinely 60 MB gzipped and a merged run is over
a gigabyte. The usual options are both bad: `scp` every rank to your laptop
before you can look at it, or open them in `ui.perfetto.dev`, which parses in
the browser and gives up somewhere under its ~2 GB WASM budget.

This tool keeps the traces where they are. The machine that holds them parses
them natively, and the browser only exchanges query RPCs with it:

```
browser  ──HTTP + WebSocket──>  perfetto_server.py  ──localhost──>  trace_processor  ──>  disk
             (queries only)        (single port)       (per instance)      (the trace)
```

So a 1.5 GB trace never crosses the wire, parsing is not limited by the browser,
and everything travels over the one port you already forward. This is Perfetto's
own [large traces](https://perfetto.dev/docs/visualization/large-traces) path,
wrapped in a server that picks traces and manages the processes for you.

## What you get

| URL | What it is |
| --- | --- |
| `http://localhost:9001/` | Trace browser: the traces on disk as a collapsible tree |
| `http://localhost:9001/<instance>` | A Perfetto UI with its trace(s) already loaded over RPC |

**Trace browser.** Directories are their own rows, so ticking a run selects all
of its ranks at once, and names sort with their digits compared numerically
(`rank-2` before `rank-10`, not after it). Filtering opens whatever it matches.
The arrow at the end of a row downloads that trace, which is the only path that
copies trace bytes to the browser, and only when you ask for it.

**One trace or many.** Tick several traces and choose:

- **Launch separate instances** — one Perfetto instance per trace, each in its
  own tab, each with its own `trace_processor`.
- **Merge into one timeline** — a single instance holding all of them, so ranks
  line up against each other for comparison.

**Instances look after themselves.** They are spawned on demand, survive a
server restart, are reaped after being idle (default 2h) and respawn on the next
visit. The browser shows `parsing trace...` until `trace_processor` is ready, and
the tab of a freshly launched instance opens only at that point: Perfetto has
nothing to show while the trace is still being parsed. If a trace is unreadable
the reason is shown instead and no tab is opened, e.g. `GZIP stream incomplete,
trace is likely corrupt` for a profile that was killed mid-write.

**Pages load quickly**, which matters when the browser reaches the server
through a tunnel:

| Cost | What happens instead |
| --- | --- |
| 13 MB `frontend_bundle.js` on every visit | gzipped to ~2.6 MB, and revalidated by ETag so a repeat visit gets a 304 |
| 13 MB `trace_processor.wasm` fetched and compiled | not fetched at all: a host-side `trace_processor` answers every query |
| ~85 default plugins, each querying on trace load | narrowed to the ~23 that a torch profile can use |

## Requirements

- Linux x86-64, `git`, `python3` >= 3.8, and about 12 GB of disk for the
  upstream checkout and its build output.
- The server itself is one file and uses only the Python standard library.

## Install

```bash
git clone https://github.com/YangWang92/remote-perfetto.git
cd remote-perfetto
scripts/setup.sh
```

`scripts/setup.sh` fetches the pinned upstream Perfetto commit into
`third_party/perfetto`, applies the same-origin RPC patch, installs upstream's
build dependencies, and builds both artefacts the server needs. It skips any
step whose output already exists, so re-running it is cheap:

```bash
scripts/setup.sh --force        # rebuild the UI and trace_processor anyway
scripts/setup.sh --skip-tp      # UI only
scripts/setup.sh --jobs 32      # cap ninja's parallelism
NPM_REGISTRY=https://registry.npmmirror.com scripts/setup.sh   # if npmjs.org is blocked
```

If you would rather do it by hand, see [third_party/README.md](third_party/README.md).

## Run

```bash
TRACES=/path/to/profiles ./run.sh        # serves :9001
PORT=9002 HOST=127.0.0.1 TRACES=/data ./run.sh
```

To avoid repeating yourself, put the settings for this machine in `local.env`,
which `run.sh` sources and git ignores:

```bash
echo 'TRACES=/data/profiles' > local.env
./run.sh
```

`run.sh` is a thin wrapper; `perfetto_server.py` takes:

| Flag | Default | Meaning |
| --- | --- | --- |
| `--traces-root` | `./traces` | Directory scanned for traces |
| `--port` / `--host` | `9001` / `0.0.0.0` | Where to listen |
| `--dist` | `third_party/perfetto/out/ui/ui/dist` | Built UI |
| `--trace-processor` | the binary built next to the UI | Override the parser |
| `--state` | `instances.json` | Where instances are remembered |
| `--run-dir` | `run/` | Per-instance logs and merge archives |
| `--idle-timeout` | `2h` | Reap an idle `trace_processor` (`never` to keep) |

Files ending in `.json`, `.json.gz`, `.pftrace`, `.pftrace.gz`,
`.perfetto-trace`, `.pb`, `.pb.gz`, `.trace`, `.trace.gz` or `.gz` are listed;
archives (`.tar`, `.tar.gz`, `.tgz`, `.zip`) are not.

Then forward the single port:

```bash
ssh -L 9001:localhost:9001 <host>      # browse to http://localhost:9001/
```

A VS Code dev tunnel works too, but set the port's visibility to Public,
otherwise the requests are redirected to a login page.

## Comparing several traces

Merging is done natively, the same way as
[merging from the command line](https://perfetto.dev/docs/analysis/merging-traces):
the selected traces are packed into a TAR archive, which `trace_processor`
imports as one trace. Each rank keeps its own processes and threads, and they
line up on a shared timeline whenever their clocks can be related — which is
automatic for ranks of the same run.

Three ranks of one PyTorch run merge like this, starting within ~63 us of each
other:

```
"pid","name","slices","first_ts","last_ts"
2329863,"python",2152996,3740735820973610,3740755291765824
2329864,"python",2153004,3740735821005605,3740755305895576
2329865,"python",2153002,3740735821036799,3740755297423854
```

Two caveats. The archive is a copy of the trace bytes, so merging 64 ranks of
60 MB costs ~4 GB under `run/` (freed when the instance is removed). And
Perfetto aligns traces by clock, so merging runs recorded at *different times*
places them far apart on the timeline; that is regression comparison, which
upstream tracks in [issue 2780](https://github.com/google/perfetto/issues/2780),
not this.

## HTTP API

The trace browser is a thin client over these:

| Route | Purpose |
| --- | --- |
| `GET /api/traces` | The traces on disk, natural-sorted |
| `GET /api/instances` | Instances with their state and, on failure, the log tail |
| `POST /api/instances` | `{"traces": [...], "merge": bool, "name": "optional"}` |
| `POST /api/instances/delete` | `{"names": [...]}` |
| `GET /api/download?rel=<path>` | Download one trace |
| `* /<instance>/rpc/*` | Proxied to that instance's `trace_processor` |

## Layout

```
perfetto_server.py           the whole server: UI hosting, instances, RPC proxy
run.sh                       start it
scripts/setup.sh             one-click setup
ui-same-origin-rpc.patch     the changes made to upstream's UI
third_party/perfetto.pin     the upstream commit everything is built from
third_party/README.md        what upstream is used for, and by hand
local.env                    your machine's settings (git-ignored, optional)
```

## Notes

- The UI and `trace_processor` share a versioned SQL schema, so both must come
  from the same commit. The server warns at startup when they disagree; pairing
  a UI built from main with a released binary breaks on queries whose schema
  moved (e.g. `no such column: module`).
- Instances are served under their own sub-path, which also makes the Perfetto
  UI skip its service worker (it bails out when `location.pathname != '/'`), so
  instances stay independent and uncached.
- Each parsed trace holds real memory (~3.5 GB for three merged 1.5 GB traces),
  so remove instances you are done with.
- Merge archives are written as ustar: `trace_processor`'s TAR reader rejects
  the extended headers Python's default pax format emits.
- `trace_processor` refuses a WebSocket upgrade unless the request's `Origin` is
  allowlisted, so the proxy rewrites `Origin` to a sentinel each instance is
  launched with.
- Paths shown in the browser have your home directory collapsed to `~`, so a
  screenshot does not carry the account name. Note that Perfetto itself reports
  the loaded trace's full path in its own status.
- Viewing a trace never sends it anywhere: the only route that reads trace bytes
  is `/api/download`, behind the download arrow in the trace browser.

## Credits

Everything that draws a timeline or parses a trace here is
[Perfetto](https://perfetto.dev), by the Android Open Source Project, used under
the Apache 2.0 licence. This repository is the server that hosts it, picks
traces, and keeps the processes in line — plus a small patch so the UI can talk
to an RPC on its own origin.
