#!/usr/bin/env bash
# Install user units and initialize durable state. Activation is a separate step.
set -euo pipefail
umask 077
if [[ $# != 1 ]]; then
    echo "Usage: bash operations/install.sh /absolute/path/to/factory-checkout" >&2
    exit 2
fi
factory=$(realpath -- "$1")
package=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
base="$HOME/.local/share/rsidemo"
state="$base/operations"
units="$HOME/.config/systemd/user"
node -e 'if (Number(process.versions.node.split(".")[0]) < 24) throw Error("RSI requires Node 24+")'
python3 -c 'import sqlite3, sys; sys.exit("RSI operations requires Python 3.12+") if sys.version_info < (3, 12) else None'
if [[ "$state/" == "$factory/"* ]]; then
    echo "Choose a Factory checkout outside the RSI state directory hierarchy." >&2
    exit 1
fi
if [[ -e "$base/package" || -L "$base/package" ]]; then
    if [[ "$(realpath -- "$base/package")" != "$package" ]]; then
        echo "Existing RSI package location differs: $base/package" >&2
        exit 1
    fi
fi
mkdir -p "$state"/{controller,orchestrator,triage,view,observer-state/requests,codex-home,report-reviews,comparison-scopes}
mkdir -p "$state/planner-releases"
cd -- "$package"
args=(init --factory "$factory" --workspace "$state/controller")
if [[ ! -e "$state/controller/journal.sqlite" ]]; then
    # Bound the first source walk to the Factory's own docs, scheduler and wiring.
    # Existing installations retain their pinned profile and policy history.
    profile=$(mktemp "$state/.profile.XXXXXXXX")
    trap 'rm -f -- "$profile"' EXIT
    node --input-type=module -e '
        import {loadProfile} from "./rsi/profiles/index.js";
        const profile = loadProfile();
        profile.onboarding.included_paths = [
            "deploy/factory", "docs/architecture/factory", "jiuwenswarm/factory"
        ];
        console.log(JSON.stringify(profile));' > "$profile"
    args+=(--profile "$profile")
fi
node rsi/cli/index.js "${args[@]}" >/dev/null
if [[ ! -e "$base/package" ]]; then
    ln -s -- "$package" "$base/package"
fi
mkdir -p -- "$units/rsidemo.slice.d" "$HOME/.config/rsi-operations"
install -m 0644 operations/systemd/*.{service,timer,socket} "$units/"
install -m 0644 operations/systemd/rsidemo.slice.d/50-rsi-budget.conf "$units/rsidemo.slice.d/"
systemctl --user daemon-reload
echo "RSI user units installed. Configure the observer and operator view before activation."
