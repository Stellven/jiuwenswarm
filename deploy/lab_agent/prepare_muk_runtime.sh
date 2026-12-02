#!/usr/bin/env bash
# Assemble the two reviewed source trees in a new directory for the mailbox worker or receiver.
set -euo pipefail

if [[ $# != 1 ]]; then
    echo "Usage: $0 NEW_RUNTIME_DIRECTORY" >&2
    exit 2
fi
repo=$(cd "$(dirname "$0")/../.." && pwd)
pin=b05166d03d80e81a90c6c536c38452fec88bd74f
if ! git -C "$repo" cat-file -e "$pin^{commit}"; then
    echo "Fetch m2-muk-2 from Stellven/jiuwenswarm to obtain the pinned factory commit $pin." >&2
    exit 1
fi
dest=$1
mkdir -- "$dest"
git -C "$repo" archive "$pin" jiuwenswarm/factory jiuwenswarm/__init__.py | tar -xf - -C "$dest"
mkdir -- "$dest/jiuwenswarm/lab_agent"
cp -- "$repo"/jiuwenswarm/lab_agent/*.py "$dest/jiuwenswarm/lab_agent/"
echo "Prepared Spark mailbox runtime in $dest (factory $pin)"
