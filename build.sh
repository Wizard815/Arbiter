#!/usr/bin/env bash
# Builds media_doctor.zip, the file you upload to Unmanic.
set -euo pipefail
cd "$(dirname "$0")/media_doctor"
rm -f ../media_doctor.zip
zip -qr ../media_doctor.zip . -x 'tests/*' -x '*.pyc' -x '*__pycache__*'
echo "built media_doctor.zip"
