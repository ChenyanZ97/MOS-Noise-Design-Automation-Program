#!/usr/bin/env bash
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec "${MOSNDAP_DEV_PYTHON:-python3.14}" "$here/setup_dev.py" "$@"
