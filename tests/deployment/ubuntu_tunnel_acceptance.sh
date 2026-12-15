#!/bin/bash
# Only called by the clean, disposable Ubuntu native installer acceptance.
set -euo pipefail
unit=union-cloudflared.service
backup=/run/union-ci-synthetic-tunnel.json
connector=/usr/bin/cloudflared
confirm='ENABLE TUNNEL line.example.test'
ctl() { /usr/local/bin/unionctl tunnel "$@"; }

active() {
  systemctl is-enabled --quiet "$unit"
  systemctl is-active --quiet "$unit"
  local matched path status
  for _ in {1..30}; do
    if matched="$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' \
        -H 'Host: line.example.test' http://127.0.0.1:19082/api/v1/line/identity/registration/preview)"; then
      break
    fi
    sleep 1
  done
  # GET reaches the actual POST-only registration FastAPI route and is 405,
  # not the fake connector's default 404. No signature or account data used.
  test "$matched" = 405
  for path in /admin/ /health /api/v1/admin/setup /api/v1/line/identity/registration/preview/extra \
              /api/v1/line/identity/registration/preview%2f..%2f..%2fadmin; do
    status="$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' -H 'Host: line.example.test' "http://127.0.0.1:19082$path")"
    test "$status" = 404
  done
  test "$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' \
    -H 'Host: elsewhere.example.test' http://127.0.0.1:19082/api/v1/line/identity/registration/preview)" = 404
}

if [[ "$1" == after-reboot ]]; then
  active
  ctl disable
  if systemctl is-enabled --quiet "$unit"; then exit 1; fi
  if systemctl is-active --quiet "$unit"; then exit 1; fi
  if curl --silent --max-time 2 http://127.0.0.1:19082/; then exit 1; fi
  curl -fsS http://127.0.0.1:8000/admin/ >/dev/null
  rm -f "$backup" "$connector"
  echo 'Tunnel fake provider reconnect after Ubuntu reboot and local detach passed.'
  exit 0
fi
[[ "$1" == before-reboot && "$(hostname)" == union-ci && ! -e "$connector" ]]
if systemctl is-active --quiet "$unit"; then exit 1; fi
test ! -e /etc/union/cloudflared.yml
test "$(stat -c '%a:%u' /etc/union/union.env)" = 600:0
grep -Fxq 'ALLOWED_ORIGINS=https://portal.example.test' /etc/union/union.env
grep -Fxq 'LINE_LOGIN_CHANNEL_ID=1000000000' /etc/union/registration.env
grep -Fxq 'LINE_CHANNEL_SECRET=isolated-line-secret-no-log' /etc/union/union.env
ctl plan > tunnel-plan.log
grep -Fq 'hostname: line.example.test' tunnel-plan.log
grep -Fq 'path: ^/api/v1/line/identity/registration/status$' tunnel-plan.log
if grep -Fq 'isolated-line-secret-no-log' tunnel-plan.log; then exit 1; fi
umask 077
python3 - <<'PY'
import base64, json
from pathlib import Path
Path('/run/union-ci-synthetic-tunnel.json').write_text(json.dumps({
    'AccountTag': '1' * 32, 'TunnelID': 'ca0f09ba-3b2f-4d23-8ee9-19dc861ad081',
    'TunnelSecret': base64.b64encode(b'X' * 32).decode(),
}))
PY
cat > "$connector" <<'PY'
#!/usr/bin/python3
"""Fake Cloudflare connector: no provider network, only loopback forwarding."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import http.client
import json
from pathlib import Path
import re
import sys

args = sys.argv[1:]
assert args[:2] == ["tunnel", "--config"]
config = Path(args[2]).read_text()
assert config.endswith("  - service: http_status:404\n")
rules = re.findall(r'  - hostname: (\S+)\n    path: (\S+)\n    service: http://127\.0\.0\.1:8080\n', config)
assert len(rules) == 4 == config.count("hostname:")
if args[3:] == ["ingress", "validate"]:
    sys.exit()
assert args[3:] == ["--no-autoupdate", "run"]
credential_path = re.search(r'^credentials-file: (.+)$', config, re.M).group(1)
credentials = json.loads(Path(credential_path).read_text())
assert credentials['TunnelID'] in config

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if not any(self.headers.get("Host") == host and re.fullmatch(rule, self.path) for host, rule in rules):
            self.send_error(404)
            return
        conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=2)
        try:
            conn.request("GET", self.path)
            response = conn.getresponse()
            self.send_response(response.status)
            self.end_headers()
            self.wfile.write(response.read())
        finally:
            conn.close()

HTTPServer(("127.0.0.1", 19082), Handler).serve_forever()
PY
chmod 755 "$connector"
if ctl enable --credentials "$backup"; then echo 'Unconfirmed Tunnel was enabled' >&2; exit 1; fi
test ! -e /etc/union/cloudflared.yml
systemctl stop union-worker.service
if ctl enable --credentials "$backup" --confirm "$confirm"; then echo 'Unhealthy Tunnel was enabled' >&2; exit 1; fi
test ! -e /etc/union/cloudflared.yml
if systemctl is-active --quiet "$unit"; then exit 1; fi
systemctl start union-worker.service
ctl enable --credentials "$backup" --confirm "$confirm"
test "$(stat -c '%a:%u' /etc/union/cloudflared.yml)" = 600:0
test "$(stat -c '%a:%u' /etc/union/secrets/cloudflared-tunnel.json)" = 600:0
active
echo 'Tunnel not-enabled-by-default, confirmed activation, private fallbacks, and unhealthy denial passed.'
