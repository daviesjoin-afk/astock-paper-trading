#!/usr/bin/env bash
set -euo pipefail

live_scripts=${LIVE_SCRIPTS:-/opt/astock-live/scripts}
evolution_scripts=${EVOLUTION_SCRIPTS:-/opt/astock-live-evolution/scripts}
files=(live_ai.py live_quote_feed.py intraday_evolution.py)

mkdir -p -- "$evolution_scripts"
stage=$(mktemp -d -- "$evolution_scripts/.sync-live-trees.XXXXXX")
cleanup() {
    for file in "${files[@]}"; do
        rm -f -- "$stage/$file"
    done
    rmdir -- "$stage"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Stage every copy before changing the tree. Each rename stays on the
# destination filesystem so readers never see a partially written module.
for file in "${files[@]}"; do
    cp -p -- "$live_scripts/$file" "$stage/$file"
done
for file in "${files[@]}"; do
    mv -fT -- "$stage/$file" "$evolution_scripts/$file"
done
for file in "${files[@]}"; do
    if ! cmp -s -- "$live_scripts/$file" "$evolution_scripts/$file"; then
        printf 'sync-live-trees: verification failed for %s\n' "$file" >&2
        exit 1
    fi
done
