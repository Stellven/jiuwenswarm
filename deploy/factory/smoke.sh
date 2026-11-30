#!/bin/sh
# One-command container smoke for the software factory image (POSIX sh).
#
#   deploy/factory/smoke.sh [--arch amd64|arm64] [--image REF] [--keep] [--only build,toolchain,scheduler,pytest,delivery]
#
# Builds the factory image for the host architecture (or --arch; another architecture needs binfmt/QEMU),
# or reuses --image REF, and runs inside it:
#   toolchain  deploy/factory/smoke_toolchain.sh: java -version, $FACTORY_TLA2TOOLS present, TLC checks a tiny spec, node/npm
#   scheduler  scripts/factory/smoke_scheduler.py (five scheduler scenarios, fake model)
#   pytest     a fast spot subset of tests/factory (core, delivery, parallel)
#   delivery   a single-machine loopback: a lab manager and the factory in separate containers with separate
#              volumes, a synthetic two-shard pack: first send, re-send 0 bytes, one-shard change, corrupt blob refused,
#              then the lab side admits every delivered release after verifying each blob
# Prints a PASS/FAIL summary and exits non-zero on any failure.
#
# Without --keep everything it created is removed on exit (also on failure or Ctrl-C): containers, the compose
# network and volumes, the token directory and, when it built one, its throwaway image tag. All objects carry
# the labels org.jiuwenswarm.factory=1 and org.jiuwenswarm.factory.smoke=1.
#
# Environment: SMOKE_CPUS (2), SMOKE_MEMORY (1g) cap each container; SMOKE_SHARD_MIB (2) sizes the pack shards;
# SMOKE_BUILD_ARGS adds docker build flags (for example "--build-arg EXTRAS=test --progress plain").
set -eu

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
COMPOSE_FILE="$ROOT/deploy/factory/compose.smoke.yaml"
ARCH=""
IMAGE=""
KEEP=0
ONLY="build,toolchain,scheduler,pytest,delivery"
while [ $# -gt 0 ]; do
  case "$1" in
    --arch) ARCH=$2; shift 2 ;;
    --arch=*) ARCH=${1#*=}; shift ;;
    --image) IMAGE=$2; shift 2 ;;
    --image=*) IMAGE=${1#*=}; shift ;;
    --keep) KEEP=1; shift ;;
    --only) ONLY=$2; shift 2 ;;
    --only=*) ONLY=${1#*=}; shift ;;
    -h|--help) sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "smoke.sh: unknown option $1" >&2; exit 2 ;;
  esac
done
if [ -z "$ARCH" ]; then
  case "$(uname -m)" in
    x86_64|amd64) ARCH=amd64 ;;
    aarch64|arm64) ARCH=arm64 ;;
    *) echo "smoke.sh: unknown host architecture $(uname -m); pass --arch" >&2; exit 2 ;;
  esac
fi
wants() { case ",$ONLY," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }

# Git Bash on Windows: keep container paths as written and hand Windows paths to the docker CLI.
MSYS_NO_PATHCONV=1; export MSYS_NO_PATHCONV
hostpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s\n' "$1"; fi; }

RUN_ID="$(date +%Y%m%d%H%M%S)-$$"
PROJECT="factory-smoke-$$"
# Ownership labels shared with "jiuwenswarm-factory cleanup" (jiuwenswarm/factory/cleanup.py): image labels carry
# no timestamp (it would change the image ID of every rebuild); containers add .created.
LABELS="--label org.jiuwenswarm.factory=1 --label org.jiuwenswarm.factory.smoke=1 --label org.jiuwenswarm.factory.task=container-smoke --label org.jiuwenswarm.factory.smoke.run=$RUN_ID"
RUN_LABELS="$LABELS --label org.jiuwenswarm.factory.created=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
CPUS=${SMOKE_CPUS:-2}
MEMORY=${SMOKE_MEMORY:-1g}
BUILT=0
SECRETS=""
if [ -z "$IMAGE" ]; then IMAGE="jiuwenswarm-factory:smoke-$ARCH-$$"; BUILD=1; else BUILD=0; fi
RESULTS=""
FAILED=0

record() {  # record <PASS|FAIL> <step> <seconds> [note]
  RESULTS="$RESULTS
$(printf '  %-4s  %-10s %5ss  %s' "$1" "$2" "$3" "${4:-}")"
  [ "$1" = PASS ] || FAILED=1
}

cleanup() {
  status=$?
  trap - EXIT INT TERM HUP
  if [ "$KEEP" = 1 ]; then
    echo "--keep: left project $PROJECT, image $IMAGE, secrets ${SECRETS:-none}"
  else
    if [ -n "$SECRETS" ]; then
      FACTORY_IMAGE=$IMAGE SMOKE_SECRETS=$(hostpath "$SECRETS") \
        docker compose -p "$PROJECT" -f "$(hostpath "$COMPOSE_FILE")" down -v --remove-orphans --timeout 5 >/dev/null 2>&1 || true
    fi
    for id in $(docker ps -aq --filter "label=org.jiuwenswarm.factory.smoke.run=$RUN_ID" 2>/dev/null); do
      docker rm -f -v "$id" >/dev/null 2>&1 || true
    done
    [ -n "$SECRETS" ] && rm -rf "$SECRETS"
    if [ "$BUILT" = 1 ]; then docker image rm "$IMAGE" >/dev/null 2>&1 || true; fi
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

now() { date +%s; }
echo "factory container smoke: arch linux/$ARCH, image $IMAGE, run $RUN_ID"

# ---- build -----------------------------------------------------------------------------------------------------
if [ "$BUILD" = 1 ]; then
  t0=$(now)
  REVISION=${SMOKE_REVISION:-$(git -C "$(hostpath "$ROOT")" rev-parse HEAD 2>/dev/null || echo unknown)}
  # shellcheck disable=SC2086
  if DOCKER_BUILDKIT=1 docker build --platform "linux/$ARCH" -f "$(hostpath "$ROOT/deploy/factory/Dockerfile")" \
        -t "$IMAGE" $LABELS --build-arg "REVISION=$REVISION" ${SMOKE_BUILD_ARGS:-} "$(hostpath "$ROOT")"; then
    BUILT=1
    size=$(docker image inspect -f '{{.Size}}' "$IMAGE")
    record PASS build $(( $(now) - t0 )) "image $(( size / 1048576 )) MiB, revision $(printf %.12s "$REVISION")"
  else
    record FAIL build $(( $(now) - t0 )) "docker build failed"
    printf '%s\n' "$RESULTS"; exit 1
  fi
else
  docker image inspect "$IMAGE" >/dev/null 2>&1 || { echo "smoke.sh: image $IMAGE not found" >&2; exit 2; }
fi

# A throwaway container per step: non-root, read-only root filesystem, capped, removed with its anonymous volumes.
in_image() {
  # shellcheck disable=SC2086
  docker run --rm $RUN_LABELS --platform "linux/$ARCH" --cpus "$CPUS" --memory "$MEMORY" \
    --read-only --tmpfs /tmp:rw,exec,size=512m --tmpfs /home/factory:rw,size=16m \
    "$IMAGE" "$@"
}

step() {  # step <name> <command...>
  step_name=$1; shift
  step_t0=$(now)
  echo "---- $step_name"
  if "$@"; then record PASS "$step_name" $(( $(now) - step_t0 )); else record FAIL "$step_name" $(( $(now) - step_t0 )); fi
}

if wants toolchain; then
  step toolchain in_image sh deploy/factory/smoke_toolchain.sh
fi

if wants scheduler; then
  step scheduler in_image python scripts/factory/smoke_scheduler.py
fi

if wants pytest; then
  step pytest in_image python -m pytest -q -p no:cacheprovider -o addopts= --asyncio-mode=auto \
    tests/factory/test_smoke_scheduler.py tests/factory/test_lab_release.py tests/factory/test_lab_http.py \
    tests/factory/test_parallel_dag.py tests/factory/test_node_finalize_typed.py tests/factory/test_scheduler_dispatch.py \
    tests/factory/test_smoke_container.py
fi

delivery() {
  SECRETS=$(mktemp -d "${TMPDIR:-/tmp}/factory-smoke-secrets.XXXXXX")
  for name in factory_lab_token lab_token; do
    # Readable by the container user (uid 10001); the directory itself stays private to this user.
    od -An -N24 -tx1 /dev/urandom | tr -d ' \n' > "$SECRETS/$name"
    chmod 0644 "$SECRETS/$name"
  done
  export FACTORY_IMAGE="$IMAGE" SMOKE_SECRETS="$(hostpath "$SECRETS")" SMOKE_CPUS="$CPUS" SMOKE_MEMORY="$MEMORY"
  compose() { docker compose -p "$PROJECT" -f "$(hostpath "$COMPOSE_FILE")" "$@"; }
  compose up -d --wait lab-manager || return 1
  compose run --rm --no-deps factory || return 1
  compose exec -T lab-manager python deploy/factory/smoke_delivery.py lab-admit /var/lib/lab/mailbox || return 1
}
if wants delivery; then
  step delivery delivery
fi

echo
echo "factory container smoke summary (linux/$ARCH):$RESULTS"
if [ "$FAILED" = 0 ]; then echo "PASS"; else echo "FAIL"; fi
[ "$FAILED" = 0 ]
