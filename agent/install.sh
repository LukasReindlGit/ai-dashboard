#!/bin/sh
# Installs (or updates) the AI dashboard agent for the current user:
#   curl -fsSL https://example.com/ai/agent/install.sh | sh -s -- https://example.com/ai ABCD-EFGH-JKLM
# Without a code it only updates the files of an agent that is already paired, and restarts it.
# Code: ~/.local/share/aidash-agent; config and token: ~/.config/aidash-agent; runs as a systemd user service.
set -eu

URL="${1:?usage: install.sh <dashboard url> [pairing code] [aidash_agent.py pair options]}"
URL="${URL%/}"
CODE="${2:-}"
[ $# -ge 2 ] && shift 2 || shift 1
DIR="${XDG_DATA_HOME:-$HOME/.local/share}/aidash-agent"
CFG="${XDG_CONFIG_HOME:-$HOME/.config}/aidash-agent/config.json"

case "$URL" in
  https://*|http://localhost[:/]*|http://127.0.0.1[:/]*) ;;
  *) echo "The dashboard URL must start with https://" >&2; exit 1 ;;
esac
[ -d /proc/self ] || { echo "This agent needs Linux (or WSL): it reads /proc." >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is missing." >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || { echo "Python 3.8 or newer is needed." >&2; exit 1; }
command -v tmux >/dev/null || echo "Note: tmux is not installed; the agent shows sessions once it is." >&2
[ -n "$CODE" ] || [ -f "$CFG" ] || { echo "Not paired yet: pass the pairing code from the dashboard's Machines dialog." >&2; exit 1; }

umask 077
mkdir -p "$DIR"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
for f in aidash_agent.py host.py; do
  curl -fsS "$URL/agent/$f" -o "$TMP/$f"
done
python3 -m py_compile "$TMP/aidash_agent.py" "$TMP/host.py"
mv "$TMP/aidash_agent.py" "$TMP/host.py" "$DIR/"
chmod 700 "$DIR/aidash_agent.py"
echo "Installed the agent in $DIR"

if [ -n "$CODE" ]; then
  python3 "$DIR/aidash_agent.py" pair "$URL" "$CODE" "$@"
fi

if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/aidash-agent.service"
  mkdir -p "$(dirname "$UNIT")"
  cat > "$UNIT" <<EOF
[Unit]
Description=AI dashboard agent (puts this machine's tmux sessions on $URL)
After=network-online.target

[Service]
ExecStart=$(command -v python3) $DIR/aidash_agent.py run
Restart=on-failure
RestartSec=10
# 3 = the dashboard revoked the token: don't retry until it is paired again
RestartPreventExitStatus=3

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable aidash-agent.service >/dev/null 2>&1
  systemctl --user restart aidash-agent.service
  echo "Running as the systemd user service aidash-agent (logs: journalctl --user -u aidash-agent -f)."
  if [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != "yes" ]; then
    echo "To keep it running while you're logged out: sudo loginctl enable-linger $(id -un)"
  fi
else
  echo "No systemd user session here. Start it with:"
  echo "  nohup python3 $DIR/aidash_agent.py run >> $DIR/agent.log 2>&1 &"
  echo "and add the same line (without nohup and &) as an @reboot job to your crontab to start it at boot."
fi
