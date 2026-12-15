#!/usr/bin/env bash
# Local snapshot and loopback HTTPS smoke test. Run only inside the disposable signed source VM,
# following native installation and before its data is copied to restore tests.
set -euo pipefail
[[ $EUID == 0 && "$(cat /var/lib/cloud/data/instance-id)" == union-ci ]]
. /etc/os-release
[[ "$ID:$VERSION_ID" == ubuntu:24.04 ]]
umask 077

ctl=/opt/union/bin/unionctl
key=/etc/union/secrets/backup.key
test ! -e "$key"
test ! -e /etc/union/backup-remote.json
test ! -e /etc/union/secrets/gcs-backup-sa.json
test ! -e /etc/union/backup-retention
test ! -e /etc/systemd/system/union-backup.timer.d/10-schedule.conf
test -z "$(find /var/lib/union/backups -maxdepth 1 -name '*.backup' -print -quit)"
test -z "$(find /var/lib/union/backup-staging -mindepth 1 -print -quit)"
remote=/etc/union/backup-remote.json
sa=/etc/union/secrets/gcs-backup-sa.json
drive_sa=/etc/union/secrets/gdrive-backup-sa.json
retention=/etc/union/backup-retention
backups=/var/lib/union/backups
dropin_dir=/run/systemd/system/union-backup.service.d
dropin="$dropin_dir/90-ci-gcs-fixture.conf"
server=
work=
stage=source-local-backup
deny4=0
deny6=0
test ! -e "$dropin"
test ! -e "$drive_sa"
test ! -e "$backups/receipts"
cleanup() {
    if [[ -n "$server" ]]; then kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true; fi
    if [[ $deny6 == 1 ]]; then ip6tables -D OUTPUT ! -o lo -m conntrack --ctstate NEW -j REJECT; fi
    if [[ $deny4 == 1 ]]; then iptables -D OUTPUT ! -o lo -m conntrack --ctstate NEW -j REJECT; fi
    rm -f -- "$dropin" "$remote" "$sa" "$drive_sa" "$retention"
    rmdir "$dropin_dir" 2>/dev/null || true
    if [[ -n "$work" ]]; then rm -rf -- "$work"; fi
    # Empty/no receipts were prerequisites; all matching outputs belong to this test.
    find "$backups" -maxdepth 1 -type f -name '*.backup' -delete
    if [[ -d "$backups/receipts" ]]; then rm -rf -- "$backups/receipts"; fi
    "$ctl" backup schedule off >/dev/null 2>&1 || true
    rm -f -- "$key" /etc/systemd/system/union-backup.timer.d/10-schedule.conf \
        /var/lib/union/storage/ci-native-snapshot.txt
    systemctl daemon-reload
}
trap cleanup EXIT
trap 'printf "Snapshot acceptance failed: stage=%s line=%s\n" "$stage" "$LINENO" >&2; systemctl show union-backup.service -p Result -p ExecMainStatus; journalctl -u union-backup.service --no-pager -n 35 -o cat | grep -E "^(Native backup|union-backup.service:)" || true' ERR

if systemctl is-enabled --quiet union-backup.timer; then exit 1; fi
if "$ctl" backup schedule on; then exit 1; fi
if systemctl is-enabled --quiet union-backup.timer; then exit 1; fi
( set -C; openssl rand -hex 32 > "$key" )
test "$(stat -c %a:%u "$key")" = 600:0
( set -C; printf '%s\n' 'Disposable native snapshot fixture.' > /var/lib/union/storage/ci-native-snapshot.txt )
"$ctl" backup schedule set 02:30
grep -Fxq 'OnCalendar=*-*-* 02:30:00 Asia/Taipei' /etc/systemd/system/union-backup.timer.d/10-schedule.conf
"$ctl" backup schedule on
systemctl is-enabled --quiet union-backup.timer
systemctl is-active --quiet union-backup.timer
"$ctl" backup schedule status
"$ctl" backup schedule off
if systemctl is-enabled --quiet union-backup.timer; then exit 1; fi
if systemctl is-active --quiet union-backup.timer; then exit 1; fi

writer_status() {
    for unit in union-app union-worker union-reg-intake union-reg-verifier; do
        systemctl is-active "$unit" || true
    done
}
prior="$(writer_status)"
"$ctl" backup run
test "$(writer_status)" = "$prior"
mapfile -t archives < <(find /var/lib/union/backups -maxdepth 1 -type f -name '*.backup' -print)
test "${#archives[@]}" = 1
"$ctl" backup --key-file "$key" verify "$(basename "${archives[0]}")" | grep -F '"status": "verified_local"'
test -s /var/lib/redis-registration/dump.rdb
test -z "$(find /var/lib/union/backup-staging -mindepth 1 -print -quit)"
test ! -e /run/union-backup/previously-active.json
printf '%s\n' 'Native backup: real source services, valid canonical encrypted archive, schedule and writer recovery passed.'

# The disposable source VM needs loopback for the provider and the established
# SSH connection for this test. Block all new network egress before the fixture
# can use either pinned Google endpoint, as on the disposable restore target.
stage=source-gcs-loopback-isolation
iptables -I OUTPUT 1 ! -o lo -m conntrack --ctstate NEW -j REJECT
deny4=1
ip6tables -I OUTPUT 1 ! -o lo -m conntrack --ctstate NEW -j REJECT
deny6=1
iptables -C OUTPUT ! -o lo -m conntrack --ctstate NEW -j REJECT
ip6tables -C OUTPUT ! -o lo -m conntrack --ctstate NEW -j REJECT
work=$(mktemp -d /run/union-ci-gcs.XXXXXX)
cp /etc/hosts "$work/hosts"
printf '\n127.0.0.1 oauth2.googleapis.com storage.googleapis.com www.googleapis.com\n' >> "$work/hosts"
sed 's/^hosts:.*/hosts: files/' /etc/nsswitch.conf > "$work/nsswitch.conf"
openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 1 -batch \
    -subj '/CN=storage.googleapis.com' \
    -addext 'subjectAltName=DNS:storage.googleapis.com,DNS:oauth2.googleapis.com,DNS:www.googleapis.com' \
    -keyout "$work/tls.key" -out "$work/tls.pem" >/dev/null 2>&1
cat > "$work/loopback-probe.py" <<'PY'
import socket

for name in ("oauth2.googleapis.com", "storage.googleapis.com", "www.googleapis.com"):
    if {entry[4][0] for entry in socket.getaddrinfo(name, 443)} != {"127.0.0.1"}:
        raise SystemExit("provider endpoint is not restricted to loopback")
PY
mkdir -p "$dropin_dir"
cat > "$dropin" <<EOF
[Service]
BindReadOnlyPaths=$work/hosts:/etc/hosts $work/nsswitch.conf:/etc/nsswitch.conf
Environment=SSL_CERT_FILE=$work/tls.pem
ExecStartPre=/usr/bin/python3 -I $work/loopback-probe.py
EOF
systemctl daemon-reload
fixture="$(dirname -- "$0")/ubuntu_gcs_snapshot_fixture.py"
driver=/opt/union/current/runtime/bin/python3
export PYTHONPATH=/opt/union/current:/opt/union/current/vendor
"$driver" "$fixture" create-account "$work"
install -m 600 "$work/sa.json" "$sa"
printf '%s\n' '{"bucket":"fixture-backups","prefix":"fixture"}' > "$remote"
printf '%s\n' 1 > "$retention"
"$driver" "$fixture" serve "$work" &
server=$!
for _ in {1..30}; do
    [[ ! -e "$work/ready" ]] || break
    kill -0 "$server"
    sleep 0.1
done
test -e "$work/ready"

old_digest=$(sha256sum "${archives[0]}")
stage=source-gcs-rejected-upload
touch "$work/reject-upload"
if "$ctl" backup run; then exit 1; fi
printf '%s\n' oauth upload-rejected | cmp - "$work/requests"
test "$old_digest" = "$(sha256sum "${archives[0]}")"
test "$(find "$backups" -maxdepth 1 -type f -name '*.backup' | wc -l)" = 2
test -z "$(find "$backups" -name '*.receipt.json' -print -quit)"
test "$(writer_status)" = "$prior"
test ! -e /run/union-backup/previously-active.json
test -z "$(find /var/lib/union/backup-staging -mindepth 1 -print -quit)"
rm "$work/reject-upload"
stage=source-gcs-verified-upload
"$ctl" backup run
test "$(writer_status)" = "$prior"
test ! -e /run/union-backup/previously-active.json
test -z "$(find /var/lib/union/backup-staging -mindepth 1 -print -quit)"
test ! -e "${archives[0]}"
test ! -e "$work/invalid-request"
printf '%s\n' oauth upload-rejected oauth upload-verified | cmp - "$work/requests"
mapfile -t archives < <(find "$backups" -maxdepth 1 -type f -name '*.backup' -print)
test "${#archives[@]}" = 1
"$driver" - "$work" "${archives[0]}" <<'PY'
import hashlib
import json
from pathlib import Path
import runpy
import stat
import sys

work, archive = map(Path, sys.argv[1:])
received = json.loads((work / "received.json").read_text())
receipt = archive.parent / "receipts" / (archive.name + ".receipt.json")
assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
assert receipt.stat().st_uid == 0
assert sorted(receipt.parent.glob("*.receipt.json")) == [receipt]
uploader = runpy.run_path("/opt/union/current/deploy/linux/bin/union-backup-upload")
parsed = uploader["verified_receipt"](uploader["load_backup"](), receipt, "fixture-backups", "fixture")
with archive.open("rb") as stream:
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
assert parsed == (archive.name, f"fixture/{archive.name}", "51", archive.stat().st_size, digest)
assert parsed[1:] == (received["name"], received["generation"], int(received["size"]), received["sha256"])
PY
printf '%s\n' 'Native backup HTTPS: signed OAuth, create-only checksum, same-parser pinned receipt, and failure-safe retention passed.'
stage=source-drive-verified-upload
mv -- "$sa" "$drive_sa"
printf '%s\n' '{"provider":"gdrive","drive_id":"snapshot_fixture_drive","folder_id":"snapshot_fixture_folder"}' > "$remote"
touch "$work/drive-mode"
"$ctl" backup run
test "$(writer_status)" = "$prior"
test ! -e "$work/invalid-request"
printf '%s\n' oauth upload-rejected oauth upload-verified drive-oauth drive-session drive-verified | cmp - "$work/requests"
mapfile -t drive_archives < <(find "$backups" -maxdepth 1 -type f -name '*.backup' -print)
test "${#drive_archives[@]}" = 1
test "${drive_archives[0]}" != "${archives[0]}"
"$driver" - "$work" "${drive_archives[0]}" <<'PY'
import hashlib
import json
from pathlib import Path
import runpy
import stat
import sys

work, archive = map(Path, sys.argv[1:])
uploaded = json.loads((work / "drive-received.json").read_text())
receipt = archive.parent / "receipts" / (archive.name + ".receipt.json")
assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
uploader = runpy.run_path("/opt/union/current/deploy/linux/bin/union-backup-upload")
parsed = uploader["verified_drive_receipt"](uploader["load_backup"](), receipt, uploaded["driveId"], uploaded["parents"][0])
with archive.open("rb") as stream:
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
assert parsed == (archive.name, uploaded["id"], archive.stat().st_size, digest)
assert uploaded["sha256"] == digest
PY
printf '%s\n' 'Native Workspace backup HTTPS: signed OAuth, resumable upload, Drive receipt and local rotation passed.'
