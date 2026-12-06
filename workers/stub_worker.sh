#!/usr/bin/env bash
# Test-only worker: makes one trivial, deterministic edit so the pipeline can
# be exercised without a real model. $1=checkout $2=promptfile
set -u
printf 'stub worker edit\n' >> "$1/FLEET_STUB.txt"
exit 0
