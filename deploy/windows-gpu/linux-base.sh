#!/bin/bash
# Turns a plain Ubuntu in WSL into the clean base that every container job starts from
# (docs/gpu-runner.md). fleet_gpu_linux.py runs this once, as root in that Linux, and
# again whenever this file changes. No job ever runs in the base itself.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# No Windows drives and no Windows programs in here. .wslconfig already blocks the
# drives for the whole virtual machine; this keeps WSL from trying.
cat > /etc/wsl.conf <<'CONF'
[automount]
enabled=false
[interop]
enabled=false
appendWindowsPath=false
[boot]
systemd=false
CONF

apt-get -qq update
apt-get -qy install --no-install-recommends \
    ca-certificates curl git iptables kmod docker.io docker-buildx >/dev/null 2>&1

key=/usr/share/keyrings/nvidia-container-toolkit.asc
curl -fsSL -o "$key" https://nvidia.github.io/libnvidia-container/gpgkey
echo "c880576d6cf75a48e5027a871bac70fd0421ab07d2b55f30877b21f1c87959c9  $key" | sha256sum -c - >/dev/null
echo "deb [signed-by=$key] https://nvidia.github.io/libnvidia-container/stable/deb/amd64 /" \
    > /etc/apt/sources.list.d/nvidia-container-toolkit.list
apt-get -qq update
apt-get -qy install --no-install-recommends nvidia-container-toolkit >/dev/null 2>&1
nvidia-ctk runtime configure --runtime=docker >/dev/null 2>&1

apt-get clean
rm -rf /var/lib/apt/lists/* /var/log/*.log /tmp/*
fstrim / 2>/dev/null || true
docker --version
nvidia-ctk --version | head -n 1
du -shx / 2>/dev/null | cut -f 1
