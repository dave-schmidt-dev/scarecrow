#!/usr/bin/env bash
# Compile and run the endpoint-resolution checks. Not part of the push gate --
# see checks/main.swift for why, and for what is owed at port time.
set -euo pipefail
cd "$(dirname "$0")"
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT
xcrun swiftc -o "$OUT/checks" SpeechStackEndpoint.swift checks/main.swift
"$OUT/checks"
