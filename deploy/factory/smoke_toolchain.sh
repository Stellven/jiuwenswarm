#!/bin/sh
# Toolchain checks inside the factory image (run by deploy/factory/smoke.sh, step "toolchain"):
#   Java and tla2tools.jar ($FACTORY_TLA2TOOLS) for the planner's TLC checks: TLC model-checks a four-state spec;
#   Node.js and npm for JS checks and frontend builds.
# Writes only under a factory-scratch-* directory in $TMPDIR (removed on exit); works on a read-only root filesystem.
set -eu

java -version 2>&1 | head -n 1
if [ -z "${FACTORY_TLA2TOOLS:-}" ] || [ ! -f "$FACTORY_TLA2TOOLS" ]; then
  echo "smoke_toolchain: FACTORY_TLA2TOOLS is unset or missing: '${FACTORY_TLA2TOOLS:-}'" >&2
  exit 1
fi
echo "tla2tools: $FACTORY_TLA2TOOLS ($(wc -c < "$FACTORY_TLA2TOOLS") bytes)"
echo "node $(node --version), npm $(npm --version)"

work=$(mktemp -d "${TMPDIR:-/tmp}/factory-scratch-tlc.XXXXXX")
trap 'rm -rf "$work"' EXIT INT TERM HUP
cat > "$work/Smoke.tla" <<'EOF'
---- MODULE Smoke ----
EXTENDS Naturals
VARIABLE x
Init == x = 0
Next == x < 3 /\ x' = x + 1
Bounded == x <= 3
====
EOF
printf 'INIT Init\nNEXT Next\nINVARIANT Bounded\n' > "$work/Smoke.cfg"
if ! (cd "$work" && java -XX:+UseSerialGC -Xmx256m -cp "$FACTORY_TLA2TOOLS" tlc2.TLC \
        -workers 1 -deadlock -metadir "$work/states" Smoke.tla) > "$work/tlc.log" 2>&1 \
   || ! grep -q 'Model checking completed. No error has been found.' "$work/tlc.log"; then
  cat "$work/tlc.log" >&2
  echo "smoke_toolchain: TLC did not complete cleanly" >&2
  exit 1
fi
grep -E 'distinct states found' "$work/tlc.log" | tail -n 1
echo "toolchain: PASS"
