#!/usr/bin/env bash
# Rooster one-line installer for macOS
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/maximkm/rooster/main/install.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/maximkm/rooster/main/install.sh | bash -s -- --agents antigravity,codex
#   ./install.sh --local --all

set -euo pipefail

REPO="${ROOSTER_REPO:-maximkm/rooster}"
REF="${ROOSTER_REF:-main}"
LAUNCHER="$HOME/Library/Application Support/Rooster/bin/rooster"

# Colors (disabled when not a tty)
if [[ -t 1 ]]; then
  BOLD=$'\033[1m'
  DIM=$'\033[2m'
  AMBER=$'\033[38;5;214m'
  GREEN=$'\033[32m'
  RED=$'\033[31m'
  CYAN=$'\033[36m'
  RESET=$'\033[0m'
else
  BOLD="" DIM="" AMBER="" GREEN="" RED="" CYAN="" RESET=""
fi

info()    { printf "%s==>%s %s\n" "$AMBER$BOLD" "$RESET" "$*"; }
success() { printf "%s✓%s %s\n" "$GREEN$BOLD" "$RESET" "$*"; }
warn()    { printf "%s!%s %s\n" "$AMBER" "$RESET" "$*"; }
die()     { printf "%s✗ Error:%s %s\n" "$RED$BOLD" "$RESET" "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Rooster installer — zero-turn event-driven wake-ups for AI coding agents.

Usage:
  install.sh [options]

Options:
  --agents LIST     Comma-separated agents to connect: antigravity,codex,claude
  --all             Connect all detected agents without prompting
  --local [DIR]     Install from a local checkout instead of downloading from GitHub
  --ref REF         Git branch/tag to download (default: main)
  --skip-temporal   Do not offer to install Temporal CLI via Homebrew
  -h, --help        Show this help message
EOF
}

AGENTS_ARG=""
SELECT_ALL=false
LOCAL_DIR=""
SKIP_TEMPORAL=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --agents)
      [[ $# -ge 2 ]] || die "--agents requires a value (e.g. antigravity,codex,claude)"
      AGENTS_ARG="$2"
      shift 2
      ;;
    --all)
      SELECT_ALL=true
      shift
      ;;
    --local)
      if [[ $# -ge 2 && "$2" != --* ]]; then
        LOCAL_DIR="$2"
        shift 2
      else
        LOCAL_DIR="$PWD"
        shift
      fi
      ;;
    --ref)
      [[ $# -ge 2 ]] || die "--ref requires a branch or tag name"
      REF="$2"
      shift 2
      ;;
    --skip-temporal)
      SKIP_TEMPORAL=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (use --help)"
      ;;
  esac
done

printf "\n%s%sRooster%s %s— zero-turn wake-ups for AI coding agents%s\n\n" "$AMBER" "$BOLD" "$RESET" "$DIM" "$RESET"

# 1. Platform check
[[ "$(uname -s)" == "Darwin" ]] || die "Rooster durable launchd backend currently supports macOS only."

# Ensure common binary locations are in PATH
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS:$PATH"

# 2. Find Python 3.11+
_check_python() {
  local candidate="$1" ver major minor
  if [[ -x "$candidate" ]] || command -v "$candidate" >/dev/null 2>&1; then
    ver=$("$candidate" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)
    major="${ver%%.*}"
    minor="${ver#*.}"
    if [[ -n "$major" && "$major" -ge 3 && "$minor" -ge 11 ]]; then
      if [[ -x "$candidate" ]]; then
        printf '%s\n' "$candidate"
      else
        command -v "$candidate"
      fi
      return 0
    fi
  fi
  return 1
}

find_python() {
  local candidate
  if [[ -n "${ROOSTER_PYTHON:-}" ]]; then
    _check_python "$ROOSTER_PYTHON" && return 0
  fi
  for candidate in \
    python3.14 python3.13 python3.12 python3.11 python3 \
    /opt/homebrew/bin/python3 /usr/local/bin/python3 \
    /opt/homebrew/opt/python@3.13/bin/python3.13 \
    /opt/homebrew/opt/python@3.12/bin/python3.12 \
    /opt/homebrew/opt/python@3.11/bin/python3.11 \
    "$HOME/.pyenv/shims/python3"; do
    _check_python "$candidate" && return 0
  done
  if command -v uv >/dev/null 2>&1; then
    candidate="$(uv python find '>=3.11' 2>/dev/null || true)"
    [[ -n "$candidate" ]] && _check_python "$candidate" && return 0
  fi
  for candidate in "$HOME"/.local/share/uv/python/cpython-3.1*/bin/python3; do
    [[ -x "$candidate" ]] && _check_python "$candidate" && return 0
  done
  return 1
}

PYTHON_BIN="$(find_python || true)"
[[ -n "$PYTHON_BIN" ]] || die "Python 3.11+ is required. Install with: brew install python@3.12 (or set ROOSTER_PYTHON=/path/to/python3.12)"
success "Python: $($PYTHON_BIN --version) ($PYTHON_BIN)"

# 3. Ensure Temporal CLI
if ! command -v temporal >/dev/null 2>&1; then
  if [[ "$SKIP_TEMPORAL" == "false" ]] && command -v brew >/dev/null 2>&1; then
    info "Temporal CLI not found — installing via Homebrew..."
    brew install temporal
  else
    die "Temporal CLI is required. Install with: brew install temporal"
  fi
fi
success "Temporal CLI: $(command -v temporal)"

# 4. Detect installed coding agents
HAS_ANTIGRAVITY=false
HAS_CODEX=false
HAS_CLAUDE=false
[[ -d "$HOME/.gemini" || -d "/Applications/Antigravity.app" ]] && HAS_ANTIGRAVITY=true
command -v codex >/dev/null 2>&1 && HAS_CODEX=true
if [[ -d "$HOME/.claude" ]] || command -v claude >/dev/null 2>&1; then
  HAS_CLAUDE=true
fi

USE_ANTIGRAVITY=false
USE_CODEX=false
USE_CLAUDE=false

if [[ -n "$AGENTS_ARG" ]]; then
  IFS=',' read -ra PARTS <<< "$AGENTS_ARG"
  for part in "${PARTS[@]}"; do
    case "$(printf '%s' "$part" | tr '[:upper:]' '[:lower:]' | xargs)" in
      antigravity|gemini|agy) USE_ANTIGRAVITY=true ;;
      codex)                  USE_CODEX=true ;;
      claude|claude-code)     USE_CLAUDE=true ;;
      all)                    USE_ANTIGRAVITY=true; USE_CODEX=true; USE_CLAUDE=true ;;
      *) die "Unknown agent '$part'. Choose from: antigravity, codex, claude" ;;
    esac
  done
elif [[ "$SELECT_ALL" == "true" || ! -t 1 || ! -r /dev/tty ]]; then
  USE_ANTIGRAVITY="$HAS_ANTIGRAVITY"
  USE_CODEX="$HAS_CODEX"
  USE_CLAUDE="$HAS_CLAUDE"
  if [[ "$USE_ANTIGRAVITY" == "false" && "$USE_CODEX" == "false" && "$USE_CLAUDE" == "false" ]]; then
    USE_ANTIGRAVITY=true
  fi
else
  printf "%sWhich AI coding agents would you like to connect?%s\n" "$BOLD" "$RESET"
  printf "  %s[1]%s Antigravity (Gemini)  %s%s%s\n" "$CYAN" "$RESET" "$DIM" "$([[ "$HAS_ANTIGRAVITY" == "true" ]] && echo "(detected)" || echo "(not detected)")" "$RESET"
  printf "  %s[2]%s Codex (Desktop & CLI) %s%s%s\n" "$CYAN" "$RESET" "$DIM" "$([[ "$HAS_CODEX" == "true" ]] && echo "(detected)" || echo "(not detected)")" "$RESET"
  printf "  %s[3]%s Claude Code           %s%s%s\n" "$CYAN" "$RESET" "$DIM" "$([[ "$HAS_CLAUDE" == "true" ]] && echo "(detected)" || echo "(not detected)")" "$RESET"
  printf "  %s[a]%s All detected agents   %s(default — press Enter)%s\n\n" "$CYAN" "$RESET" "$DIM" "$RESET"
  printf "Selection (e.g. 1,2 or Enter for detected): "
  read -r CHOICE </dev/tty || CHOICE=""
  CHOICE="$(printf '%s' "$CHOICE" | tr '[:upper:]' '[:lower:]' | xargs)"
  if [[ -z "$CHOICE" || "$CHOICE" == "a" || "$CHOICE" == "all" ]]; then
    USE_ANTIGRAVITY="$HAS_ANTIGRAVITY"
    USE_CODEX="$HAS_CODEX"
    USE_CLAUDE="$HAS_CLAUDE"
    if [[ "$USE_ANTIGRAVITY" == "false" && "$USE_CODEX" == "false" && "$USE_CLAUDE" == "false" ]]; then
      USE_ANTIGRAVITY=true
    fi
  else
    [[ "$CHOICE" == *1* || "$CHOICE" == *antigravity* || "$CHOICE" == *gemini* ]] && USE_ANTIGRAVITY=true
    [[ "$CHOICE" == *2* || "$CHOICE" == *codex* ]] && USE_CODEX=true
    [[ "$CHOICE" == *3* || "$CHOICE" == *claude* ]] && USE_CLAUDE=true
  fi
fi

# 5. Stage source in a temporary directory
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/rooster-install.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

if [[ -n "$LOCAL_DIR" ]]; then
  SRC_DIR="$(cd "$LOCAL_DIR" && pwd)"
  [[ -f "$SRC_DIR/pyproject.toml" ]] || die "No pyproject.toml found in $SRC_DIR"
  info "Using local checkout: $SRC_DIR"
else
  info "Downloading Rooster ($REPO @ $REF)..."
  TARBALL="$TMP_DIR/rooster.tar.gz"
  curl -fsSL --connect-timeout 15 --max-time 120 "https://github.com/$REPO/archive/$REF.tar.gz" -o "$TARBALL" \
    || die "Failed to download https://github.com/$REPO/archive/$REF.tar.gz"
  mkdir -p "$TMP_DIR/src"
  tar -xzf "$TARBALL" -C "$TMP_DIR/src" --strip-components=1
  SRC_DIR="$TMP_DIR/src"
fi

# 6. Build isolated bootstrap venv & install immutable release
info "Building isolated bootstrap environment (this takes ~20-40s on first run)..."
"$PYTHON_BIN" -m venv "$TMP_DIR/venv"
PIP_NO_INPUT=1 "$TMP_DIR/venv/bin/python" -m pip install --no-input -q -r "$SRC_DIR/requirements.lock.txt"
PIP_NO_INPUT=1 "$TMP_DIR/venv/bin/python" -m pip install --no-input -q --no-deps "$SRC_DIR"

info "Installing immutable Rooster release & Temporal launchd services..."
INSTALL_FLAGS=(--source-root "$SRC_DIR")
if [[ "$USE_CODEX" != "true" ]]; then
  INSTALL_FLAGS+=(--no-codex)
fi
"$TMP_DIR/venv/bin/python" -m rooster.cli install "${INSTALL_FLAGS[@]}" >/dev/null
success "Core release & Temporal backend installed"

# Ensure ~/.local/bin/rooster convenience symlink
mkdir -p "$HOME/.local/bin" 2>/dev/null || true
if [[ -d "$HOME/.local/bin" && -w "$HOME/.local/bin" ]]; then
  if [[ ! -e "$HOME/.local/bin/rooster" || -L "$HOME/.local/bin/rooster" ]]; then
    ln -sf "$LAUNCHER" "$HOME/.local/bin/rooster"
    success "Linked $HOME/.local/bin/rooster -> $LAUNCHER"
  else
    warn "$HOME/.local/bin/rooster already exists and is not a symlink — use \"$LAUNCHER\" directly"
  fi
fi

# 7. Register selected hosts
HOST_ERRORS=0
if [[ "$USE_ANTIGRAVITY" == "true" ]]; then
  info "Connecting Antigravity (Gemini)..."
  if AGY_ERR=$("$LAUNCHER" install-antigravity 2>&1 >/dev/null); then
    success "Antigravity connected (~/.gemini/config/mcp_config.json + ~/.agents/skills/rooster)"
  else
    warn "Antigravity registration failed: $AGY_ERR"
    HOST_ERRORS=$((HOST_ERRORS + 1))
  fi
fi

if [[ "$USE_CODEX" == "true" ]]; then
  success "Codex connected (~/.codex/config.toml + ~/.codex/skills/rooster)"
fi

if [[ "$USE_CLAUDE" == "true" ]]; then
  info "Connecting Claude Code..."
  if CLAUDE_ERR=$("$LAUNCHER" install-claude 2>&1 >/dev/null); then
    success "Claude Code connected (~/.claude.json + ~/.claude/skills/rooster)"
  else
    warn "Claude Code registration failed: ${CLAUDE_ERR:-'claude' CLI not found in PATH}"
    HOST_ERRORS=$((HOST_ERRORS + 1))
  fi
fi

if [[ "$HOST_ERRORS" -gt 0 ]]; then
  die "Rooster core installed, but $HOST_ERRORS selected agent connection(s) failed (see warnings above)."
fi

# 8. Final health check
printf "\n"
info "Running health check (rooster doctor)..."
if "$LAUNCHER" doctor >/dev/null; then
  success "Rooster is installed and ready!"
else
  die "Rooster installed, but 'rooster doctor' reported an unhealthy backend — run '\"$LAUNCHER\" doctor' for details."
fi

printf "\n%sNext steps:%s\n" "$BOLD" "$RESET"
printf "  1. Open a new chat (or reload MCP servers) in your coding agent.\n"
printf "  2. Ask your agent to wait for a Jira reply, GitHub PR review, file, or job.\n"
printf "  3. Or test directly from your terminal:\n"
printf "     %s\"%s\" doctor%s\n\n" "$DIM" "$LAUNCHER" "$RESET"
