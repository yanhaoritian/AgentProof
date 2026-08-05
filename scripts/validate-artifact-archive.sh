#!/bin/sh
set -eu

archive="${1:-}"
if [ -z "$archive" ] || [ ! -f "$archive" ]; then
    echo "artifact archive is missing" >&2
    exit 2
fi

entries="$(mktemp)"
details="$(mktemp)"
trap 'rm -f "$entries" "$details"' EXIT

tar -tzf "$archive" >"$entries"
tar -tvzf "$archive" >"$details"

while IFS= read -r entry; do
    normalized="${entry#./}"
    [ -z "$normalized" ] && continue
    case "$entry" in
        /*)
            echo "artifact archive contains an absolute path" >&2
            exit 3
            ;;
    esac
    case "/$normalized/" in
        */../*)
            echo "artifact archive contains path traversal" >&2
            exit 3
            ;;
    esac
done <"$entries"

# Content-addressed artifacts contain only directories and regular files.
# Reject links, devices, FIFOs and any unfamiliar tar entry type before extraction.
if awk 'substr($0, 1, 1) != "d" && substr($0, 1, 1) != "-" { bad = 1 } END { exit bad }' "$details"; then
    :
else
    echo "artifact archive contains a non-regular entry" >&2
    exit 4
fi
