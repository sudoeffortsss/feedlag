#!/bin/bash
# Turns a fresh machine into the main one. It runs once, as root. The log is in
# /var/log/cloud-init-output.log.
set -euo pipefail
export AWS_DEFAULT_REGION=${region}

# k3s is a single file. It is checked against a fingerprint before it may run.
curl -fsSL --retry 5 -o /usr/local/bin/k3s \
  "https://github.com/k3s-io/k3s/releases/download/${urlencode(k3s_version)}/k3s-arm64"
echo "${k3s_checksum}  /usr/local/bin/k3s" | sha256sum --check
chmod 755 /usr/local/bin/k3s
ln -sf k3s /usr/local/bin/kubectl

# What goes on the cluster, and what looks after it from outside: release/roll.py brings a new version
# and must not depend on the one that is running.
mkdir -p /opt/feedlag/k8s /opt/feedlag/monitor /opt/feedlag/release
%{ for path, text in files ~}
cat > "/opt/feedlag/${path}" <<'END_OF_FILE'
${trimsuffix(text, "\n")}
END_OF_FILE
%{ endfor ~}

secret() {
  aws ssm get-parameter --name "/${name}/$1" --with-decryption --query Parameter.Value --output text
}

# The word that lets a machine join the cluster. It is made up here, once, and only the parameter
# store knows it. If this machine takes the place of an older one, the word stays: workers that are
# starting right now may have read it already. If there is one that we could not read, the second
# command fails, and it is not overwritten.
install -d -m 700 /etc/feedlag
if ! secret join-word > /etc/feedlag/join-word; then
  head -c 32 /dev/urandom | base64 | tr -d '/+=\n' > /etc/feedlag/join-word
  aws ssm put-parameter --name "/${name}/join-word" --type SecureString \
    --value file:///etc/feedlag/join-word > /dev/null
fi

cat > /etc/systemd/system/k3s.service <<'FILE'
[Unit]
Description=The cluster's main machine
Wants=network-online.target
After=network-online.target

[Service]
Type=notify
ExecStart=/usr/local/bin/k3s server --token-file /etc/feedlag/join-word --secrets-encryption \
  --disable traefik --disable servicelb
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
systemctl enable --now k3s
until kubectl get --raw /readyz > /dev/null 2>&1; do sleep 2; done

# Settings and secrets for the programs. The secrets go from the parameter store straight into the
# cluster. They are never on a command line, where other programs could read them. If one of them is
# not there, this stops here and says so.
mongo_uri=$(secret mongo-uri)
people_key=$(secret people-key)
umask 077
printf 'FEEDLAG_MONGO_URI=%s\nFEEDLAG_PEOPLE_KEY=%s\n' "$mongo_uri" "$people_key" \
  > /etc/feedlag/secrets.env
kubectl apply --filename /opt/feedlag/k8s/namespace.yaml
kubectl --namespace feedlag create secret generic feedlag --from-env-file=/etc/feedlag/secrets.env
rm /etc/feedlag/secrets.env
kubectl --namespace feedlag create configmap feedlag \
%{ for key, value in settings ~}
  --from-literal=${key}="${value}" \
%{ endfor ~}
  --output name
bash /opt/feedlag/k8s/put.sh "${image}"

cat > /etc/systemd/system/feedlag-forget-machines.service <<'FILE'
[Unit]
Description=Take machines that are gone off the cluster's list

[Service]
Type=oneshot
ExecStart=/bin/bash /opt/feedlag/forget-machines.sh
FILE
cat > /etc/systemd/system/feedlag-forget-machines.timer <<'FILE'
[Unit]
Description=Every ten minutes

[Timer]
OnActiveSec=10min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
FILE
systemctl daemon-reload
systemctl enable --now feedlag-forget-machines.timer
