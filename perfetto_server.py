#!/usr/bin/env python3
"""Single-port Perfetto with native, on-box trace processing.

  http://HOST:PORT/            -> browse traces on local disk, pick some,
                                  launch Perfetto instances
  http://HOST:PORT/<instance>  -> Perfetto for that trace (or several traces
                                  merged onto one timeline)

The trace file itself never crosses the network. For each instance we run a
local `trace_processor server http`, which parses the trace natively on this
machine; the browser only exchanges query RPCs with it. That keeps huge traces
(multi-GB) workable, since parsing is not bound by the browser's WASM memory
limit, and it means forwarding a single port is enough:

  browser ──HTTP/WS──> this server ──localhost──> trace_processor ──> disk

An instance can hold several traces: they are packed into a TAR archive, which
trace_processor imports as one merged trace, putting every rank/process on a
shared timeline for aligned comparison.

Requires a `trace_processor` binary (see --trace-processor) and a locally built
Perfetto UI carrying the same-origin RPC patch (PERFETTO_RPC_BASE_URL).
"""

import argparse
import atexit
import errno
import gzip
import html
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import http.server
import socketserver

DIST = None
TRACES_ROOT = None
STATE_FILE = None
TP_BIN = None
RUN_DIR = None
IDLE_TIMEOUT = None

# trace_processor only accepts a WebSocket upgrade when the request carries an
# Origin it was told to allow. Our proxy rewrites Origin to this sentinel, which
# we also pass to every trace_processor we spawn.
RPC_ORIGIN = 'http://remote-perfetto.local'

TRACE_EXTS = (
    '.json', '.json.gz', '.pftrace', '.pftrace.gz', '.perfetto-trace',
    '.perfetto_trace', '.pb', '.pb.gz', '.trace', '.trace.gz', '.gz',
)
SKIP_SUFFIXES = ('.tar.gz', '.tgz', '.zip', '.tar')

RESERVED = {'api', 'index.html', 'service_worker.js', 'service_worker.js.map',
            'favicon.ico', 'rpc', 'static', 'assets'}

_lock = threading.Lock()
_instances = {}   # name -> {traces, created, port, proc, log, archive, ...}


# ---------------------------------------------------------------- state

def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for name, v in data.items():
        if not isinstance(v, dict):
            continue
        traces = v.get('traces') or ([v['trace']] if 'trace' in v else None)
        if not traces:
            continue
        _instances[name] = new_instance(name, traces, v.get('created', 0))


def save_state():
    data = {n: {'traces': v['traces'], 'created': v['created']}
            for n, v in _instances.items()}
    tmp = STATE_FILE + '.tmp'
    try:
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        sys.stderr.write(f'[warn] cannot persist instances: {e}\n')


# ---------------------------------------------------------------- traces

def is_trace(fn):
    low = fn.lower()
    return not low.endswith(SKIP_SUFFIXES) and low.endswith(TRACE_EXTS)


def natural_key(text):
    """Sort key that orders rank-2 before rank-10 instead of after it."""
    return [int(t) if t.isdigit() else t.lower()
            for t in re.split(r'(\d+)', text)]


def path_key(rel):
    """Natural order, applied per path component so directories stay grouped."""
    return [natural_key(part) for part in rel.split('/')]


def scan_traces():
    out = []
    for dirpath, _dirs, files in os.walk(TRACES_ROOT):
        for fn in files:
            if not is_trace(fn):
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append({'rel': os.path.relpath(full, TRACES_ROOT),
                        'name': fn, 'size': st.st_size, 'mtime': st.st_mtime})
    out.sort(key=lambda x: path_key(x['rel']))
    return out


def tidy_path(text):
    """Collapse the home directory to ~ in anything the browser will render.

    The pages carry paths (the trace root, trace_processor's errors) that end up
    in screenshots, and the absolute form leaks the account name.
    """
    home = os.path.expanduser('~')
    if not text or home in ('', '/'):
        return text
    return text.replace(home + os.sep, '~' + os.sep).replace(home, '~')


def resolve_trace(rel):
    root = os.path.realpath(TRACES_ROOT)
    full = os.path.realpath(os.path.join(root, rel.lstrip('/')))
    if full != root and not full.startswith(root + os.sep):
        return None
    return full if os.path.isfile(full) else None


# ---------------------------------------------------------------- naming

def strip_trace_ext(name):
    low = name.lower()
    for ext in ('.json.gz', '.pftrace.gz', '.trace.gz', '.pb.gz', '.json',
                '.pftrace', '.perfetto-trace', '.perfetto_trace', '.pb',
                '.trace', '.gz'):
        if low.endswith(ext):
            return name[:-len(ext)]
    return name


GENERIC_DIRS = {'torch_profile', 'tb', 'profiles', 'profile', 'traces',
                'trace', 'logs', 'log', 'out', 'output'}


def slugify(rel):
    parts = [p for p in strip_trace_ext(rel).split('/') if p]
    leaf = parts[-1] if parts else 'trace'
    ctx = ''
    for p in reversed(parts[:-1]):
        if p.lower() in GENERIC_DIRS:
            continue
        ctx = p
        break
    raw = f'{ctx}-{leaf}' if ctx else leaf
    return re.sub(r'[^A-Za-z0-9._-]+', '-', raw).strip('-._').lower() or 'trace'


def merged_slug(rels):
    """A name for a merged instance: the shared part of the members' names."""
    parts = [slugify(r).split('-') for r in rels]
    common = []
    for chunk in zip(*parts):
        if all(c == chunk[0] for c in chunk):
            common.append(chunk[0])
        else:
            break
    base = '-'.join(common).strip('-') or 'merged'
    return f'{base}-merged-{len(rels)}'


def dist_top_level():
    try:
        return set(os.listdir(DIST))
    except OSError:
        return set()


def name_is_free(name):
    return (name not in _instances and name not in RESERVED
            and name not in dist_top_level())


def unique_name(base):
    if name_is_free(base):
        return base
    for i in range(2, 1000):
        if name_is_free(f'{base}-{i}'):
            return f'{base}-{i}'
    return f'{base}-{int(time.time())}'


# ------------------------------------------------- trace_processor lifecycle

def new_instance(name, traces, created=None):
    return {'traces': list(traces),
            'created': time.time() if created is None else created,
            'port': None, 'proc': None, 'preparing': False, 'error': '',
            'log': os.path.join(RUN_DIR, name + '.log'),
            'archive': os.path.join(RUN_DIR, name + '.tar')}


def archive_member_name(rel):
    """A flat, unique, ustar-safe name for a trace inside the archive.

    Traces from different runs often share a basename (rank-0.json.gz), so the
    directories are folded into the name rather than dropped.
    """
    flat = rel.replace('/', '__')
    if len(flat) > 99:   # ustar caps a plain name at 100 bytes
        tail = flat[-80:]
        flat = f'{abs(hash(rel)) % (10 ** 8):08d}__{tail}'
    return flat


def build_archive(inst):
    """Pack several traces into a TAR, which trace_processor imports merged.

    Written as ustar: trace_processor's reader rejects the extended headers
    that Python's default (pax) format emits.
    """
    sources = []
    for rel in inst['traces']:
        full = resolve_trace(rel)
        if full is None:
            raise FileNotFoundError(rel)
        sources.append((rel, full))

    archive = inst['archive']
    try:
        made = os.path.getmtime(archive)
        if all(os.path.getmtime(f) <= made for _, f in sources):
            return archive     # still current
    except OSError:
        pass

    tmp = archive + '.tmp'
    with tarfile.open(tmp, 'w', format=tarfile.USTAR_FORMAT) as tar:
        for rel, full in sources:
            tar.add(full, arcname=archive_member_name(rel))
    os.replace(tmp, archive)
    return archive


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def tp_alive(inst):
    proc = inst.get('proc')
    return proc is not None and proc.poll() is None


def tp_ready(inst):
    """trace_processor only binds its port once the trace is fully parsed."""
    port = inst.get('port')
    if not port or not tp_alive(inst):
        return False
    req = urllib.request.Request(f'http://127.0.0.1:{port}/status',
                                 data=b'', method='POST')
    try:
        with urllib.request.urlopen(req, timeout=1.5) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def tp_spawn(name, inst, path):
    """Launch trace_processor on an already-prepared path."""
    port = free_port()
    cmd = [TP_BIN, 'server', 'http',
           '--port', str(port),
           '--ip-address', '127.0.0.1',
           '--additional-cors-origins', RPC_ORIGIN,
           '--idle-timeout', IDLE_TIMEOUT,
           path]
    os.makedirs(os.path.dirname(inst['log']), exist_ok=True)
    try:
        fh = open(inst['log'], 'wb')
    except OSError:
        fh = subprocess.DEVNULL
    try:
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        inst['error'] = f'cannot start trace_processor: {e}'
        sys.stderr.write(f'[error] {name}: {inst["error"]}\n')
        return
    inst['port'] = port
    inst['proc'] = proc
    n = len(inst['traces'])
    what = inst['traces'][0] if n == 1 else f'{n} traces merged'
    sys.stderr.write(f'[tp] {name}: pid {proc.pid} port {port} <- {what}\n')


def tp_start(name, inst):
    """Ensure trace_processor is running for this instance.

    Merging means packing the traces into an archive first, which for a big
    selection is slow, so preparation and launch happen on their own thread.
    Caller holds the lock.
    """
    if tp_alive(inst) or inst.get('preparing'):
        return
    inst['preparing'] = True
    inst['error'] = ''

    def prepare():
        try:
            if len(inst['traces']) == 1:
                path = resolve_trace(inst['traces'][0])
                if path is None:
                    raise FileNotFoundError(inst['traces'][0])
            else:
                path = build_archive(inst)
        except (OSError, FileNotFoundError) as e:
            inst['error'] = f'cannot prepare trace: {e}'
            sys.stderr.write(f'[error] {name}: {inst["error"]}\n')
            inst['preparing'] = False
            return
        with _lock:
            if not tp_alive(inst):
                tp_spawn(name, inst, path)
            inst['preparing'] = False

    threading.Thread(target=prepare, daemon=True).start()


def tp_stop(inst):
    proc = inst.get('proc')
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            pass


def tp_state(inst):
    if tp_alive(inst):
        return 'ready' if tp_ready(inst) else 'starting'
    if inst.get('error'):
        return 'exited'
    if inst.get('preparing'):
        return 'merging' if len(inst['traces']) > 1 else 'starting'
    return 'exited' if inst.get('proc') is not None else 'stopped'


def log_tail(inst, nbytes=2000, lines=3):
    try:
        with open(inst['log'], 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - nbytes))
            txt = f.read().decode('utf-8', 'replace')
    except OSError:
        return ''
    # trace_processor draws progress with \r; keep only real lines.
    parts = [p.strip() for p in re.split(r'[\r\n]+', txt) if p.strip()]
    return '\n'.join(parts[-lines:])


def shutdown_all():
    with _lock:
        for inst in _instances.values():
            tp_stop(inst)


# ---------------------------------------------------------------- pages

MANAGER_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8">
<title>Perfetto - local traces</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
     background:#0f1116;color:#e7e9ee}
a{color:#7aa2ff}
header{position:sticky;top:0;z-index:20;background:#171a22;border-bottom:1px solid #262b36;
       padding:12px 20px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
header h1{font-size:15px;margin:0;font-weight:650}
.root{color:#7d8698;font-size:12px;font-family:ui-monospace,Menlo,monospace}
#q{flex:1;min-width:220px;background:#0b0d12;border:1px solid #2a3040;color:#e7e9ee;
   border-radius:8px;padding:8px 12px;font-size:14px;outline:none}
#q:focus{border-color:#3d63c7}
button{background:#2f6bd8;color:#fff;border:0;border-radius:8px;padding:8px 14px;
       font-size:13px;font-weight:600;cursor:pointer}
button:disabled{background:#2a3040;color:#6b7383;cursor:default}
button.danger{background:#3a2027;color:#ff9aa8;padding:4px 9px;font-size:12px}
section{padding:18px 20px 4px}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.09em;color:#7d8698;
   margin:0 0 10px;font-weight:650}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #1d222c;vertical-align:middle}
th{color:#7d8698;font-weight:550;font-size:12px}
tbody tr:hover{background:#161a22}
td.chk,th.chk{width:34px}
input[type=checkbox]{width:15px;height:15px;accent-color:#2f6bd8;cursor:pointer}
.dir{color:#6f7889;font-size:12px;font-family:ui-monospace,Menlo,monospace}
tr.folder td{background:#141821}
tr.folder:hover td{background:#181d27}
.tw{display:flex;align-items:center;gap:7px}
.arrow{width:12px;color:#7d8698;font-size:10px;flex:0 0 12px;user-select:none}
.fname{font-weight:650;color:#cfd6e4}
.count{color:#7d8698;font-size:11px}
.tline{border-left:1px solid #262c38;align-self:stretch;margin:-7px 0 -7px 0}
.fileleaf{font-family:ui-monospace,Menlo,monospace}
td.tree{padding-top:5px;padding-bottom:5px}
.leaf{font-weight:600;font-family:ui-monospace,Menlo,monospace}
.num{color:#a6aec0;font-variant-numeric:tabular-nums;white-space:nowrap;font-size:13px}
.inst{font-family:ui-monospace,Menlo,monospace;font-weight:650}
.muted{color:#7d8698}
.bar{position:sticky;bottom:0;background:#171a22;border-top:1px solid #262b36;
     padding:11px 20px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
#name{background:#0b0d12;border:1px solid #2a3040;color:#e7e9ee;border-radius:8px;
      padding:7px 11px;font-size:13px;width:210px;font-family:ui-monospace,Menlo,monospace}
.empty{padding:26px 20px;color:#7d8698}
.st{font-size:11px;border-radius:999px;padding:2px 9px;border:1px solid;white-space:nowrap}
.st.ready{color:#7ee2a8;border-color:#245b3d;background:#132218}
.st.starting{color:#ffd479;border-color:#5c4a1e;background:#211c10}
.st.exited{color:#ff9aa8;border-color:#5c2430;background:#22131a}
.st.stopped{color:#9aa3b4;border-color:#2f3644;background:#171b23}
.st.merging{color:#9ec5ff;border-color:#27436b;background:#111a26}
.members{margin-top:2px}
.member{color:#8b93a5;font-size:12px;font-family:ui-monospace,Menlo,monospace}
.badge{background:#1c2431;border:1px solid #2a3446;border-radius:999px;padding:1px 8px;
       font-size:11px;color:#9fb0cc;margin-left:6px}
.log{color:#ff9aa8;font-size:11px;font-family:ui-monospace,Menlo,monospace;
     white-space:pre-wrap;margin-top:3px}
td.dl,th.dl{width:34px;text-align:center}
a.dl{display:inline-block;color:#7d8698;text-decoration:none;font-size:14px;
     line-height:1;padding:2px 5px;border-radius:6px}
a.dl:hover{color:#cfd6e4;background:#232a36}
footer{padding:16px 20px 26px;color:#7d8698;font-size:12px;display:flex;
       gap:10px;align-items:center;flex-wrap:wrap}
footer a{color:#8fa8e8;text-decoration:none}
footer a:hover{text-decoration:underline}
</style></head><body>

<header>
  <h1>Perfetto</h1>
  <span class="root">__ROOT__</span>
  <input id="q" placeholder="filter traces (space = AND)" autofocus>
  <span id="count" class="muted"></span>
</header>

<section id="instwrap" style="display:none">
  <h2>Instances <span class="muted" id="tpnote"></span></h2>
  <table><tbody id="insts"></tbody></table>
</section>

<section>
  <h2>Traces on disk</h2>
  <table>
    <thead><tr>
      <th class="chk"><input type="checkbox" id="all"></th>
      <th>trace</th><th class="num">size</th><th class="num">modified</th>
      <th class="dl"></th>
    </tr></thead>
    <tbody id="rows"></tbody>
  </table>
  <div id="empty" class="empty" style="display:none">No traces found under this root.</div>
</section>

<div class="bar">
  <span id="sel">0 selected</span>
  <input id="name" placeholder="instance name (optional)">
  <button id="go" disabled>Launch separate instances</button>
  <button id="gomerge" disabled>Merge into one timeline</button>
  <span class="muted" id="hint"></span>
</div>

<footer>
  <span>Perfetto traces are read from disk by a local trace_processor; only query
        results reach the browser.</span>
  <span>&middot;</span>
  <a href="https://github.com/YangWang92/remote-perfetto" target="_blank"
     rel="noreferrer">YangWang92/remote-perfetto</a>
</footer>

<script>
let TRACES = [], INSTS = [], SEL = new Set();
// Instances launched from this page that still have to finish parsing.
const WAITING = new Set();
let NOTE = '';
// Folders start collapsed; a filter opens whatever it matches.
let EXPANDED = new Set();
let AUTO_EXPANDED = false;
let FIRST_LOAD = true;
const $ = (id) => document.getElementById(id);

const fmtSize = (n) => { const u=['B','K','M','G','T']; let i=0;
  while (n >= 1024 && i < u.length-1) { n/=1024; i++; }
  return (i ? n.toFixed(1) : n.toFixed(0)) + u[i]; };
const fmtTime = (t) => { const d=new Date(t*1000), p=(x)=>String(x).padStart(2,'0');
  return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes()); };
const split = (rel) => { const i = rel.lastIndexOf('/');
  return [i >= 0 ? rel.slice(0, i+1) : '', i >= 0 ? rel.slice(i+1) : rel]; };
const STATE_TEXT = {ready:'ready', starting:'parsing trace...',
                    merging:'packing traces...',
                    exited:'trace_processor stopped', stopped:'idle'};

function renderInsts() {
  $('instwrap').style.display = INSTS.length ? 'block' : 'none';
  const tb = $('insts'); tb.textContent = '';
  for (const it of INSTS) {
    const [dir, leaf] = split(it.traces[0]);
    const tr = document.createElement('tr');

    const a = document.createElement('a');
    a.href = '/' + it.name; a.target = '_blank'; a.rel = 'noopener';
    a.className = 'inst'; a.textContent = '/' + it.name;
    const td1 = document.createElement('td'); td1.appendChild(a);

    const td2 = document.createElement('td');
    if (it.traces.length === 1) {
      td2.innerHTML = '<span class="dir"></span><span class="leaf"></span>';
      td2.querySelector('.dir').textContent = dir;
      td2.querySelector('.leaf').textContent = leaf;
    } else {
      const head = document.createElement('div');
      head.innerHTML = '<span class="leaf"></span><span class="badge"></span>';
      head.querySelector('.leaf').textContent = 'merged timeline';
      head.querySelector('.badge').textContent = it.traces.length + ' traces';
      const list = document.createElement('div');
      list.className = 'members';
      for (const t of it.traces) {
        const d = document.createElement('div');
        d.className = 'member'; d.textContent = t;
        list.appendChild(d);
      }
      td2.append(head, list);
    }
    if (it.state === 'exited' && it.log) {
      const lg = document.createElement('div');
      lg.className = 'log'; lg.textContent = it.log;
      td2.appendChild(lg);
    }

    const td3 = document.createElement('td'); td3.className = 'num';
    const st = document.createElement('span');
    st.className = 'st ' + it.state;
    st.textContent = STATE_TEXT[it.state] || it.state;
    td3.appendChild(st);

    const del = document.createElement('button');
    del.className = 'danger'; del.textContent = 'remove';
    del.onclick = async () => {
      await fetch('api/instances/delete', {method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({names:[it.name]})});
      refresh();
    };
    const td4 = document.createElement('td'); td4.className = 'num'; td4.appendChild(del);

    tr.append(td1, td2, td3, td4);
    tb.appendChild(tr);
  }
}

function visible() {
  const terms = $('q').value.toLowerCase().split(/\s+/).filter(Boolean);
  return TRACES.filter((t) => { const s = t.rel.toLowerCase();
    return terms.every((w) => s.includes(w)); });
}

// The traces arrive already in natural order ('rank-2' before 'rank-10'), so
// the tree just preserves the order it sees.
function buildTree(list) {
  const root = {name: '', path: '', dirs: new Map(), files: [], size: 0, count: 0};
  for (const t of list) {
    const parts = t.rel.split('/');
    let node = root;
    for (let i = 0; i < parts.length - 1; i++) {
      let child = node.dirs.get(parts[i]);
      if (!child) {
        child = {name: parts[i], path: (node.path ? node.path + '/' : '') + parts[i],
                 dirs: new Map(), files: [], size: 0, count: 0};
        node.dirs.set(parts[i], child);
      }
      node = child;
    }
    node.files.push(t);
  }
  (function tally(node) {
    for (const d of node.dirs.values()) { tally(d); node.count += d.count; node.size += d.size; }
    for (const f of node.files) { node.count += 1; node.size += f.size; }
  })(root);
  return root;
}

function filesUnder(node, out = []) {
  for (const d of node.dirs.values()) { filesUnder(d, out); }
  for (const f of node.files) { out.push(f.rel); }
  return out;
}

function indent(depth) {
  const box = document.createElement('span');
  box.className = 'tw';
  for (let i = 0; i < depth; i++) {
    const bar = document.createElement('span');
    bar.className = 'tline'; bar.style.marginLeft = '7px'; bar.style.width = '11px';
    box.appendChild(bar);
  }
  return box;
}

function folderRow(node, depth, tb) {
  const open = EXPANDED.has(node.path);
  const tr = document.createElement('tr'); tr.className = 'folder';

  const rels = filesUnder(node);
  const all = rels.length > 0 && rels.every((r) => SEL.has(r));
  const cb = document.createElement('input');
  cb.type = 'checkbox'; cb.checked = all;
  cb.indeterminate = !all && rels.some((r) => SEL.has(r));
  cb.onchange = () => { rels.forEach((r) => cb.checked ? SEL.add(r) : SEL.delete(r));
                        renderRows(); syncSel(); };
  const td0 = document.createElement('td'); td0.className = 'chk'; td0.appendChild(cb);

  const td1 = document.createElement('td'); td1.className = 'tree';
  const wrap = indent(depth);
  const arrow = document.createElement('span');
  arrow.className = 'arrow'; arrow.textContent = open ? '\u25be' : '\u25b8';
  const nm = document.createElement('span');
  nm.className = 'fname'; nm.textContent = node.name;
  const cnt = document.createElement('span');
  cnt.className = 'count'; cnt.textContent = node.count + (node.count === 1 ? ' trace' : ' traces');
  wrap.append(arrow, nm, cnt);
  td1.appendChild(wrap);
  td1.style.cursor = 'pointer';
  td1.onclick = () => { open ? EXPANDED.delete(node.path) : EXPANDED.add(node.path);
                        renderRows(); };

  const td2 = document.createElement('td'); td2.className = 'num'; td2.textContent = fmtSize(node.size);
  const td3 = document.createElement('td'); td3.className = 'num';
  const td4 = document.createElement('td'); td4.className = 'dl';

  tr.append(td0, td1, td2, td3, td4);
  tb.appendChild(tr);
  return open;
}

function fileRow(t, depth, tb) {
  const tr = document.createElement('tr');

  const cb = document.createElement('input');
  cb.type = 'checkbox'; cb.checked = SEL.has(t.rel);
  cb.onchange = () => { cb.checked ? SEL.add(t.rel) : SEL.delete(t.rel);
                        renderRows(); syncSel(); };
  const td0 = document.createElement('td'); td0.className = 'chk'; td0.appendChild(cb);

  const td1 = document.createElement('td'); td1.className = 'tree';
  const wrap = indent(depth);
  const spacer = document.createElement('span'); spacer.className = 'arrow';
  const nm = document.createElement('span');
  nm.className = 'fileleaf'; nm.textContent = t.name;
  wrap.append(spacer, nm);
  td1.appendChild(wrap);
  td1.style.cursor = 'pointer';
  td1.onclick = (e) => { if (e.target.tagName !== 'INPUT') { cb.click(); } };

  const td2 = document.createElement('td'); td2.className = 'num'; td2.textContent = fmtSize(t.size);
  const td3 = document.createElement('td'); td3.className = 'num'; td3.textContent = fmtTime(t.mtime);

  const dl = document.createElement('a');
  dl.className = 'dl'; dl.textContent = '\u2193';
  dl.href = 'api/download?rel=' + encodeURIComponent(t.rel);
  dl.setAttribute('download', '');
  dl.title = 'Download ' + t.name;
  const td4 = document.createElement('td'); td4.className = 'dl'; td4.appendChild(dl);

  tr.append(td0, td1, td2, td3, td4);
  tb.appendChild(tr);
}

function renderNode(node, depth, tb) {
  for (const d of node.dirs.values()) {
    if (folderRow(d, depth, tb)) { renderNode(d, depth + 1, tb); }
  }
  for (const f of node.files) { fileRow(f, depth, tb); }
}

function renderRows() {
  const list = visible();
  $('count').textContent = list.length + ' / ' + TRACES.length;
  $('empty').style.display = list.length ? 'none' : 'block';
  const tb = $('rows'); tb.textContent = '';
  renderNode(buildTree(list), 0, tb);
  const rels = list.map((t) => t.rel);
  $('all').checked = rels.length > 0 && rels.every((r) => SEL.has(r));
}

function syncSel() {
  const n = SEL.size;
  $('sel').textContent = n + ' selected';
  $('go').disabled = n === 0;
  $('gomerge').disabled = n < 2;
  $('name').placeholder = n > 1 ? 'name prefix (optional)' : 'instance name (optional)';
  updateHint();
}

function updateHint() {
  if (NOTE) { $('hint').textContent = NOTE; return; }
  if (WAITING.size) {
    $('hint').textContent = WAITING.size +
      ' instance(s) still parsing; each tab opens once its trace is loaded';
    return;
  }
  const n = SEL.size;
  $('hint').textContent = n > 1
    ? 'separate: ' + n + ' instances - merged: one timeline with all ' + n
    : '';
}

function expandForFilter() {
  const filtering = $('q').value.trim() !== '';
  if (!filtering) {
    if (AUTO_EXPANDED) { EXPANDED.clear(); AUTO_EXPANDED = false; }
    return;
  }
  for (const t of visible()) {
    const parts = t.rel.split('/');
    let path = '';
    for (let i = 0; i < parts.length - 1; i++) {
      path = path ? path + '/' + parts[i] : parts[i];
      EXPANDED.add(path);
    }
  }
  AUTO_EXPANDED = true;
}

$('q').oninput = () => { expandForFilter(); renderRows(); };
$('all').onchange = () => {
  const rels = visible().map((t) => t.rel);
  rels.forEach((r) => $('all').checked ? SEL.add(r) : SEL.delete(r));
  renderRows(); syncSel();
};

async function launch(merge) {
  $('go').disabled = true; $('gomerge').disabled = true;
  const r = await fetch('api/instances', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({traces: [...SEL], merge,
                          name: $('name').value.trim() || null})});
  const created = await r.json();
  SEL.clear(); $('name').value = ''; NOTE = '';
  // Perfetto has nothing to show until trace_processor has parsed the trace,
  // so the tab is opened later, by openWhenReady().
  for (const c of (created.created || [])) { WAITING.add(c.name); }
  await refresh();
}
$('go').onclick = () => launch(false);
$('gomerge').onclick = () => launch(true);

async function refresh() {
  const [t, i] = await Promise.all([
    fetch('api/traces').then((r) => r.json()),
    fetch('api/instances').then((r) => r.json()),
  ]);
  TRACES = t; INSTS = i;
  openWhenReady();
  if (FIRST_LOAD) {
    FIRST_LOAD = false;
    // Show the runs straight away, but keep their contents folded.
    for (const tr of TRACES) {
      if (tr.rel.includes('/')) { EXPANDED.add(tr.rel.split('/')[0]); }
    }
  }
  renderInsts(); renderRows(); syncSel();
}

// A tab is opened only once its instance reports 'ready': before that the
// Perfetto page would connect to a trace_processor that has no trace yet and
// come up empty. An instance that dies while parsing is dropped, not opened.
function openWhenReady() {
  if (!WAITING.size) { updateHint(); return; }
  for (const it of INSTS) {
    if (!WAITING.has(it.name)) { continue; }
    if (it.state === 'ready') {
      WAITING.delete(it.name);
      if (!window.open('/' + it.name, '_blank')) {
        NOTE = 'popup blocked - open /' + it.name + ' from the list above';
      }
    } else if (it.state === 'exited') {
      WAITING.delete(it.name);
      NOTE = it.name + ' failed to parse; see the error in the list above';
    }
  }
  updateHint();
}

async function pollInstances() {
  try {
    INSTS = await fetch('api/instances').then((r) => r.json());
    renderInsts();
    openWhenReady();
  } catch (e) { /* server restarting; try again next tick */ }
}
refresh();
setInterval(pollInstances, 3000);
</script></body></html>
"""

# Plugins left enabled on instance pages. Every other plugin in the UI's default
# set runs its own trace_processor queries when a trace loads, and a torch
# profile - process/thread slices, counters and flows - has nothing for the
# Android, Chrome, kernel or recording plugins to find. This only narrows the
# defaults: anything here that the UI does not ship is ignored, and a plugin
# enabled by hand on the flags page still wins.
PROFILE_PLUGINS = [
    # UI shell.
    'dev.perfetto.CoreCommands',
    'dev.perfetto.Timeline',
    'dev.perfetto.TrackUtils',
    'dev.perfetto.Notes',
    'dev.perfetto.FlagsPage',
    'dev.perfetto.SettingsPage',
    'dev.perfetto.DeeplinkQuerystring',
    # Tracks and grouping for slices, counters and flows.
    'dev.perfetto.TraceProcessorTrack',
    'dev.perfetto.ProcessThreadGroups',
    'dev.perfetto.ProcessSummary',
    'dev.perfetto.Thread',
    'dev.perfetto.TrackEvent',
    'dev.perfetto.StandardGroups',
    'dev.perfetto.GlobalGroups',
    'dev.perfetto.FlowEventsPanel',
    'dev.perfetto.AutoPinAndExpandTracks',
    # Querying and trace info.
    'dev.perfetto.QueryPage',
    'dev.perfetto.QueryLog',
    'dev.perfetto.SqlModules',
    'dev.perfetto.DebugTracks',
    'dev.perfetto.TraceInfoPage',
    'dev.perfetto.TraceMetadata',
    # Lining two windows up on the same time axis.
    'dev.perfetto.TimelineSync',
]


# Text assets are worth compressing: the frontend bundle alone is 13MB, and the
# browser usually reaches this server through a tunnel rather than loopback.
COMPRESSIBLE = {'.js', '.css', '.html', '.json', '.map', '.svg', '.wasm'}
_gz_cache = {}
_gz_lock = threading.Lock()


def dist_asset(full, want_gzip):
    """Return (bytes, is_gzipped) for a UI asset, compressing each file once."""
    st = os.stat(full)
    stamp = (st.st_mtime_ns, st.st_size)
    ext = os.path.splitext(full)[1].lower()
    if want_gzip and ext in COMPRESSIBLE and st.st_size > 1024:
        with _gz_lock:
            hit = _gz_cache.get(full)
        if hit and hit[0] == stamp:
            return hit[1], True
        with open(full, 'rb') as f:
            data = f.read()
        gz = gzip.compress(data, 6)
        if len(gz) < len(data):
            with _gz_lock:
                _gz_cache[full] = (stamp, gz)
            return gz, True
        return data, False
    with open(full, 'rb') as f:
        return f.read(), False


# Injected ahead of Perfetto's own bootstrap: point the RPC at this origin (the
# server proxies it to this instance's trace_processor) and skip the "use the
# preloaded trace?" prompt, since the RPC exists for this trace only.
BOOTSTRAP = """<script>
(function () {
  var dir = location.pathname.replace(/\\/+$/, '');
  window.PERFETTO_RPC_BASE_URL = location.origin + dir + '/rpc/';
  window.PERFETTO_AUTO_RPC = true;
  window.PERFETTO_PLUGINS = __PLUGINS__;
})();
</script>
"""


def instance_page():
    with open(os.path.join(DIST, 'index.html'), encoding='utf-8') as f:
        page = f.read()
    boot = BOOTSTRAP.replace('__PLUGINS__', json.dumps(PROFILE_PLUGINS))
    i = page.find('<body')
    if i >= 0:
        j = page.find('>', i)
        if j >= 0:
            return page[:j + 1] + '\n' + boot + page[j + 1:]
    return boot + page


# ---------------------------------------------------------------- http

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'LocalPerfetto/2.0'
    protocol_version = 'HTTP/1.1'

    CTYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript',
              '.css': 'text/css', '.json': 'application/json',
              '.wasm': 'application/wasm', '.png': 'image/png',
              '.svg': 'image/svg+xml', '.woff2': 'font/woff2',
              '.map': 'application/json', '.ico': 'image/x-icon'}

    # -- small helpers

    def _head(self, status, ctype, length, extra=()):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(length))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()

    def _body(self, status, data, ctype, extra=()):
        self._head(status, ctype, len(data), extra)
        if self.command != 'HEAD':
            self.wfile.write(data)

    def _json(self, obj, status=200):
        self._body(status, json.dumps(obj).encode('utf-8'), 'application/json')

    def _text(self, status, msg):
        self._body(status, msg.encode('utf-8'), 'text/plain; charset=utf-8')

    def _redirect(self, to):
        self.send_response(301)
        self.send_header('Location', to)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _read_json(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
            return json.loads(self.rfile.read(n) or b'{}')
        except (ValueError, OSError):
            return None

    def _send_dist(self, rel):
        root = os.path.realpath(DIST)
        full = os.path.realpath(os.path.join(root, rel))
        if full != root and not full.startswith(root + os.sep):
            return self._text(403, 'forbidden')
        if not os.path.isfile(full):
            return self._text(404, 'not found')
        accepts_gzip = 'gzip' in (self.headers.get('Accept-Encoding') or '')
        try:
            st = os.stat(full)
            # The version directory is not a good cache key: rebuilding the UI
            # from the same checkout reuses it. So revalidate every asset, and
            # answer with a 304 rather than 13MB when nothing changed.
            etag = '"%x-%x%s"' % (st.st_mtime_ns, st.st_size,
                                  '-gz' if accepts_gzip else '')
            extra = [('Cache-Control', 'no-cache'), ('ETag', etag),
                     ('Vary', 'Accept-Encoding')]
            if self.headers.get('If-None-Match') == etag:
                self._head(304, self.CTYPES.get(
                    os.path.splitext(full)[1].lower(),
                    'application/octet-stream'), 0, extra)
                return
            data, gzipped = dist_asset(full, accepts_gzip)
        except OSError:
            return self._text(404, 'not found')
        if gzipped:
            extra.append(('Content-Encoding', 'gzip'))
        ext = os.path.splitext(full)[1].lower()
        self._body(200, data, self.CTYPES.get(ext, 'application/octet-stream'),
                   extra)

    def _download(self, rel):
        full = resolve_trace(rel)
        if full is None:
            return self._text(404, 'no such trace')
        # Flat name, so ranks from different runs don't collide in ~/Downloads.
        name = re.sub(r'[^\w.@-]+', '_', rel.strip('/').replace('/', '__'))
        try:
            size = os.path.getsize(full)
            self._head(200, 'application/octet-stream', size,
                       [('Content-Disposition', 'attachment; filename="%s"' % name),
                        ('Cache-Control', 'no-store')])
            if self.command == 'HEAD':
                return
            with open(full, 'rb') as f:
                shutil.copyfileobj(f, self.wfile, 1 << 20)
        except OSError:
            pass    # gone, or the browser cancelled the download

    # -- RPC proxy

    def _proxy_rpc(self, name, rest, query):
        with _lock:
            inst = _instances.get(name)
            if inst is None:
                return self._text(404, 'no such instance')
            tp_start(name, inst)          # respawn if it died or was reaped
            port = inst.get('port')
        if not port:
            return self._text(503, 'trace_processor could not be started')

        upstream_path = '/' + '/'.join(rest)
        if query:
            upstream_path += '?' + query

        is_upgrade = (self.headers.get('Upgrade', '').lower() == 'websocket')

        try:
            up = socket.create_connection(('127.0.0.1', port), timeout=15)
        except OSError as e:
            if e.errno == errno.ECONNREFUSED:
                # Still parsing: the port is only bound once the trace is in.
                return self._text(503, 'trace_processor is still parsing the trace')
            return self._text(502, f'cannot reach trace_processor: {e}')

        head = [f'{self.command} {upstream_path} HTTP/1.1\r\n',
                f'Host: 127.0.0.1:{port}\r\n',
                # trace_processor rejects a WebSocket upgrade unless the Origin
                # is one it was told to allow.
                f'Origin: {RPC_ORIGIN}\r\n']
        for k, v in self.headers.items():
            if k.lower() in ('host', 'origin', 'connection', 'referer'):
                continue
            head.append(f'{k}: {v}\r\n')
        # Without an upgrade we rely on upstream EOF to delimit the response.
        head.append('Connection: upgrade\r\n' if is_upgrade else 'Connection: close\r\n')
        head.append('\r\n')

        self.close_connection = True
        try:
            up.sendall(''.join(head).encode('latin-1'))
            n = int(self.headers.get('Content-Length') or 0)
            if n:
                up.sendall(self.rfile.read(n))
        except OSError as e:
            up.close()
            return self._text(502, f'upstream write failed: {e}')

        up.settimeout(None)

        def to_client():
            try:
                while True:
                    b = up.recv(65536)
                    if not b:
                        break
                    self.wfile.write(b)
                    self.wfile.flush()
            except OSError:
                pass

        if not is_upgrade:
            to_client()
            up.close()
            return

        # WebSocket: relay raw frames both ways until either side hangs up.
        t = threading.Thread(target=to_client, daemon=True)
        t.start()
        try:
            while True:
                b = self.rfile.read1(65536)
                if not b:
                    break
                up.sendall(b)
        except OSError:
            pass
        try:
            up.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        t.join(timeout=30)
        up.close()

    # -- api

    def _create(self, payload):
        requested = payload.get('traces') or []
        merge = bool(payload.get('merge')) and len(requested) > 1
        want = re.sub(r'[^A-Za-z0-9._-]+', '-',
                      (payload.get('name') or '').strip()).strip('-._').lower()

        created, errors = [], []
        traces = []
        for rel in requested:
            if resolve_trace(rel):
                traces.append(rel)
            else:
                errors.append({'trace': rel, 'error': 'not found'})

        # Merged: all the traces land in one instance. Otherwise: one each.
        groups = [traces] if merge else [[rel] for rel in traces]

        with _lock:
            for group in groups:
                if not group:
                    continue
                existing = next((n for n, v in _instances.items()
                                 if v['traces'] == group), None)
                if existing and not want:
                    tp_start(existing, _instances[existing])
                    created.append({'name': existing, 'traces': group, 'reused': True})
                    continue
                if want:
                    base = want if len(groups) == 1 else f'{want}-{slugify(group[0])}'
                elif len(group) > 1:
                    base = merged_slug(group)
                else:
                    base = slugify(group[0])
                name = unique_name(base)
                inst = new_instance(name, group)
                _instances[name] = inst
                tp_start(name, inst)
                created.append({'name': name, 'traces': group, 'reused': False})
            save_state()
        self._json({'created': created, 'errors': errors})

    def _delete(self, payload):
        gone = []
        with _lock:
            for n in payload.get('names') or []:
                inst = _instances.pop(n, None)
                if inst is not None:
                    tp_stop(inst)
                    try:
                        os.remove(inst['archive'])
                    except OSError:
                        pass
                    gone.append(n)
            if gone:
                save_state()
        self._json({'deleted': gone})

    def _list_instances(self):
        with _lock:
            items = list(_instances.items())
        out = []
        for n, inst in items:
            state = tp_state(inst)
            note = ''
            if state == 'exited':
                note = tidy_path(inst.get('error') or log_tail(inst))
            out.append({'name': n, 'traces': inst['traces'],
                        'created': inst.get('created', 0), 'state': state,
                        'port': inst.get('port'), 'log': note})
        out.sort(key=lambda x: (-x['created'], x['name']))
        return out

    # -- routing

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)
        seg = [s for s in path.split('/') if s]

        # An instance's RPC is proxied; everything else is a small JSON API.
        if len(seg) >= 2 and seg[1] == 'rpc':
            with _lock:
                known = seg[0] in _instances
            if known:
                return self._proxy_rpc(seg[0], seg[2:], u.query)

        payload = self._read_json()
        if payload is None:
            return self._text(400, 'bad json')
        if path.rstrip('/') == '/api/instances':
            return self._create(payload)
        if path.rstrip('/') == '/api/instances/delete':
            return self._delete(payload)
        self._text(404, 'not found')

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)

        if path in ('/', '/index.html'):
            page = MANAGER_HTML.replace('__ROOT__',
                                        html.escape(tidy_path(TRACES_ROOT)))
            return self._body(200, page.encode('utf-8'), 'text/html; charset=utf-8')
        if path.rstrip('/') == '/api/traces':
            return self._json(scan_traces())
        if path.rstrip('/') == '/api/instances':
            return self._json(self._list_instances())
        if path.rstrip('/') == '/api/download':
            q = urllib.parse.parse_qs(u.query)
            return self._download(q.get('rel', [''])[0])

        seg = [s for s in path.split('/') if s]
        if not seg:
            return self._text(404, 'not found')

        with _lock:
            known = seg[0] in _instances
        if not known:
            return self._send_dist('/'.join(seg))

        name, rest = seg[0], seg[1:]
        if not rest:
            if not path.endswith('/'):
                return self._redirect(path + '/')   # so relative assets resolve
            return self._body(200, instance_page().encode('utf-8'),
                              'text/html; charset=utf-8')
        if rest[0] == 'rpc':
            return self._proxy_rpc(name, rest[1:], u.query)
        return self._send_dist('/'.join(rest))

    def log_message(self, fmt, *args):
        sys.stderr.write('[http] %s\n' % (fmt % args))


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def warn_version_skew():
    """The UI and trace_processor must be the same build to share a schema."""
    ui_version = next((d for d in sorted(dist_top_level()) if d.startswith('v')), None)
    try:
        out = subprocess.run([TP_BIN, '--version'], capture_output=True,
                             text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return
    m = re.search(r'(v[\w.-]+)', out)
    tp_version = m.group(1) if m else None
    if ui_version and tp_version and ui_version != tp_version:
        sys.stderr.write(
            f'[warn] UI is {ui_version} but trace_processor is {tp_version}. '
            f'Mismatched builds fail on queries whose schema changed; build '
            f'trace_processor from the same checkout:\n'
            f'[warn]   tools/gn gen out/linux --args=\'is_debug=false\' && '
            f'tools/ninja -C out/linux trace_processor_shell\n')


def default_trace_processor(here):
    """Prefer the binary built from the same checkout as the UI.

    The UI and trace_processor speak a versioned API: a released binary paired
    with a UI built from main fails on queries whose schema moved on.
    """
    built = os.path.join(here, 'third_party/perfetto/out/linux/trace_processor_shell')
    if os.access(built, os.X_OK):
        return os.path.realpath(built)
    return os.path.realpath(os.path.join(here, 'bin/trace_processor'))


def main():
    global DIST, TRACES_ROOT, STATE_FILE, TP_BIN, RUN_DIR, IDLE_TIMEOUT
    here = os.path.dirname(os.path.realpath(__file__))
    ap = argparse.ArgumentParser()
    ap.add_argument('--dist', default=os.path.join(here, 'third_party/perfetto/out/ui/ui/dist'))
    ap.add_argument('--traces-root', default=os.path.join(here, 'traces'))
    ap.add_argument('--trace-processor', default=None,
                    help='defaults to the trace_processor built alongside the UI')
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=9001)
    ap.add_argument('--state', default=os.path.join(here, 'instances.json'))
    ap.add_argument('--run-dir', default=os.path.join(here, 'run'))
    ap.add_argument('--idle-timeout', default='2h',
                    help="reap an idle trace_processor after this long ('never' to keep)")
    args = ap.parse_args()

    DIST = os.path.realpath(args.dist)
    TRACES_ROOT = os.path.realpath(os.path.expanduser(args.traces_root))
    STATE_FILE = os.path.realpath(args.state)
    TP_BIN = os.path.realpath(os.path.expanduser(args.trace_processor)) \
        if args.trace_processor else default_trace_processor(here)
    RUN_DIR = os.path.realpath(args.run_dir)
    IDLE_TIMEOUT = args.idle_timeout

    if not os.path.isfile(os.path.join(DIST, 'index.html')):
        sys.exit(f'no index.html under --dist {DIST} (build the UI first)')
    if not os.path.isdir(TRACES_ROOT):
        sys.exit(f'--traces-root does not exist: {TRACES_ROOT}\n'
                 f'point it at your traces, e.g. TRACES=/path/to/profiles ./run.sh')
    if not os.access(TP_BIN, os.X_OK):
        sys.exit(f'trace_processor not executable: {TP_BIN}')
    warn_version_skew()
    os.makedirs(RUN_DIR, exist_ok=True)

    load_state()
    atexit.register(shutdown_all)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: sys.exit(0))

    try:
        srv = Server((args.host, args.port), Handler)
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        sys.exit(f'port {args.port} is already in use on this machine; '
                 f'pick another with PORT=<n> ./run.sh (or --port)')
    shown = 'localhost' if args.host in ('0.0.0.0', '', '::') else args.host
    print(f'dist            : {DIST}', flush=True)
    print(f'traces root     : {TRACES_ROOT}', flush=True)
    print(f'trace_processor : {TP_BIN}', flush=True)
    print(f'instances       : {STATE_FILE} ({len(_instances)} loaded)', flush=True)
    print(f'listening       : {args.host}:{args.port}', flush=True)
    print(f'OPEN            : http://{shown}:{args.port}/', flush=True)
    try:
        srv.serve_forever()
    finally:
        shutdown_all()


if __name__ == '__main__':
    main()
