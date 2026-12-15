"""Assemble a tracked, relocatable Linux application package and sign its manifest."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit


BUILTIN_LINE_QA = "document/line/AI客服QA題庫.jsonl"
TRACKED_ROOTS = (
    "api", "config", "db", "deploy/linux", "deploy/registration", "deployment",
    "domains", "infrastructure", "line", "scripts", "shared_kernel", "subsystems",
    "pyproject.toml", "requirements.txt", BUILTIN_LINE_QA,
)
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
SECRET_SUFFIXES = {".key", ".p12", ".pfx", ".tfstate"}
MANDATORY = ("VERSION", "api/main.py", "runtime/bin/python3", "ui_react/dist/index.html", BUILTIN_LINE_QA)


def allowed_path(name: str, *, vendor: bool = False) -> bool:
    path = PurePosixPath(name)
    return (
        bool(path.parts)
        and not path.is_absolute()
        and not any(
            part == ".." or part.lower().startswith((".env", ".git")) or part in {
                "node_modules", "__pycache__", "secrets", "credentials", "backups",
            }
            for part in path.parts
        )
        and (vendor or path.suffix not in SECRET_SUFFIXES)
    )


def track_source(repo: Path, dest: Path) -> None:
    files = subprocess.check_output(
        ["git", "-C", str(repo), "ls-files", "-z", "--", *TRACKED_ROOTS]
    ).decode("utf-8").split("\x00")
    for name in filter(None, files):
        if not allowed_path(name):
            continue
        src = repo / name
        if not src.is_file() or src.is_symlink() or not src.resolve().is_relative_to(repo):
            raise ValueError(f"tracked runtime path is not a safe regular file: {name}")
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
        target.chmod(0o755 if src.stat().st_mode & stat.S_IXUSR else 0o644)


def copy_verified_tree(source: Path, target: Path, *, vendor: bool = False) -> None:
    """Materialize contained symlinks, never follow one to a host path."""
    origin = source.resolve(strict=True)
    if not origin.is_dir() or source.is_symlink():
        raise ValueError("payload source must be an ordinary directory")

    def visit(src: Path, dst: Path, ancestors: frozenset[Path]) -> None:
        actual = src.resolve(strict=True)
        if not actual.is_relative_to(origin) or actual in ancestors:
            raise ValueError("payload contains an external or cyclic link")
        if actual.is_dir():
            dst.mkdir()
            for entry in sorted(actual.iterdir()):
                name = (dst / entry.name).relative_to(target).as_posix()
                if allowed_path(name, vendor=vendor):
                    visit(entry, dst / entry.name, ancestors | {actual})
        elif actual.is_file():
            shutil.copyfile(actual, dst)
            dst.chmod(0o755 if actual.stat().st_mode & stat.S_IXUSR else 0o644)
        else:
            raise ValueError("payload contains a non-regular file")

    target.parent.mkdir(parents=True, exist_ok=True)
    visit(origin, target, frozenset())


def _regular_tar(info: tarfile.TarInfo) -> tarfile.TarInfo:
    if not (info.isfile() or info.isdir()):
        raise ValueError("release contains an unexpected link or special file")
    info.uid = info.gid = info.mtime = 0
    info.uname = info.gname = ""
    info.mode = 0o755 if info.isdir() or info.mode & stat.S_IXUSR else 0o644
    return info


def build_archive(staged: Path, directory: Path, version: str) -> Path:
    for name in MANDATORY:
        if not (staged / name).is_file():
            raise ValueError(f"release is missing {name}")
    if (staged / "runtime/bin/python3").stat().st_mode & stat.S_IXUSR == 0:
        raise ValueError("portable Python is not executable")
    artifact = directory / f"union-v{version}-linux-x64.tar.gz"
    with artifact.open("xb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as stream:
        with tarfile.open(fileobj=stream, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for item in sorted(staged.iterdir()):
                tar.add(item, arcname=item.name, filter=_regular_tar)
    return artifact


def release_url(base: str, archive: str) -> str:
    parsed = urlsplit(base)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("release origin must be HTTPS without credentials, query, or fragment")
    if parsed.path not in ("", "/"):
        raise ValueError("release origin must not contain an additional path")
    return base.rstrip("/") + "/releases/" + archive


def checksum(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--vendor", type=Path, required=True)
    parser.add_argument("--frontend", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="A new output directory")
    parser.add_argument("--version", required=True)
    parser.add_argument("--min-compatible-version", required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--signing-key", type=Path, required=True)
    return parser.parse_args()


def main() -> None:
    args = parse()
    repo = args.repo.resolve(strict=True)
    if not VERSION.fullmatch(args.version) or not VERSION.fullmatch(args.min_compatible_version):
        raise SystemExit("versions must be stable semantic versions such as 1.2.3")
    if tuple(map(int, args.version.split("."))) < tuple(map(int, args.min_compatible_version.split("."))):
        raise SystemExit("minimum compatible version exceeds release version")
    output = args.output.resolve()
    if output.exists():
        raise SystemExit("output directory already exists")
    origin = release_url(args.origin, f"union-v{args.version}-linux-x64.tar.gz")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".union-package-", dir=output.parent) as temporary:
        root = Path(temporary)
        staged, emitted = root / "payload", root / "result"
        staged.mkdir()
        emitted.mkdir()
        track_source(repo, staged)
        copy_verified_tree(args.runtime, staged / "runtime")
        copy_verified_tree(args.vendor, staged / "vendor", vendor=True)
        copy_verified_tree(args.frontend, staged / "ui_react/dist")
        (staged / "VERSION").write_text(args.version + "\n", encoding="ascii")
        artifact = build_archive(staged, emitted, args.version)
        manifest = emitted / "manifest.json"
        manifest.write_text(json.dumps({
            "version": args.version,
            "released_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "min_compatible_version": args.min_compatible_version,
            "artifact_url": origin,
            "sha256": checksum(artifact),
            "notes": "Labor Union Linux " + args.version,
        }, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
        subprocess.run(
            ["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(args.signing_key.resolve(strict=True)),
             "-in", str(manifest), "-out", str(emitted / "manifest.json.sig")],
            check=True,
        )
        emitted.rename(output)
    print(f"Built signed Linux release {args.version}; no upload was performed.")


if __name__ == "__main__":
    main()
