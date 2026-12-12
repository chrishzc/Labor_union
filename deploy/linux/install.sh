#!/bin/sh
# Ubuntu native installer. The distro's Python runs only the provisioning CLI.
set -eu
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$here/install.py" "$@"
