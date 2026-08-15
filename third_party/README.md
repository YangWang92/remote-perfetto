# third_party

## perfetto

Upstream: <https://github.com/google/perfetto>, Apache 2.0 licence, copyright
The Android Open Source Project.

`scripts/setup.sh` clones it into `third_party/perfetto` (git-ignored, ~7 GB once
built) at the commit pinned in [`perfetto.pin`](perfetto.pin), and builds two
things out of it:

| Artefact | Used for |
| --- | --- |
| `out/ui/ui/dist` | The Perfetto UI, served by `perfetto_server.py` |
| `out/linux/trace_processor_shell` | Parses each trace natively and answers the UI's queries |

Both must come from the *same* commit: they share a versioned SQL schema, so a UI
built from main paired with a released binary breaks on queries whose schema
moved. The server checks this at startup and warns.

### The patch

`../ui-same-origin-rpc.patch` is applied to the checkout. Upstream hardcodes the
RPC endpoint to `127.0.0.1:<rpc_port>`, which would need a second forwarded port,
and always warms up the WASM engine. The patch adds three knobs that the server
sets on each instance page:

| Knob | Effect |
| --- | --- |
| `window.PERFETTO_RPC_BASE_URL` | Reach the RPC on this page's own origin, under the instance's `/rpc/` prefix, so it can be proxied through one port |
| `window.PERFETTO_AUTO_RPC` | Skip the "use the preloaded trace?" prompt (the RPC exists for exactly one trace), and skip the 13 MB WASM engine warmup that a host-side `trace_processor` makes pointless |
| `window.PERFETTO_PLUGINS` | Narrow the plugins enabled by default; it can only remove from upstream's own default set |

It also allows the same-origin `ws:`/`wss:` endpoint in the UI's CSP.

### Doing it by hand

What `scripts/setup.sh` runs, if you would rather drive it yourself:

```bash
# 1. the pinned checkout
mkdir -p third_party/perfetto && cd third_party/perfetto
git init
git remote add origin https://github.com/google/perfetto.git
git fetch --depth 1 origin "$(grep -v '^#' ../perfetto.pin)"
git checkout FETCH_HEAD

# 2. the patch
git apply ../../ui-same-origin-rpc.patch

# 3. upstream build dependencies (--ui is additive: node and pnpm on top of the
#    C++ toolchain that trace_processor needs)
export npm_config_registry=https://registry.npmmirror.com   # only if npmjs.org is blocked
python3 tools/install-build-deps --ui

# 4. the UI bundle
ui/build

# 5. the native parser (about a minute on a many-core box)
tools/gn gen out/linux --args='is_debug=false'
tools/ninja -C out/linux trace_processor_shell
```

### Bumping the pin

Put the new commit in `perfetto.pin`, then:

```bash
git -C third_party/perfetto stash            # park the patch
git -C third_party/perfetto fetch --depth 1 origin <new-sha>
git -C third_party/perfetto checkout FETCH_HEAD
scripts/setup.sh --force                     # re-apply, rebuild both artefacts
```

Rebuild *both* artefacts, never just one. If the patch stops applying, rebase it
against the new tree and regenerate it with
`git -C third_party/perfetto diff > ui-same-origin-rpc.patch`.
