#!/usr/bin/env bash
# Checks that the h2o checkout (third_party/h2o) holds exactly the pinned commit plus patches/, i.e. that it has no changes (edits,
# new files, leftovers of a deleted patch) that no patch accounts for. Exits with 1, listing the differences, if it does.
#
# Both sides are built as git trees in throwaway index files, leaving the checkout and its index untouched: the expected one from
# HEAD with the patches applied, the actual one from the working tree (untracked files included, ignored ones excluded).
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
h2o="$root/third_party/h2o"

if [ ! -d "$h2o/.git" ]; then
    echo "error: no h2o checkout in third_party/h2o; run make first" >&2
    exit 1
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
git_h2o() { git -C "$h2o" "$@"; }

# expected: HEAD + patches, in the order the Makefile applies them ($(sort ...) sorts bytewise)
GIT_INDEX_FILE="$tmp/expected" git_h2o read-tree HEAD
mapfile -t patches < <(LC_ALL=C compgen -G "$root/patches/h2o-*.patch" | LC_ALL=C sort)
for p in "${patches[@]}"; do
    if ! GIT_INDEX_FILE="$tmp/expected" git_h2o apply --cached "$p"; then
        echo "error: $(basename "$p") does not apply to the pinned h2o commit" >&2
        exit 1
    fi
done
expected="$(GIT_INDEX_FILE="$tmp/expected" git_h2o write-tree)"

# actual: the working tree, starting from a copy of the real index so that unchanged files need not be hashed again
cp "$(git_h2o rev-parse --path-format=absolute --git-path index)" "$tmp/actual"
GIT_INDEX_FILE="$tmp/actual" git_h2o add -A -- . ':(exclude).patched'
actual="$(GIT_INDEX_FILE="$tmp/actual" git_h2o write-tree)"

if [ "$expected" = "$actual" ]; then
    exit 0
fi

{
    echo "error: third_party/h2o has changes that patches/ does not account for:"
    git_h2o diff --stat "$expected" "$actual" | sed 's/^/    /'
    echo
    echo "To see them:      git -C third_party/h2o diff $expected $actual"
    echo "To discard them:  make clean-checkout   (saves them to a .diff in third_party/ first, then resets, re-patches, rebuilds)"
    echo "To keep them, turn them into a patch in patches/."
} >&2
exit 1
