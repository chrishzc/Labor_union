"""Fresh recovery accepts only exact, separately held original credentials."""

from argparse import Namespace
import base64
import hashlib
from pathlib import Path
import runpy

import pytest


NATIVE = runpy.run_path(str(Path(__file__).resolve().parents[4] / "deploy/linux/native_restore.py"))


@pytest.fixture
def inputs(tmp_path):
    totp = tmp_path / "totp"
    hmac = tmp_path / "hmac"
    for path, prefix in ((totp, b"T"), (hmac, b"H")):
        path.write_bytes(base64.urlsafe_b64encode(prefix * 32).rstrip(b"="))
        path.chmod(0o600)
    return Namespace(totp_key_file=totp, receipt_hmac_key_file=hmac,
                     receipt_hmac_sha256=hashlib.sha256(hmac.read_bytes()).hexdigest())


def test_original_native_keys_are_preserved_not_generated(inputs):
    assert NATIVE["keys_for"](inputs) == {
        "totp-key": inputs.totp_key_file.read_text(),
        "account-receipt-hmac-key": inputs.receipt_hmac_key_file.read_text(),
    }


@pytest.mark.parametrize("failure", ["wrong-fingerprint", "insecure-mode", "symbolic-link", "invalid-format"])
def test_restore_stops_when_original_key_identity_cannot_be_proven(inputs, failure):
    if failure == "wrong-fingerprint":
        inputs.receipt_hmac_sha256 = "0" * 64
    elif failure == "insecure-mode":
        inputs.totp_key_file.chmod(0o644)
    elif failure == "symbolic-link":
        link = inputs.totp_key_file.with_name("link")
        link.symlink_to(inputs.totp_key_file)
        inputs.totp_key_file = link
    else:
        inputs.totp_key_file.write_text("invalid")
    with pytest.raises(NATIVE["RestoreBlocked"]):
        NATIVE["keys_for"](inputs)


def test_original_password_file_is_private_and_never_rewritten(tmp_path):
    password = tmp_path / "root-password"
    password.write_text("fixture password\n")
    password.chmod(0o600)
    assert NATIVE["root_password"](password) == "fixture password"
    assert password.read_text() == "fixture password\n"
    password.chmod(0o644)
    with pytest.raises(NATIVE["RestoreBlocked"]):
        NATIVE["root_password"](password)
