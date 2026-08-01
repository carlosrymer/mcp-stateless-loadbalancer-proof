#!/usr/bin/env bash
# Copy the measured artifacts into the static site so it can be served locally.
# CI does the same step in .github/workflows/deploy.yml.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p site/data
cp results/*.json site/data/
echo "Copied $(ls results/*.json | wc -l) artifacts into site/data/"
