#!/usr/bin/env bash
# Run as the service user. Only systemctl is invoked via sudo.
set -eu
cd "$(dirname "$0")/.."
export PYTHONNOUSERSITE=1 OPENBLAS_NUM_THREADS=1
export PYTHONPATH="$PWD/teleop/teleimager/src"
python_bin="${TELEIMAGER_PYTHON:-$HOME/miniconda3/envs/teleimager/bin/python}"
if [ ! -x "$python_bin" ]; then python_bin=python3; fi
exec "$python_bin" -B -m teleimager.cameras "$@"
