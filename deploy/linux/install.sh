#!/bin/sh
# Ubuntu native installer. The distro's Python runs only the provisioning CLI.
set -eu
if ! command -v python3 >/dev/null 2>&1; then
    printf '%s\n' '安裝前置檢查：缺少系統 python3。請先從可信的 Ubuntu 套件庫安裝 python3，再重跑；未執行安裝。' >&2
    exit 1
fi
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec python3 -B "$here/install.py" "$@"
