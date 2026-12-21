#!/usr/bin/env bash
# Build build/lambda.zip: the tableau_rotator package plus `requests` (boto3 is in the Lambda runtime).
# ARCH=arm64 (default) or x86_64 must match the Terraform variable lambda_architecture.
set -euo pipefail
cd "$(dirname "$0")/.."
ARCH="${ARCH:-arm64}"
PYVER="${PYVER:-3.12}"
case "$ARCH" in
  arm64) PLATFORM=manylinux2014_aarch64 ;;
  x86_64) PLATFORM=manylinux2014_x86_64 ;;
  *) echo "ARCH must be arm64 or x86_64" >&2; exit 2 ;;
esac
rm -rf build/lambda build/lambda.zip
mkdir -p build/lambda
python -m pip install --quiet --target build/lambda --platform "$PLATFORM" --implementation cp \
  --python-version "$PYVER" --only-binary=:all: "requests>=2.31"
cp -R src/tableau_rotator build/lambda/
find build/lambda -name '__pycache__' -type d -prune -exec rm -rf {} +
python - <<'PY'
import os, zipfile
root = "build/lambda"
with zipfile.ZipFile("build/lambda.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for dirpath, _, files in os.walk(root):
        for f in sorted(files):
            p = os.path.join(dirpath, f)
            info = zipfile.ZipInfo(os.path.relpath(p, root), date_time=(2020, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            with open(p, "rb") as fh:
                z.writestr(info, fh.read())
print(f"built build/lambda.zip ({os.path.getsize('build/lambda.zip') // 1024} KiB)")
PY
