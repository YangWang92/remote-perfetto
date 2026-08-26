#!/usr/bin/env bash
# One-click setup for remote-perfetto.
#
# Fetches the pinned upstream Perfetto checkout into third_party/, applies the
# same-origin RPC patch, and builds the two artefacts the server needs:
#
#   third_party/perfetto/out/ui/ui/dist          the patched UI bundle
#   third_party/perfetto/out/linux/trace_processor_shell   the native parser
#
# Every step is skipped when its output is already there, so re-running is
# cheap; pass --force to rebuild anyway.
#
#   scripts/setup.sh                     # everything that is missing
#   scripts/setup.sh --force             # rebuild UI and trace_processor
#   scripts/setup.sh --skip-tp           # UI only
#   NPM_REGISTRY=https://registry.npmmirror.com scripts/setup.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CHECKOUT="$ROOT/third_party/perfetto"
PIN_FILE="$ROOT/third_party/perfetto.pin"
PATCH="$ROOT/ui-same-origin-rpc.patch"
REPO="${PERFETTO_REPO:-https://github.com/google/perfetto.git}"
DIST="$CHECKOUT/out/ui/ui/dist/index.html"
TP_BIN="$CHECKOUT/out/linux/trace_processor_shell"
NODE_BIN="$CHECKOUT/buildtools/linux64/nodejs/bin/node"

# Upstream install-build-deps pins Node and Clang for linux-x64 only.
# On linux-arm64 we drop in official Node and compile with the system GCC.
host_arch="$(uname -m)"
is_linux_arm64=0
if [ "$host_arch" = "aarch64" ] || [ "$host_arch" = "arm64" ]; then
  is_linux_arm64=1
fi

do_deps=1 do_ui=1 do_tp=1 force=0 jobs='' ref=''

usage() {
  # The header comment above is the help text; stop at the first line of code.
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' \
    "${BASH_SOURCE[0]}"
  exit 0
}

while [ $# -gt 0 ]; do
  case "$1" in
    --skip-deps) do_deps=0 ;;
    --skip-ui)   do_ui=0 ;;
    --skip-tp)   do_tp=0 ;;
    --force)     force=1 ;;
    --jobs)      jobs="$2"; shift ;;
    --ref)       ref="$2"; shift ;;
    -h|--help)   usage ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
  shift
done

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
skip() { printf '    (skip) %s\n' "$*"; }
die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- preflight
step 'Checking prerequisites'
for tool in git python3 curl; do
  command -v "$tool" >/dev/null || die "$tool is required"
done
if [ "$is_linux_arm64" = 1 ]; then
  command -v g++ >/dev/null || die "g++ is required on linux-arm64 (no hermetic Clang)"
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' \
  || die "python3 >= 3.8 is required"
[ -f "$PATCH" ] || die "patch not found: $PATCH"

avail=$(df -BG --output=avail "$ROOT" 2>/dev/null | tail -1 | tr -dc '0-9')
if [ -n "$avail" ] && [ "$avail" -lt 15 ]; then
  echo "    warning: only ${avail}G free; a full checkout plus builds needs ~12G"
fi
printf '    git %s, python %s\n' \
  "$(git --version | awk '{print $3}')" \
  "$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')"

# ---------------------------------------------------------------- checkout
pin="${ref:-$(grep -v '^#' "$PIN_FILE" | tr -d '[:space:]')}"
[ -n "$pin" ] || die "no commit pinned in $PIN_FILE"

step "Fetching Perfetto at ${pin:0:12}"
if [ -d "$CHECKOUT/.git" ]; then
  head=$(git -C "$CHECKOUT" rev-parse HEAD)
  if [ "$head" = "$pin" ]; then
    skip "already at the pinned commit"
  else
    echo "    warning: checkout is at ${head:0:12}, pinned is ${pin:0:12}"
    echo "    to move it (this discards the patch, re-applied below):"
    echo "      git -C third_party/perfetto stash"
    echo "      git -C third_party/perfetto fetch --depth 1 origin $pin"
    echo "      git -C third_party/perfetto checkout FETCH_HEAD"
  fi
else
  mkdir -p "$CHECKOUT"
  git -C "$CHECKOUT" init -q
  git -C "$CHECKOUT" remote add origin "$REPO" 2>/dev/null || true
  # A single commit is ~250MB; the full history is several times that and the
  # build only ever needs this one tree.
  if ! git -C "$CHECKOUT" fetch -q --depth 1 origin "$pin"; then
    echo '    server refused a fetch by sha, falling back to a full clone'
    git -C "$CHECKOUT" fetch -q origin
  fi
  git -C "$CHECKOUT" checkout -q FETCH_HEAD
  echo "    checked out $(git -C "$CHECKOUT" describe --tags 2>/dev/null || echo "$pin")"
fi

# ---------------------------------------------------------------- patch
step 'Applying the same-origin RPC patch'
if git -C "$CHECKOUT" apply --reverse --check "$PATCH" 2>/dev/null; then
  skip 'already applied'
elif git -C "$CHECKOUT" apply --check "$PATCH" 2>/dev/null; then
  git -C "$CHECKOUT" apply "$PATCH"
  echo '    applied'
else
  die "the patch does not apply to this checkout; is it at ${pin:0:12}?"
fi

# Official Node matches the version in third_party/perfetto/tools/install-build-deps.
# tools/node always looks under buildtools/linux64/nodejs, even on arm64.
ensure_linux_arm64_nodejs() {
  [ -x "$NODE_BIN" ] && return 0
  local ver=22.23.1
  local dest="$CHECKOUT/buildtools/linux64/nodejs"
  local tmp url
  echo "    upstream has no linux-arm64 Node pin; installing Node $ver"
  url="https://nodejs.org/dist/v${ver}/node-v${ver}-linux-arm64.tar.xz"
  tmp="$(mktemp -d)"
  curl -fL --retry 3 -o "$tmp/node.tar.xz" "$url"
  tar -xJf "$tmp/node.tar.xz" -C "$tmp"
  mkdir -p "$(dirname "$dest")"
  rm -rf "$dest"
  mv "$tmp/node-v${ver}-linux-arm64" "$dest"
  rm -rf "$tmp"
  [ -x "$NODE_BIN" ] || die "failed to install Node.js at $NODE_BIN"
  echo "    $($NODE_BIN --version) -> $NODE_BIN"
}

# ---------------------------------------------------------------- build deps
step 'Installing upstream build dependencies'
if [ "$do_deps" = 0 ]; then
  skip 'asked to skip'
elif [ "$force" = 0 ] \
     && [ -x "$NODE_BIN" ] \
     && { [ "$is_linux_arm64" = 1 ] || [ -d "$CHECKOUT/buildtools/linux64/clang" ]; }; then
  skip 'node and clang already present'
else
  # --ui is additive: it brings node and pnpm on top of the C++ toolchain that
  # trace_processor needs. linux-arm64 has no hermetic Node/Clang pins.
  [ -n "${NPM_REGISTRY:-}" ] && export npm_config_registry="$NPM_REGISTRY"
  (cd "$CHECKOUT" && python3 tools/install-build-deps --ui)
  if [ "$is_linux_arm64" = 1 ]; then
    ensure_linux_arm64_nodejs
  fi
fi
[ "$do_deps" = 0 ] || [ -x "$NODE_BIN" ] || die "Node.js missing at $NODE_BIN"

# ui/build compiles Emscripten WASM (x64-only hermetic emsdk). remote-perfetto
# talks to a host trace_processor, so plant UMD stubs and pass --no-wasm.
plant_arm64_wasm_stubs() {
  local dts="$CHECKOUT/gn/standalone/wasm_typescript_declaration.d.ts"
  local js wasm_dir name
  js="$(cat <<'EOF'
var Factory = function () {
  return Promise.reject(new Error(
    'WASM is not built on linux-arm64; remote-perfetto uses host trace_processor'));
};
if (typeof exports === 'object' && typeof module === 'object') {
  module.exports = Factory;
  module.exports.default = Factory;
}
EOF
)"
  for spec in \
    'wasm:traceconv' \
    'wasm:proto_utils' \
    'wasm:trace_processor' \
    'wasm_memory64:trace_processor_memory64'
  do
    wasm_dir="$CHECKOUT/out/ui/${spec%%:*}"
    name="${spec#*:}"
    mkdir -p "$wasm_dir"
    printf '%s\n' "$js" > "$wasm_dir/${name}.js"
    cp "$dts" "$wasm_dir/${name}.d.ts"
    : > "$wasm_dir/${name}.wasm"
  done
  # ui/build still invokes emcc for syntaqlite-perfetto.wasm even with --no-wasm.
  local emcc="$CHECKOUT/buildtools/linux64/emsdk/emscripten/emcc"
  mkdir -p "$(dirname "$emcc")"
  cat > "$emcc" <<'EOF'
#!/usr/bin/env bash
# linux-arm64 stub: hermetic emsdk is x64-only. Honour -o and exit.
out=""
prev=""
for arg in "$@"; do
  if [ "$prev" = "-o" ]; then out="$arg"; fi
  prev="$arg"
done
if [ -n "$out" ]; then
  mkdir -p "$(dirname "$out")"
  : > "$out"
fi
exit 0
EOF
  chmod +x "$emcc"
  # First pnpm install can miss rolldown's optional native binding.
  if ! ls "$CHECKOUT/ui/node_modules/.pnpm"/@rolldown+binding-linux-arm64-gnu@* \
       >/dev/null 2>&1; then
    (cd "$CHECKOUT/ui" && ../tools/pnpm add --no-save \
      @rolldown/binding-linux-arm64-gnu@1.2.3)
  fi
  echo '    planted WASM stubs (linux-arm64 has no hermetic emsdk)'
}

# ---------------------------------------------------------------- build UI
step 'Building the Perfetto UI'
if [ "$do_ui" = 0 ]; then
  skip 'asked to skip'
elif [ "$force" = 0 ] && [ -f "$DIST" ]; then
  skip "already built ($(cd "$CHECKOUT/out/ui/ui/dist" && ls -d v* 2>/dev/null | head -1))"
else
  if [ "$is_linux_arm64" = 1 ]; then
    plant_arm64_wasm_stubs
    (cd "$CHECKOUT" && ui/build --no-wasm)
  else
    (cd "$CHECKOUT" && ui/build)
  fi
fi

# ---------------------------------------------------------------- build TP
step 'Building trace_processor'
if [ "$do_tp" = 0 ]; then
  skip 'asked to skip'
elif [ "$force" = 0 ] && [ -x "$TP_BIN" ]; then
  skip "already built ($("$TP_BIN" --version 2>/dev/null | head -1))"
else
  gn_args='is_debug=false'
  if [ "$is_linux_arm64" = 1 ]; then
    # No hermetic Clang for linux-arm64; use the host GCC.
    gn_args='is_debug=false is_system_compiler=true is_clang=false'
    # NVIDIA Grace (and some other aarch64 hosts) use 64K pages. Upstream
    # forces 16K ELF alignment, which the loader then rejects.
    page_size="$(getconf PAGE_SIZE 2>/dev/null || echo 4096)"
    if [ "$page_size" -gt 16384 ]; then
      echo "    host page size ${page_size}; lifting ELF max-page-size"
      sed -i "s/max-page-size=16384/max-page-size=${page_size}/" \
        "$CHECKOUT/gn/standalone/BUILD.gn"
      gn_args="$gn_args extra_ldflags=\"-Wl,-z,max-page-size=${page_size}\""
    fi
  fi
  (cd "$CHECKOUT" \
   && tools/gn gen out/linux --args="$gn_args" \
   && tools/ninja -C out/linux ${jobs:+-j "$jobs"} trace_processor_shell)
fi

# ---------------------------------------------------------------- done
step 'Ready'
ui_version=$(cd "$CHECKOUT/out/ui/ui/dist" 2>/dev/null && ls -d v* 2>/dev/null | head -1)
printf '    UI              : %s (%s)\n' "$CHECKOUT/out/ui/ui/dist" "${ui_version:-missing}"
printf '    trace_processor : %s\n' "$TP_BIN"
cat <<'NEXT'

Start it with the directory that holds your traces:

    TRACES=/path/to/profiles ./run.sh

then forward the one port and open it:

    ssh -L 9001:localhost:9001 <host>      # http://localhost:9001/
NEXT
