#!/usr/bin/env bash
# Provision a clean Ubuntu 22.04 VM with microk8s and the free5GC prerequisites.
# Mirrors packer_free5gc/ansible/playbook.yaml. Run as a user with passwordless sudo.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

MICROK8S_CHANNEL=${MICROK8S_CHANNEL:-1.26/stable}
# UPF v4.0.0 only loads with gtp5g >=0.9.5 and <0.10.0.
GTP5G_TAG=${GTP5G_TAG:-v0.9.16}
# Used when archive.ubuntu.com does not answer over HTTP.
FALLBACK_MIRROR=${FALLBACK_MIRROR:-http://br.archive.ubuntu.com/ubuntu}
ADDONS=${ADDONS:-"storage community dns multus ingress helm3"}

step() { echo "==> $*"; }
apt_get() { sudo apt-get -o DPkg::Lock::Timeout=900 "$@"; }

step "waiting for cloud-init"
sudo cloud-init status --wait >/dev/null || true

step "apt mirror check"
if ! curl -4 -s -o /dev/null -m 8 http://archive.ubuntu.com/ubuntu/dists/jammy/Release; then
  echo "archive.ubuntu.com unreachable over HTTP; using $FALLBACK_MIRROR"
  sudo sed -i -E "s#https?://(archive|security)\.ubuntu\.com/ubuntu#${FALLBACK_MIRROR}#g" /etc/apt/sources.list
fi

step "apt packages"
apt_get update -q
# Headers for the running kernel: the playbook's pinned 5.4 kernel is Focal-only.
apt_get install -y -q gcc g++ cmake autoconf libtool pkg-config libmnl-dev libyaml-dev \
  git make qemu-guest-agent "linux-headers-$(uname -r)"

step "microk8s $MICROK8S_CHANNEL"
snap list microk8s >/dev/null 2>&1 || sudo snap install microk8s --classic --channel="$MICROK8S_CHANNEL"
sudo microk8s status --wait-ready --timeout 600 >/dev/null
for addon in $ADDONS; do
  step "addon $addon"
  sudo microk8s enable "$addon"
done

step "sysctl"
echo "net.ipv4.ip_forward = 1" | sudo tee /etc/sysctl.d/99-free5gc.conf >/dev/null
sudo sysctl --system >/dev/null
test "$(sysctl -n net.ipv4.ip_forward)" = 1

step "gtp5g $GTP5G_TAG"
src=$HOME/gtp5g
[ -d "$src/.git" ] || git clone --branch "$GTP5G_TAG" --depth 1 https://github.com/free5gc/gtp5g.git "$src"
(cd "$src" && git checkout -q "$GTP5G_TAG" && make clean >/dev/null && make >/dev/null && sudo make install >/dev/null)
sudo modprobe gtp5g
grep -q '^gtp5g ' /proc/modules

step "CNI and kubelet settings"
cni=/var/snap/microk8s/current/args/cni-network/cni.yaml
sudo python3 - "$cni" <<'PY'
import re, sys
path = sys.argv[1]
text = open(path).read()
if '"allow_ip_forwarding": true' not in text:
    pattern = re.compile(r'"plugins": \[\s*\{')
    text, count = pattern.subn('"plugins": [\n                  {\n                    "container_settings": { "allow_ip_forwarding": true },', text, count=1)
    if count != 1:
        sys.exit("cni.yaml: plugins block not found")
    open(path, "w").write(text)
PY
grep -q allowed-unsafe-sysctls /var/snap/microk8s/current/args/kubelet || \
  echo "--allowed-unsafe-sysctls 'net.ipv4.ip_forward'" | sudo tee -a /var/snap/microk8s/current/args/kubelet >/dev/null
sudo microk8s kubectl apply -f "$cni"
sudo snap restart microk8s
sudo microk8s status --wait-ready --timeout 600 >/dev/null

step "verify"
sleep 60
test "$(sudo microk8s kubectl get --raw /readyz)" = ok
sudo microk8s kubectl get nodes
modinfo gtp5g | grep -E '^version'
echo "PROVISION_OK"
