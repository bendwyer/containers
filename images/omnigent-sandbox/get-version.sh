#!/usr/bin/env bash
set -euo pipefail

# Derived from the pip pin, so the tag always names the Omnigent release inside.
version=$(sed -n 's/^omnigent==\(.*\)$/\1/p' "$(dirname "$0")/requirements.txt")
if [[ -z "$version" ]]; then
  echo "no omnigent pin found in requirements.txt" >&2
  exit 1
fi

echo "$version"
