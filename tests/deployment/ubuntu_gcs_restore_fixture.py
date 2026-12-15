"""Test-only HTTPS OAuth/media provider on a disposable Ubuntu VM."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import shutil
import ssl
import sys
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(sys.argv[1])
ARCHIVE = Path(sys.argv[2])
BUCKET = "disposable-restore"
OBJECT = "acceptance/" + ARCHIVE.name
GENERATION = "314159"
TOKEN = "fixture-short-lived-read-token"
DRIVE_ID = "restore_fixture_drive"
FOLDER_ID = "restore_fixture_folder"
FILE_ID = "restore_fixture_backup_file"


def write_inputs():
    with ARCHIVE.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        md5 = hashlib.file_digest(stream, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()
    receipt = {"status": "verified_upload", "bucket": BUCKET, "object": OBJECT,
               "generation": GENERATION, "bytes": ARCHIVE.stat().st_size, "local_sha256": digest}
    drive_receipt = {"status": "verified_upload", "provider": "gdrive", "drive_id": DRIVE_ID,
                     "folder_id": FOLDER_ID, "file_id": FILE_ID, "archive": ARCHIVE.name, "bytes": ARCHIVE.stat().st_size,
                     "md5_hex": md5, "local_sha256": digest}
    for name, content in {
        "remote.json": {"bucket": BUCKET, "prefix": "acceptance"},
        "receipt.json": receipt,
        "wrong-generation.json": {**receipt, "generation": "271828"},
        "wrong-digest.json": {**receipt, "local_sha256": "0" * 64},
        "drive-remote.json": {"provider": "gdrive", "drive_id": DRIVE_ID, "folder_id": FOLDER_ID},
        "drive-receipt.json": drive_receipt,
        "drive-wrong-file.json": {**drive_receipt, "file_id": "wrong_fixture_file"},
        "drive-wrong-digest.json": {**drive_receipt, "local_sha256": "0" * 64},
        "read-sa.json": {"type": "service_account", "client_email": "restore@example.iam.gserviceaccount.com",
                         "private_key_id": "disposable_fixture", "token_uri": "https://oauth2.googleapis.com/token",
                         "private_key": (ROOT / "fixture-sa.pem").read_text()},
    }.items():
        path = ROOT / name
        path.write_text(json.dumps(content))
        path.chmod(0o600)
    read_token = ROOT / "drive-read-token"
    read_token.write_text(TOKEN + "\n")
    read_token.chmod(0o600)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_json(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.headers["Host"] != "oauth2.googleapis.com" or self.path != "/token":
            self.send_json(404, {})
            return
        try:
            form = parse_qs(self.rfile.read(min(16384, int(self.headers["Content-Length"]))).decode())
            assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
            segment = form["assertion"][0].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
            assert claims["aud"] == "https://oauth2.googleapis.com/token"
            assert claims["scope"] == "https://www.googleapis.com/auth/devstorage.read_only"
        except (AssertionError, IndexError, KeyError, ValueError):
            self.send_json(400, {})
            return
        self.send_json(200, {"token_type": "Bearer", "access_token": TOKEN, "expires_in": 300})

    def do_GET(self):
        url = urlsplit(self.path)
        host = self.headers["Host"]
        if host == "www.googleapis.com" and url.path == f"/drive/v3/files/{FILE_ID}":
            query = {"alt": ["media"], "supportsAllDrives": ["true"]}
        elif host == "storage.googleapis.com" and unquote(url.path) == f"/storage/v1/b/{BUCKET}/o/{OBJECT}":
            query = {"alt": ["media"], "ifGenerationMatch": [GENERATION], "generation": [GENERATION]}
        else:
            self.send_json(404, {})
            return
        if self.headers["Authorization"] != "Bearer " + TOKEN:
            self.send_json(403, {})
            return
        if parse_qs(url.query) != query:
            self.send_json(412, {})
            return
        self.send_response(200)
        self.send_header("Content-Length", str(ARCHIVE.stat().st_size))
        self.end_headers()
        with ARCHIVE.open("rb") as stream:
            shutil.copyfileobj(stream, self.wfile)


if sys.argv[3] == "prepare":
    write_inputs()
else:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(ROOT / "fixture.crt", ROOT / "fixture-tls.pem")
    with HTTPServer(("127.0.0.1", 443), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        (ROOT / "ready").touch()
        server.serve_forever()
