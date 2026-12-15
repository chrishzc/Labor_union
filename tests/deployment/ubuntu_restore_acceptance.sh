#!/usr/bin/env bash
# Sourced by ubuntu_native_acceptance.sh after its existing source VM passes.
set -euo pipefail
guest 'cd acceptance; sudo env PYTHONPATH=/opt/union/current:/opt/union/current/vendor /opt/union/current/runtime/bin/python3 ubuntu_restore_fixture.py source /var/tmp/ci-restore-source'
guest 'sudo chmod 0700 /var/tmp/ci-restore-source; sudo chown -R ubuntu:ubuntu /var/tmp/ci-restore-source'
scp -q -P 22133 "${options[@]}" -r ubuntu@127.0.0.1:/var/tmp/ci-restore-source "$root"
kill "$tunnel_pid"
wait "$tunnel_pid" 2>/dev/null || true
tunnel_pid=
kill "$qemu_pid"
wait "$qemu_pid" 2>/dev/null || true
qemu_pid=
rm -f "$vm/disk.img" "$vm/known_hosts" "$vm/seed.img"
qemu-img create -q -F qcow2 -b "$vm/$image" -f qcow2 "$vm/disk.img" 10G
printf 'instance-id: union-recovery-ci-target\nlocal-hostname: union-recovery-ci-target\n' > "$vm/seed/meta-data"
cloud-localds "$vm/seed.img" "$vm/seed/user-data" "$vm/seed/meta-data"
qemu-system-x86_64 -machine "pc,accel=$accel" -cpu "$cpu" -smp 2 -m 2560 -display none \
  -serial "file:$vm/recovery-serial.log" \
  -drive "if=virtio,format=qcow2,file=$vm/disk.img" \
  -drive "media=cdrom,format=raw,file=$vm/seed.img,readonly=on" \
  -netdev user,id=net0,hostfwd=tcp:127.0.0.1:22133-:22 -device virtio-net-pci,netdev=net0 &
qemu_pid=$!
wait_boot
guest 'set -e; cloud-init status --wait; . /etc/os-release; test "$ID:$VERSION_ID" = ubuntu:24.04; mkdir -m 700 acceptance'
scp -q -P 22133 "${options[@]}" -r deploy/linux tests/deployment/ubuntu_restore_fixture.py \
  "$root/current" "$root/previous" "$root/public.pem" "$root/ci-restore-source" ubuntu@127.0.0.1:acceptance/
guest bash -se <<'GUEST'
set -Eeuo pipefail
stage=target-native-packages
trap 'printf "Recovery target failed: stage=%s line=%s\n" "$stage" "$LINENO" >&2' ERR
cd acceptance
sudo apt-get -qq -o Acquire::Languages=none update
sudo env DEBIAN_FRONTEND=noninteractive apt-get -qq install --no-install-recommends mysql-server redis-server
sudo systemctl disable --now redis-server.service
sudo systemctl start mysql.service
stage=target-private-inputs
sudo chown -R root:root ci-restore-source public.pem
sudo chmod 0700 ci-restore-source
sudo chmod 0600 ci-restore-source/pack-key ci-restore-source/source-totp ci-restore-source/source-hmac \
  ci-restore-source/synthetic-root-password ci-restore-source/synthetic-verifier-seed
sudo chmod 0644 public.pem
mysql_local() { sudo mysql --protocol=socket --batch --skip-column-names --user=root "$@"; }
admitted_backup="$(sudo find ci-restore-source/compatible -maxdepth 1 -name '*.backup' -type f)"
args=(--restore --backup-file "$admitted_backup" --archive-sha256 "$(sudo sha256sum "$admitted_backup" | cut -d ' ' -f1)" --backup-key-file ci-restore-source/pack-key
      --totp-key-file ci-restore-source/source-totp --receipt-hmac-key-file ci-restore-source/source-hmac
      --receipt-hmac-sha256 "$(sudo sha256sum ci-restore-source/source-hmac | cut -d ' ' -f 1)"
      --release current --previous-release previous --public-key public.pem)
readonly_gate() {
  [[ ! -e /etc/union && ! -e /opt/union && ! -e /var/lib/union ]]
  test "$(mysql_local -e "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME NOT IN ('information_schema','mysql','performance_schema','sys');")" = 0
}
stage=target-readonly-restore-preview
readonly_gate
sudo ./linux/install.sh "${args[@]}" | grep -F '"status": "verified_preflight_only"'
readonly_gate
stage=target-incompatible-schema-negative
incompatible="$(sudo find ci-restore-source/incompatible -maxdepth 1 -name '*.backup' -type f)"
negative=("${args[@]}")
negative[2]="$incompatible"
negative[4]="$(sudo sha256sum "$incompatible" | cut -d ' ' -f1)"
if sudo ./linux/install.sh "${negative[@]}" --confirm-restore 'RESTORE union_db'      --root-password-file ci-restore-source/synthetic-root-password > incompatible.log 2>&1; then
  echo 'Authentic but incompatible SQL admitted' >&2; exit 1
fi
grep -F 'restored schema inventory and existing administrator key check' incompatible.log
readonly_gate
stage=target-existing-database-negative
mysql_local -e 'CREATE DATABASE lu_test_restore_excluded; CREATE TABLE lu_test_restore_excluded.sentinel (id INT PRIMARY KEY); INSERT INTO lu_test_restore_excluded.sentinel VALUES (603);'
if sudo ./linux/install.sh "${args[@]}" --confirm-restore 'RESTORE union_db' --root-password-file ci-restore-source/synthetic-root-password; then
  echo 'Existing target incorrectly accepted' >&2; exit 1
fi
test "$(mysql_local -e 'SELECT id FROM lu_test_restore_excluded.sentinel;')" = 603
[[ ! -e /etc/union && ! -e /opt/union && ! -e /var/lib/union ]]
mysql_local -e 'DROP DATABASE lu_test_restore_excluded;'
stage=target-incompatible-digest-negative
sudo mkdir -m 700 ci-restore-source/tampered
tampered="ci-restore-source/tampered/$(basename "$admitted_backup")"
sudo cp "$admitted_backup" "$tampered"
sudo truncate -s 256 "$tampered"
negative=("${args[@]}")
negative[2]="$tampered"
if sudo ./linux/install.sh "${negative[@]}" --confirm-restore 'RESTORE union_db' --root-password-file ci-restore-source/synthetic-root-password; then
  echo 'Damaged snapshot incorrectly accepted' >&2; exit 1
fi
readonly_gate
negative[4]="$(sudo sha256sum "$tampered" | cut -d ' ' -f1)"
if sudo ./linux/install.sh "${negative[@]}" --confirm-restore 'RESTORE union_db' --root-password-file ci-restore-source/synthetic-root-password; then
  echo 'Tampered GCM accepted with changed outer digest' >&2; exit 1
fi
readonly_gate
stage=target-confirmed-restore
if ! sudo ./linux/install.sh "${args[@]}" --confirm-restore 'RESTORE union_db' \
     --root-password-file ci-restore-source/synthetic-root-password | grep -F '"status": "restored"'; then
  sudo python3 - <<'RESTORE_DIAGNOSTICS'
from pathlib import Path
import re
import subprocess

units = ("union-app.service", "union-worker.service", "union-reg-intake.service", "union-reg-verifier.service",
         "redis-server@registration.service", "redis-server@main.service", "mysql.service")
secret_dir = Path("/etc/union/secrets")
redact = [p.read_text().strip() for p in secret_dir.glob("*") if p.is_file()]
for p in Path("ci-restore-source").glob("*"):
    if p.is_file() and p.suffix != ".backup":
        redact.append(p.read_text().strip())
for unit in units:
    state = subprocess.run(["systemctl", "show", "-p", "ActiveState", "-p", "Result", "-p", "ExecMainStatus", unit],
                           capture_output=True, text=True, timeout=5).stdout.strip()
    print(f"Restore unit: {unit}\n{state}", flush=True)
    lines = subprocess.run(["journalctl", "--no-pager", "-b", "-u", unit, "-n", "28", "-o", "cat"],
                           capture_output=True, text=True, timeout=5).stdout
    for secret in redact:
        if secret:
            lines = lines.replace(secret, "<redacted>")
    lines = re.sub(r"(?i)(password|secret|token|authorization)\s*[=:]\s*\S+", r"\1=<redacted>", lines)
    print(lines, flush=True)
RESTORE_DIAGNOSTICS
  exit 1
fi
# The installer proved one real sign-in before enabling boot. The external
# acceptance check observes an independent valid TOTP, not the consumed code.
sleep 31
sudo env PYTHONPATH=/opt/union/current:/opt/union/current/vendor /opt/union/current/runtime/bin/python3 ubuntu_restore_fixture.py target ci-restore-source
GUEST
target_boot="$(guest cat /proc/sys/kernel/random/boot_id)"
guest sudo systemctl reboot || true
wait_boot "$target_boot"
# Authentication codes are single use; wait for the previous TOTP time step.
sleep 31
guest bash -se <<'GUEST'
set -euo pipefail
cd acceptance
for _ in {1..90}; do
  if curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then break; fi
  sleep 2
done
for unit in mysql.service redis-server@main.service redis-server@registration.service union-app.service union-worker.service union-reg-verifier.service union-reg-intake.service; do
  sudo systemctl is-active --quiet "$unit"
  sudo systemctl is-enabled --quiet "$unit"
done
sudo env PYTHONPATH=/opt/union/current:/opt/union/current/vendor /opt/union/current/runtime/bin/python3 ubuntu_restore_fixture.py target ci-restore-source
GUEST
printf 'Fresh second Ubuntu VM recovered original authenticated data and survived actual reboot.\n'
