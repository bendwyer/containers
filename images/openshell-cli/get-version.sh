#!/usr/bin/env bash
set -euo pipefail

# Derived from the build argument, so the tag always names the release inside.
version=$(sed -n 's/^ARG OPENSHELL_VERSION=\(.*\)$/\1/p' "$(dirname "$0")/Dockerfile")
if [[ -z "$version" ]]; then
  echo "no OPENSHELL_VERSION found in Dockerfile" >&2
  exit 1
fi

echo "$version"
