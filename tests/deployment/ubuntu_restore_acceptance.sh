#!/usr/bin/env bash
# Sourced by ubuntu_native_acceptance.sh after its existing source VM passes.
set -euo pipefail
offline="${UNION_OFFLINE_MIGRATION:-0}"
source_mode=source
target_mode=target
if [[ "$offline" == "1" ]]; then
  source_mode=source-offline
  target_mode=target-offline
fi
guest "cd acceptance; sudo env PYTHONPATH=/opt/union/current:/opt/union/current/vendor /opt/union/current/runtime/bin/python3 ubuntu_restore_fixture.py $source_mode /var/tmp/ci-restore-source"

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
scp -q -P 22133 "${options[@]}" -r deploy/linux tests/deployment/ubuntu_restore_fixture.py tests/deployment/ubuntu_gcs_restore_fixture.py \
  "$root/current" "$root/previous" "$root/public.pem" "$root/ci-restore-source" ubuntu@127.0.0.1:acceptance/
guest bash -se -- "$offline" "$target_mode" <<'GUEST'
set -Eeuo pipefail
stage=target-native-packages
trap 'printf "Recovery target failed: stage=%s line=%s\n" "$stage" "$LINENO" >&2' ERR
cd acceptance
sudo apt-get -qq -o Acquire::Languages=none update
sudo env DEBIAN_FRONTEND=noninteractive apt-get -qq install --no-install-recommends mysql-server redis-server iptables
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
if [[ "$1" == "1" ]]; then
  stage=target-scoped-offline-wizard
  sudo iptables -I OUTPUT 1 ! -o lo -m conntrack --ctstate NEW -j REJECT
  sudo ip6tables -I OUTPUT 1 ! -o lo -m conntrack --ctstate NEW -j REJECT
  offline_wizard() {
    printf '2\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n' "$admitted_backup"       "$(sudo cat ci-restore-source/compatible/archive.sha256)" ci-restore-source/pack-key       ci-restore-source/source-totp ci-restore-source/source-hmac       "$(sudo sha256sum ci-restore-source/source-hmac | cut -d ' ' -f 1)" "$1" |
      sudo ./linux/install.sh --wizard --restore --release current --previous-release previous         --public-key public.pem --root-password-file ci-restore-source/synthetic-root-password
  }
  offline_wizard 'no' | grep -F '"status": "configuration_preview"'
  readonly_gate
  offline_wizard 'RESTORE union_db' | grep -F '"status": "restored"'
else
stage=target-gcs-private-https-provider
# This disposable target needs loopback only. Established inbound SSH stays
# usable; any new non-loopback connection (including to real Google) is denied.
sudo iptables -I OUTPUT 1 ! -o lo -m conntrack --ctstate NEW -j REJECT
sudo ip6tables -I OUTPUT 1 ! -o lo -m conntrack --ctstate NEW -j REJECT
sudo cp /etc/hosts /var/tmp/ci-gcs-restore-original-hosts
sudo install -d -m 0700 /var/tmp/ci-gcs-restore
gcs=/var/tmp/ci-gcs-restore
# Dedicated synthetic keys and CA for the disposable second Ubuntu VM only.
sudo sh -c 'umask 077; openssl genrsa -out "$1/fixture-sa.pem" 2048 2>/dev/null;
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=discardable-gcs-fixture       -addext "subjectAltName=DNS:oauth2.googleapis.com,DNS:storage.googleapis.com,DNS:www.googleapis.com"       -keyout "$1/fixture-tls.pem" -out "$1/fixture.crt" >/dev/null 2>&1' sh "$gcs"
sudo install -m 0644 "$gcs/fixture.crt" /usr/local/share/ca-certificates/ci-gcs-restore.crt
sudo update-ca-certificates >/dev/null
printf '\n127.0.0.1 oauth2.googleapis.com storage.googleapis.com www.googleapis.com\n' | sudo tee -a /etc/hosts >/dev/null
for host in oauth2.googleapis.com storage.googleapis.com www.googleapis.com; do
  test "$(getent ahostsv4 "$host" | awk '{print $1}' | sort -u)" = 127.0.0.1
done
sudo python3 ubuntu_gcs_restore_fixture.py "$gcs" "$admitted_backup" prepare
sudo systemd-run --quiet --unit=union-ci-gcs-fixture \
  -p IPAddressDeny=any -p IPAddressAllow=localhost /usr/bin/python3 \
  "$PWD/ubuntu_gcs_restore_fixture.py" "$gcs" "$PWD/$admitted_backup" serve
for _ in {1..40}; do
  if sudo test -e "$gcs/ready"; then break; fi
  sleep .25
done
sudo test -e "$gcs/ready"
gcs_args=(--restore --restore-receipt "$gcs/receipt.json" --remote-config "$gcs/remote.json"
          --gcs-read-sa-file "$gcs/read-sa.json" "${args[@]:5}")
stage=target-gcs-zero-write-preview
sudo ./linux/install.sh "${gcs_args[@]}" | grep -F '"status": "gcs_plan_only"'
readonly_gate
stage=target-gcs-negative-generation-digest-key
for path in wrong-generation.json wrong-digest.json; do
  negative=("${gcs_args[@]}")
  negative[2]="$gcs/$path"
  if sudo ./linux/install.sh "${negative[@]}" --confirm-restore 'RESTORE union_db' \
      --root-password-file ci-restore-source/synthetic-root-password > gcs-negative.log 2>&1; then
    echo 'Incorrect GCS generation or digest admitted' >&2; exit 1
  fi
  grep -F 'backup authenticity, database receipt and Redis RDB gate' gcs-negative.log
  readonly_gate
done
sudo sh -c 'umask 077; openssl rand -hex 32 > "$1"' sh "$gcs/wrong-key"
negative=("${gcs_args[@]}")
negative[8]="$gcs/wrong-key"
if sudo ./linux/install.sh "${negative[@]}" --confirm-restore 'RESTORE union_db' \
    --root-password-file ci-restore-source/synthetic-root-password > gcs-negative.log 2>&1; then
  echo 'Incorrect GCS backup key admitted' >&2; exit 1
fi
grep -F 'backup authenticity, database receipt and Redis RDB gate' gcs-negative.log
readonly_gate
drive_args=(--restore --restore-receipt "$gcs/drive-receipt.json" --remote-config "$gcs/drive-remote.json"
            --gdrive-read-token-file "$gcs/drive-read-token" "${args[@]:5}")
stage=target-drive-zero-write-preview
sudo ./linux/install.sh "${drive_args[@]}" | grep -F '"status": "gdrive_plan_only"'
readonly_gate
wizard_restore() {
  {
    printf '1\n%s\n%s\n%s\n' "$gcs/drive-receipt.json" "$gcs/drive-remote.json" "$gcs/drive-read-token"
    printf '%s\n%s\n%s\n%s\n%s\n' ci-restore-source/pack-key ci-restore-source/source-totp \
      ci-restore-source/source-hmac "$(sudo sha256sum ci-restore-source/source-hmac | cut -d ' ' -f 1)" "$1"
  } | sudo ./linux/install.sh --wizard --restore --release current --previous-release previous \
      --public-key public.pem --root-password-file ci-restore-source/synthetic-root-password
}
wizard_restore 'no' | grep -F '"status": "configuration_preview"'
readonly_gate
stage=target-drive-negative-id-digest
for path in drive-wrong-file.json drive-wrong-digest.json; do
  negative=("${drive_args[@]}")
  negative[2]="$gcs/$path"
  if sudo ./linux/install.sh "${negative[@]}" --confirm-restore 'RESTORE union_db' \
      --root-password-file ci-restore-source/synthetic-root-password > drive-negative.log 2>&1; then
    echo 'Incorrect Drive file ID or digest admitted' >&2; exit 1
  fi
  grep -F 'backup authenticity, database receipt and Redis RDB gate' drive-negative.log
  readonly_gate
done
stage=target-confirmed-drive-restore
if ! wizard_restore 'RESTORE union_db' | grep -F '"status": "restored"'; then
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
sudo systemctl stop union-ci-gcs-fixture
sudo cp /var/tmp/ci-gcs-restore-original-hosts /etc/hosts
sudo rm -- /usr/local/share/ca-certificates/ci-gcs-restore.crt
sudo update-ca-certificates --fresh >/dev/null
fi
# The installer proved one real sign-in before enabling boot. The external
# acceptance check observes an independent valid TOTP, not the consumed code.
sleep 31
sudo env PYTHONPATH=/opt/union/current:/opt/union/current/vendor /opt/union/current/runtime/bin/python3 ubuntu_restore_fixture.py "$2" ci-restore-source
GUEST
target_boot="$(guest cat /proc/sys/kernel/random/boot_id)"
guest sudo systemctl reboot || true
wait_boot "$target_boot"
# Authentication codes are single use; wait for the previous TOTP time step.
sleep 31
guest bash -se -- "$offline" "$target_mode" <<'GUEST'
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
sudo env PYTHONPATH=/opt/union/current:/opt/union/current/vendor /opt/union/current/runtime/bin/python3 ubuntu_restore_fixture.py "$2" ci-restore-source
GUEST
if [[ "$offline" == "1" ]]; then
  printf 'Fresh second Ubuntu VM recovered authentic lu_nas backup transferred by SCP, with no cloud path, and survived reboot.\n'
else
  printf 'Fresh second Ubuntu VM recovered original authenticated data from an exact synthetic Workspace Drive file and survived reboot.\n'
fi
