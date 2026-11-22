#!/usr/bin/env bash
set -euo pipefail

case "${SANDBOX_LIFECYCLE:-}" in
  create|update) ;;
  *)
    printf 'Unsupported sandbox lifecycle: %s\n' "${SANDBOX_LIFECYCLE:-unset}" >&2
    exit 1
    ;;
esac

cat > /etc/apt/apt.conf.d/80-quicksand-retries <<'EOF'
Acquire::Retries "10";
Acquire::http::Timeout "20";
Acquire::https::Timeout "20";
Acquire::Queue-Mode "access";
EOF

# python3-setuptools backports distutils for Ubuntu's python docker-compose
# (removed in Python 3.12), which the podman-docker shim delegates to.
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  openssh-server \
  git \
  openjdk-21-jdk \
  maven \
  nodejs \
  npm \
  nftables \
  podman \
  podman-compose \
  podman-docker \
  uidmap \
  slirp4netns \
  fuse-overlayfs \
  ripgrep \
  python3-setuptools \
  systemd-timesyncd

install -m 0755 /mnt/init/configure-execution.py /usr/local/sbin/opencode-configure-execution
printf 'Configuring sandbox execution account...\n'
execution_user="$(/usr/local/sbin/opencode-configure-execution)"
runuser -u "$execution_user" -- git config --global core.preloadIndex false

bash /mnt/init/install-firewall.sh

# Use the Paris Observatory servers as the primary and fallback time sources.
# The base image was built inside a container and carries /.dockerenv, which
# makes systemd-detect-virt report "docker"; container-conditioned services
# such as systemd-timesyncd are then skipped at every boot and NTP never runs.
rm -f /.dockerenv
install -d -m 0755 /etc/systemd/timesyncd.conf.d
cat > /etc/systemd/timesyncd.conf.d/10-opencode-timesync.conf <<'EOF'
[Time]
NTP=145.238.80.80
FallbackNTP=145.238.80.83
EOF
systemctl enable systemd-timesyncd.service
timedatectl set-ntp true

id podmanuser >/dev/null 2>&1 || useradd --create-home --shell /bin/bash podmanuser
grep -q '^podmanuser:' /etc/subuid || usermod --add-subuids 100000-165535 podmanuser
grep -q '^podmanuser:' /etc/subgid || usermod --add-subgids 100000-165535 podmanuser
podman_uid="$(id -u podmanuser)"
loginctl enable-linger podmanuser
cat > /etc/tmpfiles.d/podman-rootless.conf <<EOF
d /run/user/$podman_uid 0700 podmanuser podmanuser -
EOF
systemd-tmpfiles --create /etc/tmpfiles.d/podman-rootless.conf
cat > /etc/profile.d/podman-rootless.sh <<'EOF'
if [ "$(id -u)" -ne 0 ]; then
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
fi
EOF

mkdir -p /run/sshd /etc/ssh/sshd_config.d /root/.ssh
printf 'PermitRootLogin yes\nPasswordAuthentication yes\n' > /etc/ssh/sshd_config.d/99-demo.conf
passwd --lock root
chmod 700 /root/.ssh
systemctl enable ssh
