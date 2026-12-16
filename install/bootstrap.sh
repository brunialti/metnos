#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Metnos installer — bootstrap entry point.
#
# From a checkout, run bash install/bootstrap.sh --help for options.
#
# This shell layer is intentionally minimal. It only does what cannot be
# done in Python yet: find the supported Python 3.12, create a venv, install
# the release's hashed dependencies (including rich and httpx), then hand
# off to `python -m install`. Everything else lives in Python so it can
# be reviewed and stepped through.
#
set -euo pipefail

# ─────── Config ───────────────────────────────────────────────────
# Canonical environment contract — matches runtime/config.py:
#   METNOS_INSTALL_ROOT  source/code tree (PATH_ROOT)
#   METNOS_USER_DATA     ~/.local/share/metnos   (models, dbs, turns)
#   METNOS_USER_STATE    ~/.local/state/metnos   (sentinels, pairings)
#   METNOS_USER_CONFIG   ~/.config/metnos        (secrets, tier config)
METNOS_USER_DATA="${METNOS_USER_DATA:-$HOME/.local/share/metnos}"
METNOS_USER_STATE="${METNOS_USER_STATE:-$HOME/.local/state/metnos}"
METNOS_USER_CONFIG="${METNOS_USER_CONFIG:-$HOME/.config/metnos}"
METNOS_REPO_URL="${METNOS_REPO_URL:-https://github.com/brunialti/metnos.git}"
PYTHON_MIN_MAJOR=3
PYTHON_MIN_MINOR=12
CHECK_ONLY=0
for _argument in "$@"; do
  case "$_argument" in
    --help|-h)
      cat <<'HELP'
METNOS   /   SETUP                         Ubuntu 24.04 x86-64 · Python 3.12
Use a regular account in the clone. Setup uses English and requires systemd.

GET STARTED
  bash install/bootstrap.sh --packages    List packages for local setup
  bash install/bootstrap.sh --check       Check this host and its services
  bash install/bootstrap.sh               Install or resume

Help and --packages make no changes. Other commands can prepare .venv.
Setup asks for consent before sudo. Optional accounts can wait.

RESUME AND OPTIONS

  --resume           Keep completed phases (default)
  --force-phase N    Repeat one phase and continue (0 consent, 1–6 setup)
  --only-phase N     Run just phase N (1–6), including required preparation
  --yes, -y          Use defaults after prior consent. Skip optional accounts
  --force            Continue past some phase 1 errors. Fix them first instead

GUIDES   Installation · install/README.md    Services · install/SERVICES.md
HELP
      exit 0 ;;
    --check) CHECK_ONLY=1 ;;
    --packages)
      if [ "$#" != 1 ]; then
        printf '%s\n' "Use --packages alone." >&2
        exit 2
      fi
      manifest="$(dirname "${BASH_SOURCE[0]}")/manifest.toml"
      if [ ! -f "$manifest" ] || ! command -v python3.12 >/dev/null; then
        printf '%s\n' "Run from a complete clone with Python 3.12 installed." >&2
        exit 1
      fi
      exec python3.12 -I -B - "$manifest" <<'PYTHON'
import sys, tomllib
with open(sys.argv[1], 'rb') as source:
    packages = tomllib.load(source)['system_packages']
print(*dict.fromkeys(packages['debian'] + packages['ubuntu_24_04_all_local']))
PYTHON
      ;;
  esac
done

# ─────── Pretty output (works without rich) ───────────────────────
if [ -t 1 ] && [ -z "${NO_COLOR+x}" ] && [ "${TERM:-}" != dumb ] && [ "${TERM:-}" != unknown ]; then
  BOLD=$'\033[1m'; DIM=$'\033[2m'; GREEN=$'\033[32m'
  YELLOW=$'\033[33m'; RED=$'\033[31m'; BLUE=$'\033[34m'; RESET=$'\033[0m'
else
  BOLD=""; DIM=""; GREEN=""; YELLOW=""; RED=""; BLUE=""; RESET=""
fi

banner() { printf "\n%s━━━ %s ━━━%s\n" "$BOLD" "$1" "$RESET"; }
step()   { printf "  %s•%s %s\n" "$BLUE" "$RESET" "$1"; }
ok()     { printf "  %s✓%s %s\n" "$GREEN" "$RESET" "$1"; }
warn()   { printf "  %s!%s %s\n" "$YELLOW" "$RESET" "$1"; }
fail()   { printf "  %s✗%s %s\n" "$RED" "$RESET" "$1" >&2; exit 1; }
info()   { printf "    %s%s%s\n" "$DIM" "$1" "$RESET"; }

# ─────── 0. Welcome ───────────────────────────────────────────────
banner "Metnos · Setup"
step "1/3  Checking Linux x86_64 and Python 3.12"
PY_BIN=""
for candidate in python3.12 python3; do
  if command -v "$candidate" >/dev/null 2>&1; then
    if "$candidate" -c "import platform,sys; sys.exit(0 if sys.implementation.name == 'cpython' and sys.version_info[:2] == (${PYTHON_MIN_MAJOR}, ${PYTHON_MIN_MINOR}) and platform.system() == 'Linux' and platform.machine() == 'x86_64' else 1)" 2>/dev/null; then
      PY_BIN="$candidate"
      break
    fi
  fi
done
if [ -z "$PY_BIN" ]; then
  fail "This release requires Linux x86_64 and CPython ${PYTHON_MIN_MAJOR}.${PYTHON_MIN_MINOR}. Install python3.12 and re-run."
fi
PY_VER=$("$PY_BIN" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')
ok "Python ${PY_VER} at $(command -v "$PY_BIN")"

# ─────── 2. Locate or fetch the repo ──────────────────────────────
step "2/3  Preparing the installer in your clone"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
REPO_DIR=""
if [ -f "$SCRIPT_DIR/../install/manifest.toml" ]; then
  REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
  ok "Found local clone at $REPO_DIR"
elif [ -d "${METNOS_REPO_DIR:-}" ] && [ -f "${METNOS_REPO_DIR}/install/manifest.toml" ]; then
  REPO_DIR="$METNOS_REPO_DIR"
  ok "Found repo at $REPO_DIR (METNOS_REPO_DIR override)"
else
  # curl-pipe-sh mode: clone fresh
  REPO_DIR="${METNOS_INSTALL_ROOT:-$HOME/metnos}"
  if [ -d "$REPO_DIR/.git" ]; then
    info "Existing repo at $REPO_DIR, pulling latest"
    (cd "$REPO_DIR" && git pull --ff-only) || warn "git pull failed, continuing with current revision"
  else
    info "Cloning $METNOS_REPO_URL into $REPO_DIR"
    git clone --depth 1 "$METNOS_REPO_URL" "$REPO_DIR" || fail "git clone failed"
  fi
  ok "Source tree ready at $REPO_DIR"
fi

# The runtime environment belongs to the installation, not to an application
# user or to that user's data tree.  An explicit METNOS_VENV remains available
# for packaging, but the canonical default follows the resolved source root.
METNOS_VENV="${METNOS_VENV:-$REPO_DIR/.venv}"

# ─────── 3. Create / verify venv ──────────────────────────────────
if [ -d "$METNOS_VENV" ] && [ -x "$METNOS_VENV/bin/python" ]; then
  "$METNOS_VENV/bin/python" -c "import sys; sys.exit(0 if sys.implementation.name == 'cpython' and sys.version_info[:2] == (${PYTHON_MIN_MAJOR}, ${PYTHON_MIN_MINOR}) else 1)" || fail "Existing virtual environment uses an unsupported Python; choose a Python 3.12 environment."
  EXISTING_VER=$("$METNOS_VENV/bin/python" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')
  ok "Reusing existing venv ($METNOS_VENV, Python $EXISTING_VER)"
else
  mkdir -p "$(dirname "$METNOS_VENV")"
  "$PY_BIN" -m venv "$METNOS_VENV" || fail "Could not create .venv. On Ubuntu, install python3.12-venv and check write access to the clone."
  ok "Created venv at $METNOS_VENV"
fi

VENV_PY="$METNOS_VENV/bin/python"
VENV_PIP="$METNOS_VENV/bin/pip"

# ─────── 4. Install the exact release dependencies ────────────────
if [ -f "$REPO_DIR/requirements-linux-x86_64.lock" ]; then
  step "3/3  Checking and installing pinned Python packages in .venv"
  info "The first download may take several minutes."
  # Keep a private failure log even in check mode. Do not pipe pip's exit code.
  _piplog=$(mktemp "${TMPDIR:-/tmp}/metnos-pip.XXXXXXXX") || fail "cannot create temporary pip log"
  info "Follow this step in another terminal with tail -f $_piplog"
  _deps_ok=0
  for _a in 1 2 3 4; do
    if "$VENV_PIP" install --no-cache-dir --timeout 90 --retries 5 \
         --require-hashes --no-deps --only-binary=:all: \
         -r "$REPO_DIR/requirements-linux-x86_64.lock" >"$_piplog" 2>&1; then
      _deps_ok=1; break
    fi
    if [ "$_a" -lt 4 ]; then
      warn "Package download or verification failed (attempt $_a/4). Retrying in 4 seconds…"
      sleep 4
    fi
  done
  if [ "$_deps_ok" != 1 ]; then
    fail "Package setup failed after 4 attempts. Check your connection, disk space and the private log $_piplog, then retry."
  fi
  rm -f -- "$_piplog"
  ok "Runtime dependencies installed"
else
  fail "Release dependency lock missing from $REPO_DIR; use a complete public release."
fi

# ─────── 5. Hand off to Python installer ──────────────────────────
if [ "$CHECK_ONLY" != 1 ]; then
  mkdir -p "$METNOS_USER_STATE/install"
fi
export METNOS_USER_DATA METNOS_USER_STATE METNOS_USER_CONFIG METNOS_VENV
# Canonical: the runtime reads METNOS_INSTALL_ROOT for PATH_ROOT.
export METNOS_INSTALL_ROOT="$REPO_DIR"
# Runtime modules intentionally retain flat peer imports.  The documented
# `python -m install` handoff therefore needs both the package root and the
# flat runtime root from the selected checkout, ahead of inherited paths.
export PYTHONPATH="$REPO_DIR:$REPO_DIR/runtime${PYTHONPATH:+:$PYTHONPATH}"

export PYTHONDONTWRITEBYTECODE=1
cd "$REPO_DIR"
exec "$VENV_PY" -m install "$@"
