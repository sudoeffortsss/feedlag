#!/bin/bash
# Turns a fresh machine into a worker and joins it to the cluster. It runs once, as root. The log is
# in /var/log/cloud-init-output.log.
set -euo pipefail
${both}

# The first time, the main machine may still be busy making up the word for joining.
install -d -m 700 /etc/feedlag
until secret join-word > /etc/feedlag/join-word 2> /dev/null; do sleep 5; done

cat > /etc/systemd/system/k3s-agent.service <<'FILE'
[Unit]
Description=One worker machine of the cluster
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=/usr/local/bin/k3s agent --server https://${main}:6443 \
  --token-file /etc/feedlag/join-word --with-node-id
${service}

[Install]
WantedBy=multi-user.target
FILE
systemctl daemon-reload
systemctl enable --now k3s-agent
