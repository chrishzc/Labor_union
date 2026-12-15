"""Disposable Ubuntu acceptance server. Only synthetic keys and loopback."""
import base64
import hashlib
import json
import re
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

TOKEN_HOST = "oauth2.googleapis.com"
STORAGE_HOST = "storage.googleapis.com"
DRIVE_HOST = "www.googleapis.com"
DRIVE_ID = "snapshot_fixture_drive"
FOLDER_ID = "snapshot_fixture_folder"
FILE_ID = "snapshot_fixture_uploaded_file"
DRIVE_UPLOAD = "/upload/drive/v3/files"
DRIVE_SESSION = DRIVE_UPLOAD + "?uploadType=resumable&upload_id=disposable-fixture"
EMAIL = "upload@union-test.invalid"
KEY_ID = "synthetic-ubuntu-acceptance"
BEARER = "fixture-write-token"
GENERATION = "51"


def create_account(work):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (work / "sa.json").write_text(json.dumps({
        "type": "service_account",
        "client_email": EMAIL,
        "private_key_id": KEY_ID,
        "private_key": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        "token_uri": f"https://{TOKEN_HOST}/token",
    }))
    (work / "sa.json").chmod(0o600)
    (work / "assertion.pub").write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ))


def decode(value):
    return base64.urlsafe_b64decode(value + b"=" * (-len(value) % 4))


def serve(work, address=("127.0.0.1", 443)):
    key = serialization.load_pem_public_key((work / "assertion.pub").read_bytes())

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            try:
                status, payload = self.dispatch()
            except Exception:
                # Never dump authorization, request contents, or exception details.
                (work / "invalid-request").touch()
                status, payload = 400, {"error": "invalid synthetic request"}
            if status is not None:
                self.reply(status, payload)

        def do_PUT(self):
            try:
                assert self.headers["Host"] == DRIVE_HOST and self.path == DRIVE_SESSION
                assert self.headers["Authorization"] == f"Bearer {BEARER}"
                assert self.headers["Content-Type"] == "application/octet-stream"
                request = json.loads((work / "drive-session.json").read_text())
                remaining = int(self.headers["Content-Length"])
                assert remaining == request["length"]
                md5, digest = hashlib.md5(usedforsecurity=False), hashlib.sha256()
                while remaining:
                    chunk = self.rfile.read(min(65536, remaining))
                    assert chunk
                    md5.update(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                metadata = {"id": FILE_ID, "name": request["name"], "driveId": DRIVE_ID,
                            "parents": [FOLDER_ID], "size": str(request["length"]), "md5Checksum": md5.hexdigest()}
                with (work / "drive-received.json").open("x") as target:
                    json.dump({**metadata, "sha256": digest.hexdigest()}, target)
                self.record("drive-verified")
                self.reply(201, metadata)
            except Exception:
                (work / "invalid-request").touch()
                self.reply(400, {})

        def dispatch(self):
            host = self.headers["Host"]
            parts = urlsplit(self.path)
            length = int(self.headers["Content-Length"])
            assert 0 < length <= 256 * 1024 * 1024
            if host == TOKEN_HOST:
                assert parts.path == "/token" and not parts.query
                assert length <= 16384
                claims_form = parse_qs(self.rfile.read(length).decode(), strict_parsing=True)
                assert set(claims_form) == {"grant_type", "assertion"}
                assert claims_form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
                (jwt,) = claims_form["assertion"]
                header, body, sig = jwt.encode().split(b".")
                key.verify(decode(sig), header + b"." + body, padding.PKCS1v15(), hashes.SHA256())
                assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT", "kid": KEY_ID}
                claims = json.loads(decode(body))
                assert set(claims) == {"iss", "scope", "aud", "iat", "exp"}
                assert claims["iss"] == EMAIL
                drive = (work / "drive-mode").exists()
                assert claims["scope"] == ("https://www.googleapis.com/auth/drive.file" if drive
                                           else "https://www.googleapis.com/auth/devstorage.read_write")
                assert claims["aud"] == f"https://{TOKEN_HOST}/token"
                assert abs(time.time() - claims["iat"]) < 60 and claims["exp"] - claims["iat"] == 300
                self.record("drive-oauth" if drive else "oauth")
                return 200, {"access_token": BEARER, "token_type": "Bearer", "expires_in": 3600}
            if host == DRIVE_HOST:
                assert parts.path == DRIVE_UPLOAD
                assert parse_qs(parts.query, strict_parsing=True) == {"uploadType": ["resumable"],
                    "supportsAllDrives": ["true"], "fields": ["id,name,driveId,parents,size,md5Checksum"]}
                assert self.headers["Authorization"] == f"Bearer {BEARER}"
                assert self.headers["Content-Type"] == "application/json; charset=UTF-8"
                assert self.headers["X-Upload-Content-Type"] == "application/octet-stream"
                assert length <= 1024
                data = json.loads(self.rfile.read(length))
                assert re.fullmatch(r"union-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\.backup", data["name"])
                assert data == {"name": data["name"], "parents": [FOLDER_ID]}
                size = int(self.headers["X-Upload-Content-Length"])
                assert 0 < size <= 256 * 1024 * 1024
                with (work / "drive-session.json").open("x") as session:
                    json.dump({"name": data["name"], "length": size}, session)
                self.record("drive-session")
                self.send_response(200)
                self.send_header("Location", f"https://{DRIVE_HOST}{DRIVE_SESSION}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None, None
            assert host == STORAGE_HOST
            assert parts.path == "/upload/storage/v1/b/fixture-backups/o"
            assert self.headers["Authorization"] == f"Bearer {BEARER}"
            assert self.headers["Content-Type"] == "application/octet-stream"
            query = parse_qs(parts.query, strict_parsing=True)
            (name,) = query.pop("name")
            assert re.fullmatch(r"fixture/union-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\.backup", name)
            assert query == {"uploadType": ["media"], "ifGenerationMatch": ["0"],
                             "fields": ["bucket,name,generation,size,md5Hash"]}
            md5, digest = hashlib.md5(usedforsecurity=False), hashlib.sha256()
            remaining = length
            while remaining:
                data = self.rfile.read(min(65536, remaining))
                assert data
                md5.update(data)
                digest.update(data)
                remaining -= len(data)
            encoded_md5 = base64.b64encode(md5.digest()).decode()
            assert self.headers["X-Goog-Hash"] == f"md5={encoded_md5}"
            metadata = {"bucket": "fixture-backups", "name": name, "generation": GENERATION,
                        "size": str(length), "md5Hash": encoded_md5}
            if (work / "reject-upload").exists():
                self.record("upload-rejected")
                return 412, {}
            # No overwriting even in the fixture.
            with (work / "received.json").open("x") as target:
                json.dump({**metadata, "sha256": digest.hexdigest()}, target)
            self.record("upload-verified")
            return 200, metadata

        def record(self, event):
            with (work / "requests").open("a") as target:
                target.write(event + "\n")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(work / "tls.pem", work / "tls.key")
    server = HTTPServer(address, Fixture)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    (work / "ready").write_text(str(server.server_port))
    server.serve_forever()


if __name__ == "__main__":
    action, path = sys.argv[1:]
    {"create-account": create_account, "serve": serve}[action](Path(path))
