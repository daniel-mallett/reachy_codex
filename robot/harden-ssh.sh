#!/bin/sh
# Run on the robot after verifying a separate key-authenticated SSH login works:
# sudo sh ~/reachy-codex/robot/harden-ssh.sh
set -eu

[ "$(id -u)" = 0 ] || { echo 'Run with sudo on the robot.' >&2; exit 1; }
[ -n "${SUDO_USER:-}" ] || { echo 'Run from the verified SSH user via sudo.' >&2; exit 1; }
user_home=$(getent passwd "$SUDO_USER" | cut -d: -f6)
[ -s "$user_home/.ssh/authorized_keys" ] || { echo 'No authorized SSH keys found.' >&2; exit 1; }

config=/etc/ssh/sshd_config.d/00-reachy-key-only.conf
[ ! -e "$config" ] || { echo "$config already exists; inspect it before changing it." >&2; exit 1; }
mkdir -p /etc/ssh/sshd_config.d
rollback() {
    rm -f "$config"
}
trap rollback EXIT
cat > "$config" <<'CONFIG'
# Reachy Codex: verified public-key access only; never allow root SSH login.
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
CONFIG
chmod 644 "$config"
/usr/sbin/sshd -t
settings=$(/usr/sbin/sshd -T -C "user=$SUDO_USER,host=localhost,addr=127.0.0.1")
for required in 'pubkeyauthentication yes' 'passwordauthentication no' \
                'kbdinteractiveauthentication no' 'permitrootlogin no'; do
    printf '%s\n' "$settings" | grep -qx "$required" || {
        echo "Another SSH configuration overrides: $required. No change applied." >&2
        exit 1
    }
done
systemctl reload ssh
trap - EXIT
echo 'SSH now accepts keys only. Keep this terminal open and verify a second key login.'
echo 'Also run passwd as your normal user to replace the vendor password for local/sudo use.'
