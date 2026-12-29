#!/usr/bin/env bash
# Run only on the isolated GitHub Ubuntu runner. No production key or data.
set -euo pipefail
root="${1:?expected prepared test bundles}"
vm="$root/vm"
mkdir -m 700 "$vm" "$vm/seed"
qemu_pid=
tunnel_pid=
cleanup() {
  if [[ -n "$tunnel_pid" ]]; then kill "$tunnel_pid" 2>/dev/null || true; fi
  if [[ -n "$qemu_pid" ]]; then kill "$qemu_pid" 2>/dev/null || true; wait "$qemu_pid" 2>/dev/null || true; fi
  rm -f "$vm/id" "$vm/id.pub" "$vm/disk.img" "$vm/seed.img"
}
trap cleanup EXIT

base=https://cloud-images.ubuntu.com/noble/20261017
image=noble-server-cloudimg-amd64.img
curl -fsSL --retry 3 "$base/$image" -o "$vm/$image"
(cd "$vm"; printf '%s  %s\n' 04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94 "$image" | sha256sum --check --strict -)
qemu-img create -q -F qcow2 -b "$vm/$image" -f qcow2 "$vm/disk.img" 10G
ssh-keygen -q -t ed25519 -N '' -f "$vm/id"
printf 'instance-id: union-ci\nlocal-hostname: union-ci\n' > "$vm/seed/meta-data"
printf '#cloud-config\nssh_authorized_keys:\n  - %s\n' "$(cat "$vm/id.pub")" > "$vm/seed/user-data"
cloud-localds "$vm/seed.img" "$vm/seed/user-data" "$vm/seed/meta-data"
if [[ -c /dev/kvm ]]; then sudo chown "$(id -un)" /dev/kvm; fi
accel=tcg
cpu=max
if [[ -w /dev/kvm ]]; then accel=kvm; cpu=host; fi
printf 'QEMU accelerator: %s, CPU: %s\n' "$accel" "$cpu"
qemu-system-x86_64 -machine "pc,accel=$accel" -cpu "$cpu" -smp 2 -m 2560 -display none \
  -serial "file:$vm/serial.log" \
  -drive "if=virtio,format=qcow2,file=$vm/disk.img" \
  -drive "media=cdrom,format=raw,file=$vm/seed.img,readonly=on" \
  -netdev user,id=net0,hostfwd=tcp:127.0.0.1:22133-:22 -device virtio-net-pci,netdev=net0 &
qemu_pid=$!
options=(-i "$vm/id" -o BatchMode=yes -o ConnectTimeout=3 -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=$vm/known_hosts")
guest() { ssh "${options[@]}" -p 22133 ubuntu@127.0.0.1 "$@"; }
wait_boot() {
  local previous="${1:-}" current
  for _ in {1..90}; do
    current="$(guest cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)"
    if [[ -n "$current" && "$current" != "$previous" ]]; then return 0; fi
    kill -0 "$qemu_pid"
    sleep 4
  done
  echo "Guest VM did not reach SSH with a new boot ID." >&2
  return 1
}
wait_boot
guest 'set -e; cloud-init status --wait; . /etc/os-release; test "$ID:$VERSION_ID" = ubuntu:24.04; test "$(ps -p 1 -o comm=)" = systemd; python3 -V'
guest 'mkdir -m 700 acceptance'
scp -q -P 22133 "${options[@]}" -r deploy/linux tests/deployment/ubuntu_remote_backup_acceptance.sh tests/deployment/ubuntu_tunnel_acceptance.sh "$root/current" "$root/previous" "$root/public.pem" ubuntu@127.0.0.1:acceptance/
scp -q -P 22133 "${options[@]}" tests/deployment/ubuntu_restore_fixture.py ubuntu@127.0.0.1:acceptance/
scp -q -P 22133 "${options[@]}" tests/deployment/ubuntu_native_snapshot_acceptance.sh tests/deployment/ubuntu_gcs_snapshot_fixture.py ubuntu@127.0.0.1:acceptance/
guest bash -se <<'GUEST'
set -euo pipefail
cd acceptance
[[ ! -e /etc/union && ! -e /opt/union ]]
./linux/install.sh | grep -F '此模式零變更'
[[ ! -e /etc/union && ! -e /opt/union ]]
mkdir -m 700 preview rejected
printf '\n\n\n\n\n\n\nINSTALL union_db\n' | ./linux/install.sh --wizard --prepare-only --root preview
test -f preview/etc/union/union.env
if printf 'http://invalid.example\n\n' | ./linux/install.sh --wizard --prepare-only --root rejected; then
  echo 'Wizard accepted an insecure public origin' >&2; exit 1
fi
test -z "$(ls -A rejected)"
verify() {
  ./linux/bin/union-update verify --manifest "$1/manifest.json" --signature "$2/manifest.json.sig" \
    --artifact "$1/union-v$3-linux-x64.tar.gz" --public-key public.pem
}
verify current current 1.0.1
verify previous previous 1.0.0
if verify current previous 1.0.1; then echo 'Wrong signature accepted' >&2; exit 1; fi
sudo apt-get -qq -o Acquire::Languages=none update
sudo env DEBIAN_FRONTEND=noninteractive apt-get -qq install --no-install-recommends mysql-server redis-server
sudo systemctl disable --now redis-server.service
sudo systemctl start mysql.service
mysql_local() { sudo mysql --protocol=socket --batch --skip-column-names --user=root "$@"; }
test "$(mysql_local -e "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME NOT IN ('information_schema','mysql','performance_schema','sys');")" = 0
# Root must verify against a root-owned trust anchor; SCP copied the test key
# under the SSH user for the standalone non-root signature controls above.
sudo install -o root -g root -m 0644 public.pem /root/union-test-public.pem
(
  umask 077
  printf '%s\n' 'ALLOWED_ORIGINS=https://portal.example.test' 'LINE_PUBLIC_BASE_URL=https://line.example.test' \
    'LINE_LOGIN_CHANNEL_ID=1000000000' 'LINE_CHANNEL_SECRET=isolated-line-secret-no-log' > operator.env
)
printf '\n\n\n\n\n' | ./linux/install.sh --wizard --plan-config --config operator.env > config-plan.log
grep -Fq 'LINE_CHANNEL_SECRET=***（已設定）' config-plan.log
if grep -Fq 'isolated-line-secret-no-log' config-plan.log; then echo 'Configuration plan leaked a synthetic secret' >&2; exit 1; fi
[[ ! -e /etc/union && ! -e /opt/union ]]
# Configure the full wizard for real on Ubuntu, with an isolated write prefix.
mkdir -m 700 full-preview credentials
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out credentials/synthetic-rsa.key 2>/dev/null
python3 -c 'import json, pathlib; print(json.dumps({"type":"service_account","token_uri":"https://oauth2.googleapis.com/token","client_email":"synthetic@example.test","private_key_id":"test-only","private_key":pathlib.Path("credentials/synthetic-rsa.key").read_text()}))' > credentials/write-sa.json
sudo chown root:root credentials/write-sa.json operator.env full-preview
sudo chmod 0600 credentials/write-sa.json
printf '%s\n' 'synthetic-update-credential-not-for-use' | sudo install -o root -g root -m 0600 /dev/stdin /root/union-test-download.key
{
  printf '\n\ny\nunion-wizard-fixture\nunion-private-folder\n1\n%s\ny\n03:45\n' "$PWD/credentials/write-sa.json"
  printf 'y\nhttps://updates.example.test\nstable\n%s\n%s\n01:15\ny\nINSTALL union_db\n' \
    '/root/union-test-public.pem' '/root/union-test-download.key'
} | sudo ./linux/install.sh --wizard --prepare-only --root full-preview --config operator.env > full-preview.log
sudo python3 - <<'PYTHON'
from pathlib import Path
import json
import stat

root = Path("full-preview")
etc = root / "etc/union"
assert json.loads((etc / "backup-remote.json").read_text()) == {
    "provider": "gdrive", "drive_id": "union-wizard-fixture", "folder_id": "union-private-folder",
}
updater = json.loads((etc / "updater.conf").read_text())
assert updater["mode"] == "notify"
assert updater["download_key_file"] == "/etc/union/secrets/update-download.key"
copied = root / updater["download_key_file"].lstrip("/")
assert copied.read_bytes() == Path("/root/union-test-download.key").read_bytes()
assert copied.stat().st_uid == 0 and stat.S_IMODE(copied.stat().st_mode) == 0o600
assert copied.read_text().strip() not in Path("full-preview.log").read_text()
assert len(bytes.fromhex((etc / "secrets/backup.key").read_text())) == 32
for name in ("union.env", "backup-remote.json", "updater.conf", "secrets/backup.key", "secrets/gdrive-backup-sa.json"):
    assert stat.S_IMODE((etc / name).stat().st_mode) == 0o600
systemd = root / "etc/systemd/system"
assert "03:45:00 Asia/Taipei" in (systemd / "union-backup.timer.d/10-schedule.conf").read_text()
assert "01:15:00 Asia/Taipei" in (systemd / "union-updater.timer.d/10-schedule.conf").read_text()
assert not list(systemd.glob("*.wants"))
assert not (etc / "cloudflared.yml").exists()
assert "isolated-line-secret-no-log" not in Path("full-preview.log").read_text()
PYTHON
[[ ! -e /etc/union && ! -e /opt/union ]]
wizard() {
  printf '\n\n\n\n\nINSTALL union_db\n' | sudo ./linux/install.sh --wizard --apply --config operator.env --release current --previous-release previous \
    --public-key /root/union-test-public.pem
}
# Empty ports isolate the existing-database admission check from the
# separate occupied-port refusal after a successful install.
mysql_local -e 'CREATE DATABASE lu_test_ubuntu_existing; CREATE TABLE lu_test_ubuntu_existing.sentinel (id INT PRIMARY KEY); INSERT INTO lu_test_ubuntu_existing.sentinel VALUES (41);'
if sudo ./linux/install.sh --check-host > host-existing.log 2>&1; then
  echo 'Host check admitted an existing MySQL database' >&2; exit 1
fi
grep -F '不接管、不重新初始化' host-existing.log
test "$(mysql_local -e 'SELECT id FROM lu_test_ubuntu_existing.sentinel;')" = 41
[[ ! -e /etc/union && ! -e /opt/union ]]
if wizard > preexisting.log 2>&1; then echo 'Existing MySQL database was admitted' >&2; exit 1; fi
grep -F '不接管、不重新初始化' preexisting.log
test "$(mysql_local -e 'SELECT id FROM lu_test_ubuntu_existing.sentinel;')" = 41
[[ ! -e /etc/union && ! -e /opt/union ]]
mysql_local -e 'DROP DATABASE lu_test_ubuntu_existing;'
sudo ./linux/install.sh --check-host | grep -F '主機前置檢查通過'
[[ ! -e /etc/union && ! -e /opt/union ]]
test "$(mysql_local -e "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME NOT IN ('information_schema','mysql','performance_schema','sys');")" = 0
package_redis_directory=$(sudo stat -c '%U:%G %a' /etc/redis)
package_redis_config=$(sudo sha256sum /etc/redis/redis.conf)
printf 'Native Redis package configuration directory: %s\n' "$package_redis_directory"
if ! wizard; then
  sudo systemctl show -p Id -p ActiveState -p SubState -p Result -p ExecMainStatus \
    mysql.service redis-server@main.service redis-server@registration.service \
    union-app.service union-worker.service union-reg-verifier.service union-reg-intake.service
  sudo python3 - <<'DIAGNOSTICS'
from pathlib import Path
import re
import subprocess

units = [
    "union-app.service", "union-worker.service", "union-reg-intake.service",
    "union-reg-verifier.service", "redis-server@main.service", "redis-server@registration.service",
]
secrets = Path("/etc/union/secrets")
values = [path.read_text().strip() for path in secrets.glob("*") if path.is_file()]
for unit in units:
    output = subprocess.run(
        ["journalctl", "--no-pager", "-b", "-u", unit, "-n", "45", "-o", "cat"],
        check=False, capture_output=True, text=True, timeout=5,
    ).stdout
    for value in values:
        if value:
            output = output.replace(value, "<redacted>")
    output = re.sub(r"(?i)(password|secret|token|authorization)\s*[=:]\s*\S+", r"\1=<redacted>", output)
    print(f"Service diagnostics: {unit}\n{output}", flush=True)
DIAGNOSTICS
  exit 1
fi
test "$(sudo stat -c '%U:%G %a' /etc/redis)" = "$package_redis_directory"
test "$(sudo sha256sum /etc/redis/redis.conf)" = "$package_redis_config"
printf 'Preserved Ubuntu Redis package directory permissions and redis.conf.\n'
sudo systemctl is-enabled --quiet union-ops-helper.socket
sudo systemctl is-active --quiet union-ops-helper.socket
test "$(sudo stat -c '%U:%G %a' /var/lib/union/ops-status)" = "root:union-app 750"
test "$(sudo stat -c '%U:%G %a' /var/lib/union/ops-status/backup-status.json)" = "root:union-app 640"
test "$(sudo stat -c '%U:%G %a' /var/lib/union/ops-private)" = "root:root 700"
sudo -u union-app python3 - <<'PYOPS'
import json
import os
import socket

from pathlib import Path

root = Path("/var/lib/union/ops-status")
backup = json.loads((root / "backup-status.json").read_text())
updater = json.loads((root / "updater-status.json").read_text())
assert backup["enabled"] is False and updater["enabled"] is False
assert not os.access(root / "backup-status.json", os.W_OK)
assert not os.access("/var/lib/union/ops-private", os.R_OK)
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(12)
    client.connect("/run/union-ops/helper.sock")
    client.sendall(b'{"action":"not-an-allowed-action","payload":{}}\n')
    client.shutdown(socket.SHUT_WR)
    with client.makefile("rb") as response:
        assert json.loads(response.readline()) == {"ok": False, "error": "invalid_request"}
print("Actual Ubuntu app identity read only maintenance snapshots; fixed local systemd helper rejected unknown action.")
PYOPS
/opt/union/current/runtime/bin/python3 -V
test "$(readlink /opt/union/current)" = releases/v1.0.1
test "$(readlink /opt/union/previous)" = releases/v1.0.0
cat > verify-runtime <<'PROBE'
#!/usr/bin/env bash
set -euo pipefail
for unit in mysql.service redis-server@main.service redis-server@registration.service union-app.service union-worker.service union-reg-verifier.service union-reg-intake.service; do
  sudo systemctl is-enabled --quiet "$unit"
  sudo systemctl is-active --quiet "$unit"
done
test "$(sudo systemctl show union-worker.service -p NRestarts --value)" = 0
sudo python3 - <<'PY'
import sys
sys.path.insert(0, '/opt/union/current/deploy/linux')
import install
install.probe_core()
PY
test "$(readlink /opt/union/current)" = releases/v1.0.1
test "$(readlink /opt/union/previous)" = releases/v1.0.0
PROBE
bash verify-runtime
# Exercise the installed opt-in hook on a real systemd/MySQL VM. This is a
# current-schema no-op, not an artificial DDL against the running app.
sudo bash -s <<'SCHEMA_MIGRATE_ACCEPTANCE'
set -euo pipefail
hook=/usr/local/libexec/union-hooks/schema-migrate
release="$(readlink -f /opt/union/current)"
test "$(stat -c '%U:%G %a' "$hook")" = 'root:root 755'
python3 - <<'PYTHON'
import json
from pathlib import Path
config = Path("/etc/union/updater.conf")
# The actual fresh install wizard declines updater configuration entirely.
# No config is also the opt-out contract; if there is a config, it must not
# include the newly available migration hook.
assert not config.exists() or "schema_migrate" not in json.loads(config.read_text())
PYTHON
test ! -e /etc/union/migration.env
test ! -L /etc/union/migration.env
trap 'rm -f /etc/union/migration.env' EXIT
run_hook() {
  UNION_OLD_RELEASE="$release" UNION_CANDIDATE_RELEASE="$release" "$hook"
}
# Existing app credentials can read an already-current schema without DDL.
run_hook | python3 -c 'import json,sys; r=json.load(sys.stdin); assert r["status"]=="noop" and r["schema"]=="current"'
# An existing, invalid dedicated credential must fail closed, not silently fall back.
install -o root -g root -m 0644 /etc/union/union.env /etc/union/migration.env
if run_hook >/dev/null 2>&1; then
  echo "schema-migrate accepted an unsafe migration.env" >&2
  exit 1
fi
chmod 0600 /etc/union/migration.env
run_hook | python3 -c 'import json,sys; r=json.load(sys.stdin); assert r["status"]=="noop" and r["schema"]=="current"'
UNION_OLD_RELEASE="$release" UNION_CANDIDATE_RELEASE="$release" /usr/local/libexec/union-hooks/schema-gate | \
  python3 -c 'import json,sys; assert json.load(sys.stdin)["status"]=="passed"'
echo 'Native optional schema-migrate no-op, credential policy and read-only final schema gate passed.'
SCHEMA_MIGRATE_ACCEPTANCE
sudo bash ubuntu_remote_backup_acceptance.sh
bash verify-runtime
sudo bash ubuntu_tunnel_acceptance.sh before-reboot
cat > read-installed-state <<'STATE'
#!/usr/bin/env bash
set -euo pipefail
{
  sudo mysql --protocol=socket --batch --skip-column-names --user=root \
    -e "SELECT @@server_uuid; SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA='union_db'; SHOW GRANTS FOR 'union_app'@'127.0.0.1';"
  sudo sh -c 'sha256sum /etc/union/union.env /etc/union/secrets/*'
  readlink /opt/union/current /opt/union/previous
} | sha256sum
STATE
# Compare every canonical constraint tuple from the original join against the
# exact optimized statement shipped in the current package.
sudo /opt/union/current/runtime/bin/python3 - <<'PYMYSQL'
import ast
from pathlib import Path
from time import monotonic
import sys

root = Path("/opt/union/current")
sys.path.insert(0, str(root / "vendor"))
import pymysql

tree = ast.parse((root / "scripts/migrate_preserved_database_additive_schema.py").read_text())
snapshot = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_schema_snapshot")
assignment = next(
    node for node in ast.walk(snapshot)
    if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "constraints" for target in node.targets)
)
optimized = ast.literal_eval(assignment.value.args[0])
legacy = (
    "SELECT tc.table_name,tc.constraint_name,tc.constraint_type,tc.enforced,cc.check_clause "
    "FROM information_schema.table_constraints tc LEFT JOIN information_schema.check_constraints cc "
    "ON cc.constraint_schema=tc.constraint_schema AND cc.constraint_name=tc.constraint_name "
    "WHERE tc.constraint_schema=%s ORDER BY tc.table_name,tc.constraint_name"
)
def rows(statement, args, timeout):
    started = monotonic()
    with pymysql.connect(user="root", unix_socket="/run/mysqld/mysqld.sock", read_timeout=timeout) as conn:
        with conn.cursor() as cursor:
            cursor.execute(statement, args)
            result = cursor.fetchall()
    print(f"CHECK metadata: {len(result)} rows in {monotonic() - started:.2f}s (read limit {timeout}s)", flush=True)
    return result

new = rows(optimized, ("union_db", "union_db"), 30)
old = rows(legacy, ("union_db",), 120)
assert old == new and new, "CHECK snapshot changed"
assert any(row[4] for row in new), "no CHECK clauses compared"
PYMYSQL
bash read-installed-state > before
if wizard > rerun.log 2>&1; then echo 'Non-empty reinstall unexpectedly succeeded' >&2; exit 1; fi
grep -E '不接管、不重新初始化|不接管既有服務|已有 union.env，不覆寫設定' rerun.log
bash read-installed-state > after
cmp before after
GUEST
ssh "${options[@]}" -p 22133 -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:18000:127.0.0.1:8000 ubuntu@127.0.0.1 &
tunnel_pid=$!
verify_browser() {
  curl -fsS --retry 12 --retry-connrefused --retry-delay 1 http://127.0.0.1:18000/health >/dev/null
  curl -fsS http://127.0.0.1:18000/api/v1/admin/setup | python3 -c 'import json, sys; assert json.load(sys.stdin) == {"required": True}'
  google-chrome --headless --no-sandbox --no-first-run --disable-dev-shm-usage \
    --user-data-dir="$(mktemp -d "$vm/chrome.XXXXXX")" --virtual-time-budget=12000 --dump-dom \
    http://127.0.0.1:18000/admin/ > "$vm/admin.html" 2>"$vm/chrome.log"
  if ! grep -q 'id="setup-username"' "$vm/admin.html" || ! grep -q '建立最高管理員</button>' "$vm/admin.html"; then
    echo 'Admin screen did not render the first-admin form' >&2
    return 1
  fi
}
verify_browser
kill "$tunnel_pid"
wait "$tunnel_pid" 2>/dev/null || true
tunnel_pid=
before="$(guest cat /proc/sys/kernel/random/boot_id)"
guest sudo systemctl reboot || true
wait_boot "$before"
guest 'cd acceptance; for i in {1..90}; do if bash verify-runtime; then bash read-installed-state | cmp before -; exit; fi; sleep 3; done; exit 1'
ssh "${options[@]}" -p 22133 -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:18000:127.0.0.1:8000 ubuntu@127.0.0.1 &
tunnel_pid=$!
verify_browser
guest "cd acceptance; sudo bash ubuntu_tunnel_acceptance.sh after-reboot"
printf 'Native Ubuntu wizard, service readiness, safe rerun, browser, and reboot passed.\n'

# The provider matrix has four intentional writer stop/start cycles. Keep it
# after the existing reboot, separate from the Tunnel unhealthy-worker case,
# so the combined acceptance does not consume a sixth start in the initial
# systemd StartLimitIntervalSec. Keep every check and the real unit limits.
if [[ "${UNION_OFFLINE_MIGRATION:-0}" != "1" ]]; then
guest 'cd acceptance && sudo bash ubuntu_native_snapshot_acceptance.sh && bash verify-runtime' || {
  guest 'sudo systemctl show -p Id -p ActiveState -p SubState -p Result -p NRestarts union-app.service union-worker.service union-backup.service'
  exit 1
}
fi

source tests/deployment/ubuntu_restore_acceptance.sh
