#!/usr/bin/env bash
# One-click user-level LaunchAgent wrapper for ExtensionWorkbench (EUID 501, no sudo).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ $# -lt 1 || "$1" == "-h" || "$1" == "--help" ]]; then
  echo "Usage: $(basename "$0") <install|start|stop|status|rollback|uninstall> [options]"
  echo "Runs ordinary-user gui/$(id -u) LaunchAgent commands without sudo."
  exit 0
fi

SUBCMD="$1"
shift

case "$SUBCMD" in
  install|start|stop|status|rollback|uninstall) ;;
  *)
    echo "Unsupported subcommand: $SUBCMD (expected install|start|stop|status|rollback|uninstall)" >&2
    exit 2
    ;;
esac

PYTHON_BIN="${EW_VENV_PYTHON:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "$REPO_ROOT/build/frida-verify-venv/bin/python" ]]; then
    PYTHON_BIN="$REPO_ROOT/build/frida-verify-venv/bin/python"
  elif [[ -x "/Users/jwyh/Developer/ExtensionWorkbench/build/frida-verify-venv/bin/python" ]]; then
    PYTHON_BIN="/Users/jwyh/Developer/ExtensionWorkbench/build/frida-verify-venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3)"
  fi
fi

export PYTHONPATH="$REPO_ROOT/Runtime${PYTHONPATH:+:$PYTHONPATH}"
exec "$PYTHON_BIN" -m ew_framework service "$SUBCMD" --repo-root "$REPO_ROOT" "$@"
