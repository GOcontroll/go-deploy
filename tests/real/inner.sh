#!/bin/bash
# Runs inside the throw-away root of run.sh. Never run this on a machine you want to keep:
# it sets root's password, makes accounts and starts an sshd.
set -uo pipefail
if [ ! -d /repo/tests/real ] || [ "${GO_DEPLOY_REAL_INSIDE:-}" != 1 ]; then
    echo "inner.sh: only inside the root run.sh makes" >&2
    exit 2
fi
export LC_ALL=C DEBIAN_FRONTEND=noninteractive
export PATH=/fakebin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# ── What a controller has and this machine may not: sshd, sudo, node (into the overlay) ──
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d   # no service is started by a package
chmod 755 /usr/sbin/policy-rc.d
need=""
for pair in sshd:openssh-server sshpass:sshpass node:nodejs sudo:sudo ip:iproute2 ssh:openssh-client; do
    command -v "${pair%%:*}" >/dev/null || need="$need ${pair##*:}"
done
if [ -n "$need" ]; then
    echo "--- apt-get install$need (into the overlay) ---"
    apt-get -q update >/tmp/apt.log 2>&1 && apt-get -q -y --no-install-recommends install $need >>/tmp/apt.log 2>&1 \
        || { echo "apt could not install$need (no network?): the steps that need them are skipped"; tail -5 /tmp/apt.log; }
fi
# bcryptjs 2.4.3: the library Node-RED checks the login of its editor with (Debian has no package of it).
if [ ! -d /usr/share/nodejs/bcryptjs ]; then
    mkdir -p /usr/share/nodejs /tmp/bcryptjs
    python3 -I -c 'import sys, urllib.request; sys.stdout.buffer.write(urllib.request.urlopen("https://registry.npmjs.org/bcryptjs/-/bcryptjs-2.4.3.tgz", timeout=30).read())' \
        2>/dev/null | tar -xz -C /tmp/bcryptjs 2>/dev/null && mv /tmp/bcryptjs/package /usr/share/nodejs/bcryptjs \
        || echo "bcryptjs could not be fetched: the check of Node-RED's hash with it is skipped"
fi

# ── Stand-ins: there is no systemd in a chroot, and no go-sn on this machine ──
mkdir -p /fakebin /var/log/fake
cat > /fakebin/systemctl <<'EOF'
#!/bin/bash
echo "$*" >> /var/log/fake/systemctl
case "$1" in
    show) echo loaded ;;
    is-active) [ "${!#}" = ssh.service ] && [ -f /run/sshd.pid ] && exit 0; [ "${!#}" = ssh.service ] && exit 3; exit 0 ;;
    is-enabled) exit 0 ;;
    reload) kill -HUP "$(cat /run/sshd.pid)" ;;    # what systemctl reload ssh does: a real reload of the real sshd
esac
exit 0
EOF
cat > /fakebin/go-sn <<'EOF'
#!/bin/sh
echo D1AE-B001-B001-A001
EOF
# usermod as it is, until a test wants the lock of root to fail.
cat > /fakebin/usermod <<'EOF'
#!/bin/sh
if [ -e /tmp/usermod-fails ] && [ "$1" = "-L" ]; then echo "usermod: made to fail" >&2; exit 1; fi
exec /usr/sbin/usermod "$@"
EOF
chmod 755 /fakebin/*

# ── The controller as the image leaves it ──
echo 'root:root' | chpasswd
id GOcontroll >/dev/null 2>&1 || useradd --create-home --badname --shell /bin/bash GOcontroll 2>/dev/null \
    || useradd --create-home --shell /bin/bash GOcontroll
echo 'GOcontroll:factory-default' | chpasswd
usermod -aG sudo GOcontroll
rm -f /etc/sudoers.d/gocontroll-fleet /etc/ssh/sshd_config.d/00-gocontroll-fleet.conf /etc/nologin
# sudo's rules as an image has them: every file root's and 0440 (a machine this runs on may have a
# file with another mode; visudo -c then fails, and go-deploy rightly refuses to close root).
chown root:root /etc/sudoers.d/* 2>/dev/null; chmod 0440 /etc/sudoers.d/* 2>/dev/null
rm -rf /etc/go-deploy /etc/gocontroll
mkdir -p /etc/ssh/sshd_config.d /root/.node-red /root/.ssh
echo "PermitRootLogin yes" > /etc/ssh/sshd_config.d/root.conf        # SetupRootfs instbase.sh
if [ -f /others/go-web-ui/debian/go_webui.conf ]; then
    install -m 600 /others/go-web-ui/debian/go_webui.conf /etc/go_webui.conf
else
    printf 'ip=0.0.0.0\nport=5000\npass_hash=%064d\nservice_blacklist=\nssl_gen=false\nssl_key=\nssl_cert=\n' 0 > /etc/go_webui.conf
fi
if [ -f /others/settings.js ]; then
    cp /others/settings.js /root/.node-red/settings.js
else
    printf 'module.exports = {\n    adminAuth: { type: "credentials", users: [] },\n    uiPort: 1880,\n}\n' > /root/.node-red/settings.js
fi
rm -f /root/.ssh/id_test /root/.ssh/id_test.pub
if command -v ssh-keygen >/dev/null; then
    ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/id_test
    cat /root/.ssh/id_test.pub > /root/.ssh/authorized_keys           # a key somebody gave root
    chmod 600 /root/.ssh/authorized_keys
fi

# ── The rest in a network namespace of its own: the sshd of the test is reachable from nowhere ──
exec unshare --net -- /bin/bash -c '
    ip link set lo up 2>/dev/null || true
    if command -v sshd >/dev/null; then
        ssh-keygen -A >/dev/null
        mkdir -p /run/sshd
        /usr/sbin/sshd -o PidFile=/run/sshd.pid -o ListenAddress=127.0.0.1 -p 22 -E /tmp/sshd.log
        sleep 1
    fi
    python3 -I /repo/tests/real/drive.py "$@"
    status=$?
    [ -f /run/sshd.pid ] && kill "$(cat /run/sshd.pid)" 2>/dev/null
    pkill -u fleet-b001 2>/dev/null; pkill -u fleet-b002 2>/dev/null
    exit $status
' drive "$@"
