#!/bin/sh
# Build the self-contained `ovn-fabric` binary (ADR 0016 §7): the CLI, the
# library a topology imports (jsr:@adviser/ovn-fabric, mapped by deno.json
# to the copy inside), and the runtime (assets/fabric.pex) — one file, no
# Node, no Deno, no Python on the machine that runs it.
#
#   scripts/build-binary.sh OUTDIR [TARGET…]
#   scripts/build-binary.sh dist x86_64-unknown-linux-gnu aarch64-unknown-linux-gnu
#
# Without a TARGET: this machine's platform. Writes OUTDIR/ovn-fabric-<os>-<arch>.
# The PEX must be staged first (scripts/stage-pex.ts: assets/fabric.pex and
# src/pex_meta.ts), so the binary checks it like a release does.
#
# Built from a staging directory with only src/, assets/ and deno.json: in
# the repository root the package.json and the lockfile would pull every npm
# package of the repository into the binary (eslint, the AWS SDK, the deno
# npm package itself — 242 MB instead of 72 MB).
set -eu

if [ $# -lt 1 ]; then
  echo "usage: $0 OUTDIR [TARGET…]" >&2
  exit 2
fi
ROOT=$(CDPATH='' cd -- "$(dirname "$0")/.." && pwd)
mkdir -p "$1"
OUT=$(CDPATH='' cd -- "$1" && pwd)
shift

if [ ! -f "$ROOT/assets/fabric.pex" ]; then
  echo "error: no assets/fabric.pex: run scripts/stage-pex.ts first" >&2
  exit 2
fi

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/assets"
cp -R "$ROOT/src" "$ROOT/deno.json" "$STAGE/"
cp "$ROOT/assets/fabric.pex" "$STAGE/assets/"

name() {
  case "$1" in
    x86_64-unknown-linux-gnu) echo linux-x64 ;;
    aarch64-unknown-linux-gnu) echo linux-arm64 ;;
    x86_64-apple-darwin) echo darwin-x64 ;;
    aarch64-apple-darwin) echo darwin-arm64 ;;
    x86_64-pc-windows-msvc) echo windows-x64.exe ;;
    *) echo "$1" ;;
  esac
}

build() { # TARGET-or-empty
  out="$OUT/ovn-fabric-$(name "${1:-$(deno eval -p 'Deno.build.target')}")"
  (
    cd "$STAGE"
    deno compile -A --no-lock ${1:+--target "$1"} \
      --include assets/fabric.pex \
      --include src/mod.ts --include src/secret-types.ts \
      -o "$out" src/cli.ts
  )
  echo "$out"
}

if [ $# -eq 0 ]; then
  build ""
else
  for target in "$@"; do build "$target"; done
fi
