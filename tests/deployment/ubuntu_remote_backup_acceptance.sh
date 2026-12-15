#!/usr/bin/env bash
# Run as root inside the disposable Ubuntu guest, after the signed bundle is installed.
set -euo pipefail
[[ $EUID == 0 && "$(cat /var/lib/cloud/data/instance-id)" == union-ci ]]
. /etc/os-release
[[ "$ID:$VERSION_ID" == ubuntu:24.04 ]]
umask 077
work=$(mktemp -d /tmp/union-gcs-acceptance.XXXXXX)
ns="union-gcs-ci-$$"
server=
ns_created=0
hosts_created=0
netns_dir_created=0
cleanup() {
  if [[ -n "$server" ]]; then kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true; fi
  if [[ "$ns_created" == 1 ]]; then ip netns del "$ns"; fi
  if [[ "$hosts_created" == 1 ]]; then rm -f "/etc/netns/$ns/hosts"; rmdir "/etc/netns/$ns"; fi
  if [[ "$netns_dir_created" == 1 ]]; then rmdir /etc/netns 2>/dev/null || true; fi
  rm -rf -- "$work"
}
trap cleanup EXIT

# No veth, egress interface or routes: even a test misconfiguration cannot
# reach the real provider. /etc/hosts and TLS trust are private to this check.
ip netns add "$ns"
ns_created=1
if [[ ! -d /etc/netns ]]; then
  mkdir -m 755 /etc/netns
  netns_dir_created=1
fi
mkdir -m 700 "/etc/netns/$ns"
hosts_created=1
printf '127.0.0.1 localhost storage.googleapis.com\n' > "/etc/netns/$ns/hosts"
ip -n "$ns" link set lo up
test -z "$(ip -n "$ns" route show default)"
openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 1 -batch \
  -subj '/CN=storage.googleapis.com' -addext 'subjectAltName=DNS:storage.googleapis.com' \
  -keyout "$work/tls.key" -out "$work/tls.pem" >/dev/null 2>&1

driver=/opt/union/current/runtime/bin/python3
export PYTHONPATH=/opt/union/current:/opt/union/current/vendor
"$driver" - "$work" <<'PY'
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

work = Path(sys.argv[1])
for name in ("receive", "rejected"):
    (work / name).mkdir(mode=0o700)
password = b"synthetic-isolated-passphrase-32-bytes"
(work / "key").write_bytes(password)
(work / "token").write_text("fixture-read-token")
(work / "remote.json").write_text('{"bucket":"fixture-backups","prefix":"fixture"}')
files = {
    "mysql.zip": b"synthetic contents; not an importable database",
    "registration.rdb": b"synthetic contents; not a Redis import",
}
manifest = {
    "format": "union-linux-backup/v1",
    "source_database": "lu_test_source",
    "files": {n: {"bytes": len(b), "sha256": hashlib.sha256(b).hexdigest()} for n, b in files.items()},
}
files["manifest.json"] = json.dumps(manifest).encode()
compressed = io.BytesIO()
with tarfile.open(fileobj=compressed, mode="w:gz") as archive:
    for name, data in files.items():
        item = tarfile.TarInfo(name)
        item.size = len(data)
        archive.addfile(item, io.BytesIO(data))
salt = bytes(range(16))
nonce = bytes(range(12))
header = b"UNION-BACKUP-v1\n" + salt + nonce
key = hashlib.scrypt(password, salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)
payload = header + AESGCM(key).encrypt(nonce, compressed.getvalue(), header)
(work / "payload").write_bytes(payload)
receipt = {
    "status": "verified_upload", "bucket": "fixture-backups",
    "object": "fixture/union-20261215T023000Z-000000000001.backup", "generation": "51",
    "bytes": len(payload), "local_sha256": hashlib.sha256(payload).hexdigest(),
}
(work / "receipt.json").write_text(json.dumps(receipt))
(work / "wrong-sha.json").write_text(json.dumps({**receipt, "local_sha256": "0" * 64}))
PY

netns=(ip netns exec "$ns")
"${netns[@]}" "$driver" - "$work" <<'PY' &
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import ssl
import sys
from urllib.parse import parse_qs, urlsplit

work = Path(sys.argv[1])
data = (work / "payload").read_bytes()


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        p = urlsplit(self.path)
        if (p.path != "/storage/v1/b/fixture-backups/o/fixture%2Funion-20261215T023000Z-000000000001.backup"
                or parse_qs(p.query) != {"alt": ["media"], "generation": ["51"], "ifGenerationMatch": ["51"]}
                or self.headers.get("Authorization") != "Bearer fixture-read-token"):
            self.send_error(400)
            return
        with (work / "requests").open("a") as hits:
            hits.write("verified request\n")
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(work / "tls.pem", work / "tls.key")
httpd = HTTPServer(("127.0.0.1", 443), Fixture)
httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
(work / "ready").touch()
httpd.serve_forever()
PY
server=$!
for _ in {1..30}; do
  [[ ! -e "$work/ready" ]] || break
  kill -0 "$server"
  sleep 0.1
done
test -e "$work/ready"

fetch() {
  "${netns[@]}" env SSL_CERT_FILE="$work/tls.pem" /usr/local/bin/unionctl backup fetch "$1" \
    --remote-config "$work/remote.json" --token-file "$work/token" --key-file "$work/key" --root "$2"
}
archive=union-20261215T023000Z-000000000001.backup
fetch "$work/receipt.json" "$work/receive" | python3 -c \
  'import json,sys; v=json.load(sys.stdin); assert v["status"]=="verified_download" and v["restored"] is False'
cmp "$work/payload" "$work/receive/$archive"
test "$(stat -c %a "$work/receive/$archive")" = 600
if fetch "$work/wrong-sha.json" "$work/rejected" >"$work/wrong.log" 2>&1; then exit 1; fi
grep -F 'checksum differs' "$work/wrong.log"
test -z "$(ls -A "$work/rejected")"
if fetch "$work/receipt.json" "$work/receive" >"$work/existing.log" 2>&1; then exit 1; fi
grep -F 'never overwritten' "$work/existing.log"
cmp "$work/payload" "$work/receive/$archive"
test "$(wc -l < "$work/requests")" -eq 2
echo 'Native Ubuntu remote backup fetch: verified bytes, bad checksum refused, existing archive preserved.'
