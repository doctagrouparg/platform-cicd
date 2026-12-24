# A server like the real ones, inside a container: systemd, SSH, Docker and Compose. Only for the tests.
# ubuntu:24.04
FROM ubuntu@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
RUN apt-get update \
  && DEBIAN_FRONTEND=noninteractive apt-get install --yes --no-install-recommends \
    apache2-utils ca-certificates dbus docker-compose-v2 docker.io iptables libpam-systemd openssh-server python3 \
    systemd systemd-sysv \
  && rm -rf /var/lib/apt/lists/* \
  && systemctl enable docker.service ssh.service && systemctl disable ssh.socket \
  # The identity is made when it starts: one made here would be the same in every container.
  && rm -f /etc/ssh/ssh_host_* && mkdir -p /etc/systemd/system/ssh.service.d \
  && printf '[Service]\nExecStartPre=\nExecStartPre=/usr/bin/ssh-keygen -A\n' > /etc/systemd/system/ssh.service.d/keys.conf
# Docker cannot keep its layers on top of the ones of this container.
VOLUME /var/lib/docker /var/lib/containerd
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
