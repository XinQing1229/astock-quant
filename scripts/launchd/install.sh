#!/usr/bin/env bash
set -euo pipefail

# One-click macOS launchd installer for AStock Quant daily workflows (14:30 preclose / 15:35 review)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
LAUNCH_AGENTS_DIR="${HOME}/Library/LaunchAgents"
PLISTS=("com.astock_quant.preclose.plist" "com.astock_quant.review.plist")

DRY_RUN=false
UNINSTALL=false

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=true ;;
    --uninstall) UNINSTALL=true ;;
    -h|--help)
      echo "Usage: $0 [--dry-run] [--uninstall]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

if $UNINSTALL; then
  for plist in "${PLISTS[@]}"; do
    target="${LAUNCH_AGENTS_DIR}/${plist}"
    if $DRY_RUN; then
      echo "[dry-run] launchctl unload ${target} && rm -f ${target}"
    else
      launchctl unload "${target}" 2>/dev/null || true
      rm -f "${target}"
      echo "Uninstalled ${target}"
    fi
  done
  exit 0
fi

mkdir -p "${PROJECT_DIR}/data/logs"
if ! $DRY_RUN; then
  mkdir -p "${LAUNCH_AGENTS_DIR}"
fi

for plist in "${PLISTS[@]}"; do
  src="${SCRIPT_DIR}/${plist}"
  dst="${LAUNCH_AGENTS_DIR}/${plist}"
  if [[ ! -f "${src}" ]]; then
    echo "Missing template: ${src}" >&2
    exit 1
  fi
  rendered="$(sed "s|/path/to/astock_quant|${PROJECT_DIR}|g" "${src}")"
  if $DRY_RUN; then
    echo "[dry-run] Would install ${dst} (PROJECT_DIR=${PROJECT_DIR})"
    tmp_check="$(mktemp)"
    printf "%s\n" "${rendered}" > "${tmp_check}"
    plutil -lint "${tmp_check}"
    rm -f "${tmp_check}"
  else
    printf "%s\n" "${rendered}" > "${dst}"
    plutil -lint "${dst}"
    launchctl unload "${dst}" 2>/dev/null || true
    launchctl load "${dst}"
    echo "Installed and loaded ${dst}"
  fi
done
