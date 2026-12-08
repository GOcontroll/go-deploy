#!/bin/bash
# The lock-down of an enrolment against real programs, in a root that is thrown away.
#
#   sudo tests/real/run.sh            (Debian or Ubuntu, x86 or arm; WSL: wsl -u root tests/real/run.sh)
#
# What it does: a private mount namespace; in it an overlay over / whose changes go to a tmpfs;
# a chroot into that overlay. Inside, apt installs openssh-server, sshpass, nodejs and
# node-bcryptjs (into the overlay), a real sshd is started on 127.0.0.1 in a network namespace of
# its own, and go-deploy's enrolment runs with the real useradd, chpasswd, usermod, userdel, visudo,
# sudo, sshd and node. Only systemctl and go-sn are stand-ins (inner.sh): there is no systemd in a
# chroot. Then the logins are tried for real over SSH.
#
# Nothing of the machine it runs on is changed: no account, no file under /etc, no service. When
# the script ends the namespace is gone and with it every mount; the tmpfs holds the only copy of
# what was written.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)

if [ "$(id -u)" != 0 ]; then
    echo "run.sh: needs root (it makes a mount namespace and a chroot)" >&2
    exit 2
fi
if [ "${GO_DEPLOY_REAL_INSIDE:-}" != 1 ]; then
    WORK=$(mktemp -d /tmp/go-deploy-real.XXXXXX)
    set +e
    env GO_DEPLOY_REAL_INSIDE=1 GO_DEPLOY_REAL_WORK="$WORK" unshare --mount --propagation private -- /bin/bash "$0" "$@"
    status=$?
    rmdir "$WORK"   # empty again: everything in it was a mount of the namespace that is gone
    exit $status
fi

WORK="$GO_DEPLOY_REAL_WORK"
mount -t tmpfs -o size=2g,mode=0755 tmpfs "$WORK"
mkdir "$WORK/upper" "$WORK/work" "$WORK/root"
mount -t overlay overlay -o "lowerdir=/,upperdir=$WORK/upper,workdir=$WORK/work" "$WORK/root"
ROOT="$WORK/root"

mount -t proc proc "$ROOT/proc"
mount --rbind /dev "$ROOT/dev"
mount -t tmpfs tmpfs "$ROOT/run"
mount -t tmpfs tmpfs "$ROOT/tmp"
mkdir -p "$ROOT/repo" "$ROOT/others"
mount --bind -o ro "$REPO" "$ROOT/repo"
# The files of the other programs as their repositories have them, where those are checked out
# next to this one (go-web-ui: its settings and its own reader of the variables; SetupRootfs: the
# settings.js of Node-RED on the image).
for other in go-web-ui; do
    if [ -d "$REPO/../$other" ]; then
        mkdir -p "$ROOT/others/$other"
        mount --bind -o ro "$REPO/../$other" "$ROOT/others/$other"
    fi
done
if [ -f "$REPO/../../SetupRootfs/settings.js" ]; then
    cp "$REPO/../../SetupRootfs/settings.js" "$ROOT/others/settings.js"
fi
# Name resolution for apt (on WSL /etc/resolv.conf points outside the overlay).
rm -f "$ROOT/etc/resolv.conf"
cat /etc/resolv.conf > "$ROOT/etc/resolv.conf" 2>/dev/null || true

set +e
chroot "$ROOT" /bin/bash /repo/tests/real/inner.sh "$@"
status=$?
set -e
# The marks on the machine itself, for whoever wants to see that nothing was left behind.
echo "--- on the machine itself, after the run ---"
echo "accounts named fleet-*: $(grep -c '^fleet-' /etc/passwd || true)"
echo "sudo rule $( [ -e /etc/sudoers.d/gocontroll-fleet ] && echo PRESENT || echo absent ), sshd drop-in $( [ -e /etc/ssh/sshd_config.d/00-gocontroll-fleet.conf ] && echo PRESENT || echo absent ), /etc/go-deploy $( [ -e /etc/go-deploy ] && echo PRESENT || echo absent )"
exit $status
