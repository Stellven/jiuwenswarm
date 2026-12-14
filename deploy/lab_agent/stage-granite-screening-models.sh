#!/usr/bin/env bash
# Stage the two IBM Granite GGUF packs used for same-quantization Lab controls.
set -euo pipefail

usage() {
  printf 'Usage: %s <model-directory>\n' "$0"
}

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

if [[ $# == 1 && ( $1 == --help || $1 == -h ) ]]; then
  usage
  exit 0
fi
if [[ $# != 1 || -z $1 ]]; then
  usage >&2
  exit 2
fi

repository=ibm-granite/granite-4.0-h-tiny-GGUF
revision=240a43d5efe7bdcfa4205b0019bb95e4cc6e5315
mkdir -p -- "$1"
model_dir=$(cd -- "$1" && pwd -P)
exec 9<"$model_dir"
flock -x 9

verify_model() {
  local file=$1 size=$2 expected=$3 actual
  [[ -f $file && ! -L $file ]] || fail "Expected a regular model file at $file."
  [[ $(stat -c %s -- "$file") == "$size" ]] || fail "Size mismatch at $file."
  actual=$(sha256sum <"$file")
  [[ ${actual%% *} == "$expected" ]] || fail "SHA-256 mismatch at $file."
}

pack_manifest() {
  local name=$1 size=$2 digest=$3
  cat <<EOF
{
  "format": "factory.pack-manifest/1",
  "source": {"repository": "$repository", "revision": "$revision"},
  "files": [
    {"name": "$name", "bytes": $size, "sha256": "$digest"}
  ]
}
EOF
}

stage_model() {
  local quantization=$1 size=$2 digest=$3 temporary
  local name="granite-4.0-h-tiny-$quantization.gguf"
  local model="$model_dir/$name"
  local partial="$model_dir/.$name.$revision.partial"
  local manifest="$model_dir/${name%.gguf}.pack-manifest.json"

  if [[ -e $manifest || -L $manifest ]]; then
    [[ -f $manifest && ! -L $manifest ]] && cmp -s -- "$manifest" <(pack_manifest "$name" "$size" "$digest") \
      || fail "Existing pack manifest differs at $manifest. Use a separate staging directory."
  fi

  if [[ -e $model || -L $model ]]; then
    verify_model "$model" "$size" "$digest"
  else
    if [[ -e $partial || -L $partial ]]; then
      [[ -f $partial && ! -L $partial ]] || fail "Expected a regular partial download at $partial."
      [[ $(stat -c %s -- "$partial") -le $size ]] || fail "Partial download exceeds the model size at $partial."
    fi
    if [[ ! -f $partial || $(stat -c %s -- "$partial") != "$size" ]]; then
      curl --fail --silent --show-error --location --retry 3 --connect-timeout 15 \
        --proto '=https' --proto-redir '=https' --continue-at - --output "$partial" \
        "https://huggingface.co/$repository/resolve/$revision/$name"
    fi
    verify_model "$partial" "$size" "$digest"
    ln -T -- "$partial" "$model"
    rm -- "$partial"
  fi

  if [[ ! -e $manifest ]]; then
    temporary=$(mktemp -- "$model_dir/.pack-manifest.XXXXXX")
    if ! (pack_manifest "$name" "$size" "$digest" >"$temporary" && ln -T -- "$temporary" "$manifest"); then
      rm -f -- "$temporary"
      fail "Could not publish $manifest."
    fi
    rm -- "$temporary"
  fi
  sha256sum -- "$manifest"
}

stage_model Q4_K_M 4230976352 5a38b08c441ae1adbafb1d2b8a7167e0d48734d83af68b268cefea1eec553dcd
stage_model Q8_0 7390331744 6d89e0698c7e88ebe26efcf59aa22786bf36b729705edbd76c6b118c8df9b297
