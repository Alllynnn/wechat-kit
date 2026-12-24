#!/usr/bin/env bash
# Package compiled bridge/onebot + script.js + version tables + GPL-3.0 notices
# into a reproducible tarball and SHA256SUMS.txt for GitHub Releases / wx setup-bridge.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
BRIDGE_DIR="${ROOT_DIR}/bridge"
OUT_DIR="${1:-${ROOT_DIR}/dist-bridge}"
ARCHIVE_NAME="${BRIDGE_ARCHIVE_NAME:-wechat-kit-bridge-macos-arm64.tar.gz}"

if [[ ! -x "${BRIDGE_DIR}/onebot" ]]; then
  echo "ERROR: ${BRIDGE_DIR}/onebot is missing or not executable. Run scripts/build_bridge.sh first." >&2
  exit 1
fi
if [[ ! -f "${BRIDGE_DIR}/script.js" ]]; then
  echo "ERROR: ${BRIDGE_DIR}/script.js is missing." >&2
  exit 1
fi

STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT

PKG_ROOT="${STAGE_DIR}/wechat-kit-bridge"
mkdir -p "${PKG_ROOT}/versions" "${PKG_ROOT}/LICENSES"

cp "${BRIDGE_DIR}/onebot" "${PKG_ROOT}/onebot"
chmod +x "${PKG_ROOT}/onebot"
cp "${BRIDGE_DIR}/script.js" "${PKG_ROOT}/script.js"

if [[ -d "${BRIDGE_DIR}/versions" ]]; then
  cp "${BRIDGE_DIR}/versions/"*.json "${PKG_ROOT}/versions/"
fi
if [[ -f "${ROOT_DIR}/runtime/config/4_2_1_9_mac.template.json" ]]; then
  cp "${ROOT_DIR}/runtime/config/4_2_1_9_mac.template.json" "${PKG_ROOT}/versions/4_2_1_9_mac.template.json"
fi

# Preserve GPL-3.0 and third-party license compliance inside binary distributions
cp "${ROOT_DIR}/LICENSE" "${PKG_ROOT}/LICENSE"
cp "${ROOT_DIR}/NOTICE" "${PKG_ROOT}/NOTICE"
if [[ -f "${ROOT_DIR}/ThirdPartyNotices.txt" ]]; then
  cp "${ROOT_DIR}/ThirdPartyNotices.txt" "${PKG_ROOT}/ThirdPartyNotices.txt"
fi
if [[ -f "${BRIDGE_DIR}/NOTICE" ]]; then
  cp "${BRIDGE_DIR}/NOTICE" "${PKG_ROOT}/BRIDGE-NOTICE"
fi
if [[ -d "${ROOT_DIR}/LICENSES" ]]; then
  cp "${ROOT_DIR}/LICENSES/"* "${PKG_ROOT}/LICENSES/"
fi

mkdir -p "${OUT_DIR}"
tar -C "${STAGE_DIR}" -czf "${OUT_DIR}/${ARCHIVE_NAME}" "wechat-kit-bridge"

(
  cd "${OUT_DIR}"
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "${ARCHIVE_NAME}" > SHA256SUMS.txt
  else
    sha256sum "${ARCHIVE_NAME}" > SHA256SUMS.txt
  fi
)

echo "Packaged: ${OUT_DIR}/${ARCHIVE_NAME}"
cat "${OUT_DIR}/SHA256SUMS.txt"
