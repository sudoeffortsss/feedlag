export AWS_DEFAULT_REGION=${region}

# k3s is a single file. It is checked against a fingerprint before it may run.
curl -fsSL --retry 5 -o /usr/local/bin/k3s \
  "https://github.com/k3s-io/k3s/releases/download/${urlencode(k3s_version)}/k3s-arm64"
echo "${k3s_checksum}  /usr/local/bin/k3s" | sha256sum --check
chmod 755 /usr/local/bin/k3s

secret() {
  aws ssm get-parameter --name "/${name}/$1" --with-decryption --query Parameter.Value --output text
}

# The image is private, so every machine needs a key to fetch it. That key can do nothing else. If
# there is none in the parameter store, the image has to be public.
mkdir -p /etc/rancher/k3s
if token=$(secret image-token); then
  (umask 077 && cat > /etc/rancher/k3s/registries.yaml) <<FILE
configs:
  ghcr.io:
    auth:
      username: "${owner}"
      password: "$token"
FILE
fi
