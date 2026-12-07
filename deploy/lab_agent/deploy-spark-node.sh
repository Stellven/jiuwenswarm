#!/usr/bin/env bash
# Deploy Lab Loop HTTP Mailbox + Lab Agent onto any DGX Spark node (N-Spark rollout).
# Usage (run on the target Spark):
#   bash deploy-spark-node.sh <TARGET_ID> <TAILSCALE_IP> [PORT] [REPO_DIR] [PYTHON_BIN]
# Example:
#   bash deploy-spark-node.sh tpc-spark-001 100.115.236.84 15175 ~/jiuwenswarm-lab-loop ~/ifbench/.venv/bin/python
set -euo pipefail

TARGET_ID="${1:?Usage: $0 <TARGET_ID> <TAILSCALE_IP> [PORT] [REPO_DIR] [PYTHON_BIN]}"
BIND_IP="${2:?Missing TAILSCALE_IP}"
PORT="${3:-15175}"
REPO_DIR="${4:-$HOME/jiuwenswarm-lab-loop}"
PYTHON_BIN="${5:-$(command -v python3)}"

mkdir -p "$HOME/.config/lab-loop" "$HOME/.local/share/lab-loop" \
         "$HOME/.local/state/lab-loop/mailbox" "$HOME/.local/state/lab-loop/agent" \
         "$HOME/.local/state/lab-loop/blobs" "$HOME/.config/systemd/user"
chmod 700 "$HOME/.config/lab-loop"

for role in factory lab rsi; do
  if [ ! -f "$HOME/.config/lab-loop/${role}.token" ]; then
    umask 077
    "$PYTHON_BIN" -c "import secrets; print(secrets.token_hex(32))" > "$HOME/.config/lab-loop/${role}.token"
    chmod 600 "$HOME/.config/lab-loop/${role}.token"
  fi
done

ADAPTER_SCRIPT="${REPO_DIR}/deploy/lab_agent/spark_command_adapter.py"
if [ ! -f "$ADAPTER_SCRIPT" ]; then
  ADAPTER_SCRIPT="$HOME/.local/share/lab-loop/spark_command_adapter.py"
fi
if [ ! -f "$ADAPTER_SCRIPT" ]; then
  echo "ERROR: spark_command_adapter.py not found in ${REPO_DIR}/deploy/lab_agent/ or ~/.local/share/lab-loop/." >&2
  exit 1
fi

cat > "$HOME/.config/systemd/user/lab-loop-mailbox.service" << UNITEOF
[Unit]
Description=Lab Loop HTTP Mailbox Server (${TARGET_ID})
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
Environment=PYTHONPATH=${REPO_DIR}
Environment=FACTORY_LAB_HTTP_TIMEOUT=300
ExecStart=${PYTHON_BIN} -u -m jiuwenswarm.factory.lab_http --host ${BIND_IP} --port ${PORT} --mailbox %h/.local/state/lab-loop/mailbox --factory-token-file %h/.config/lab-loop/factory.token --lab-token-file %h/.config/lab-loop/lab.token --rsi-token-file %h/.config/lab-loop/rsi.token
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
UNITEOF

cat > "$HOME/.config/systemd/user/lab-loop-agent.service" << UNITEOF
[Unit]
Description=Lab Loop Command Agent Worker (${TARGET_ID})
After=lab-loop-mailbox.service

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
Environment=PYTHONPATH=${REPO_DIR}
Environment=FACTORY_LAB_TOKEN_FILE=%h/.config/lab-loop/lab.token
Environment=FACTORY_LAB_BLOB_CACHE=%h/.local/state/lab-loop/blobs
Environment=FACTORY_LAB_HTTP_TIMEOUT=300
ExecStart=/usr/bin/sg docker -c '${PYTHON_BIN} -u -m jiuwenswarm.factory.lab_agent --mailbox http://${BIND_IP}:${PORT} --lab ${TARGET_ID} --profile spark-gb10 --state %h/.local/state/lab-loop/agent serve --adapter command --interval 3 --command "${PYTHON_BIN} ${ADAPTER_SCRIPT} {package} {output} {payloads}" --recover-command "${PYTHON_BIN} ${ADAPTER_SCRIPT} --recover {request_id}"'
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
UNITEOF

systemctl --user daemon-reload
systemctl --user enable --now lab-loop-mailbox.service lab-loop-agent.service
systemctl --user status lab-loop-mailbox.service lab-loop-agent.service --no-pager | grep -E '●|Active:'
echo "Done. Copy ~/.config/lab-loop/{factory,lab,rsi}.token to the Factory host and enable ${TARGET_ID} in sparks.json."
