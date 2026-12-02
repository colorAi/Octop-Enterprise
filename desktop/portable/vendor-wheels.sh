#!/usr/bin/env bash
# Prefetch wheels for OCTOP_GREEN_OFFLINE=1 packaging.
#
# Usage:
#   bash desktop/portable/vendor-wheels.sh                          # host platform
#   bash desktop/portable/vendor-wheels.sh windows-amd64
#   bash desktop/portable/vendor-wheels.sh --client-only darwin-arm64
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=desktop/portable/_common.sh
source "${REPO_ROOT}/desktop/portable/_common.sh"

require_uv

vendor_one() {
  local plat="$1"
  local client_only="${2:-0}"
  if [[ "$client_only" -eq 1 ]]; then
    use_client_build_dirs
  fi
  local pyplat wheel_dir req_file constraints_file override_file
  pyplat="$(uv_platform "$plat")" || {
    echo "unknown platform: $plat" >&2
    exit 1
  }
  wheel_dir="${GREEN_WHEELS}/${plat}"
  mkdir -p "$wheel_dir" "$GREEN_ROOT"

  req_file="${GREEN_ROOT}/requirements-${plat}.txt"
  constraints_file=""
  if [[ "$client_only" -eq 1 ]]; then
    req_file="${REPO_ROOT}/desktop/portable/requirements-client.txt"
    constraints_file="${GREEN_ROOT}/constraints-${plat}.txt"
    echo "[wheels] ${plat}: exporting uv.lock constraints → ${constraints_file}" >&2
    uv export --project "$REPO_ROOT" --frozen --no-dev --no-emit-project --no-hashes --extra local-embedding -o "$constraints_file" >/dev/null
  else
    echo "[wheels] ${plat}: exporting frozen deps → ${req_file}" >&2
    uv export --project "$REPO_ROOT" --frozen --no-dev --no-emit-project --no-hashes -o "$req_file" >/dev/null
  fi

  override_file="$(write_green_overrides "$plat" || true)"
  local extra=()
  if [[ -n "$constraints_file" ]]; then
    extra+=( --constraints "$constraints_file" )
  fi
  if [[ -n "$override_file" ]]; then
    extra+=( --overrides "$override_file" )
  fi

  local build_python
  uv python install 3.12 >/dev/null
  build_python="$(uv python find 3.12 | tr -d '\r')"
  if [[ "$plat" == "$(host_plat)" ]]; then
    extra+=( --only-binary cryptography )
  else
    extra+=( --only-binary :all: )
  fi
  echo "[wheels] ${plat}: downloading → ${wheel_dir}" >&2
  "$build_python" "${REPO_ROOT}/desktop/portable/vendor_wheels.py" \
    "$wheel_dir" "$req_file" --python-platform "$pyplat" "${extra[@]}"

  echo "[wheels] ${plat}: done ($(find "$wheel_dir" -maxdepth 1 -type f -name '*.whl' | wc -l | tr -d ' ') wheels)"
}

main() {
  local client_only=0
  local plat=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --client-only)
        client_only=1
        shift
        ;;
      *)
        plat="$1"
        shift
        ;;
    esac
  done
  if [[ -z "$plat" ]]; then
    plat="$(host_plat)"
  fi
  if ! is_known_plat "$plat"; then
    echo "unknown platform: $plat (known: ${ALL_PLATS[*]})" >&2
    exit 1
  fi
  vendor_one "$plat" "$client_only"
}

main "$@"
