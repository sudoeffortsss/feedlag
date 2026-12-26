#!/bin/bash
# Turns a fresh machine into a worker and joins it to the cluster. It runs once, as root. The log is
# in /var/log/cloud-init-output.log.
set -euo pipefail
export AWS_DEFAULT_REGION=${region}

# k3s is a single file. It is checked against a fingerprint before it may run.
curl -fsSL --retry 5 -o /usr/local/bin/k3s \
  "https://github.com/k3s-io/k3s/releases/download/${urlencode(k3s_version)}/k3s-arm64"
echo "${k3s_checksum}  /usr/local/bin/k3s" | sha256sum --check
chmod 755 /usr/local/bin/k3s

# The first time, the main machine may still be busy making up the word for joining.
install -d -m 700 /etc/feedlag
until aws ssm get-parameter --name "/${name}/join-word" --with-decryption \
  --query Parameter.Value --output text > /etc/feedlag/join-word 2> /dev/null; do sleep 5; done

cat > /etc/systemd/system/k3s-agent.service <<'FILE'
[Unit]
Description=One worker machine of the cluster
Wants=network-online.target
After=network-online.target

[Service]
Type=notify
ExecStart=/usr/local/bin/k3s agent --server https://${main}:6443 \
  --token-file /etc/feedlag/join-word --with-node-id
KillMode=process
Delegate=yes
LimitNOFILE=1048576
TasksMax=infinity
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
FILE
systemctl daemon-reload
systemctl enable --now k3s-agent
