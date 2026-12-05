#!/usr/bin/env bash
# Build the two pinned environments the tau3 adapter runs in; both pins are the reference run's commits.
# They are separate because tau2 v1.0.1 pins litellm<1.82.7 and CUGA main needs litellm>=1.104.
#   .deps/tau2-bench   sierra-research/tau2-bench @ v1.0.1, its own uv.lock, extra "knowledge"
#   .deps/cuga-agent   cuga-project/cuga-agent @ CUGA_REF (main), its own uv.lock
# Optional: .deps/srt  @anthropic-ai/sandbox-runtime 0.0.23 (the alltools `shell` tool)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPS="${HERE}/.deps"
PY="${TAU3_PYTHON:-3.12}"

TAU2_URL="https://github.com/sierra-research/tau2-bench.git"
# tag v1.0.1 = τ³-bench with the banking_knowledge grading fix
TAU2_REF="fc0055dc4e0a316c3f83133267fbd6faaa770992"  # pragma: allowlist secret
CUGA_URL="https://github.com/cuga-project/cuga-agent.git"
CUGA_REF="${CUGA_REF:-053afb675e733d522b1559956eafbc200e24c220}"   # cuga-agent main, 2026-11-19
SRT_VERSION="0.0.23"   # tau2 v1.0.1 requires exactly this (src/tau2/knowledge/sandbox_manager.py)

checkout() {  # url dir ref
  local url="$1" dir="$2" ref="$3"
  if [ ! -d "${dir}/.git" ]; then
    git clone --quiet --filter=blob:none --no-checkout "${url}" "${dir}"
  fi
  git -C "${dir}" fetch --quiet origin "${ref}" 2>/dev/null || git -C "${dir}" fetch --quiet origin
  git -C "${dir}" checkout --quiet --detach "${ref}"
  local head; head="$(git -C "${dir}" rev-parse HEAD)"
  if [ "${head}" != "${ref}" ]; then
    echo "error: ${dir} is at ${head}, expected ${ref}" >&2
    exit 1
  fi
  echo "  ${dir#"${HERE}/"} @ ${head}"
}

mkdir -p "${DEPS}"
echo "tau2-bench:"
checkout "${TAU2_URL}" "${DEPS}/tau2-bench" "${TAU2_REF}"
# --frozen, not --locked: at v1.0.1 upstream's uv.lock still names the project itself 1.0.0
# (version bump without a relock); every dependency pin is identical, and --frozen installs them as-is.
(cd "${DEPS}/tau2-bench" && uv sync --frozen --python "${PY}" --extra knowledge --quiet)

echo "cuga-agent:"
checkout "${CUGA_URL}" "${DEPS}/cuga-agent" "${CUGA_REF}"
(cd "${DEPS}/cuga-agent" && uv sync --locked --python "${PY}" --quiet)

if [ "${TAU3_SKIP_SRT:-0}" != "1" ]; then
  echo "sandbox-runtime ${SRT_VERSION} (alltools shell tool):"
  npm install --silent --no-audit --no-fund --prefix "${DEPS}/srt" "@anthropic-ai/sandbox-runtime@${SRT_VERSION}"
  echo "  srt: ${DEPS}/srt/node_modules/.bin/srt"
  command -v rg >/dev/null 2>&1 && [ -x "$(command -v rg)" ] || \
    echo "  note: the alltools shell tool also needs a ripgrep binary on PATH (macOS: brew install ripgrep)"
fi

echo "done. tau2 python: ${DEPS}/tau2-bench/.venv/bin/python   cuga python: ${DEPS}/cuga-agent/.venv/bin/python"
