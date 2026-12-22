#!/bin/sh
# Print the deps age-floor bucket for a given ARMARIUM_DEPS_MAX_AGE_DAYS:
# epoch // (days * 86400). The one place the value is validated and computed —
# Makefile `image` and deploy/update.sh both call this, so they cannot drift.
# POSIX sh on purpose: no `10#` base prefix, so `07` works under dash too.
if [ $# -ne 1 ]; then
  echo "usage: deps_bucket.sh <positive integer days>" >&2
  exit 2
fi
case "$1" in ''|*[!0-9]*) echo "ARMARIUM_DEPS_MAX_AGE_DAYS must be a positive integer (got '$1')" >&2; exit 2;; esac
d=$1
while case "$d" in 0*) true ;; *) false ;; esac; do d=${d#0}; done
[ -n "$d" ] || { echo "ARMARIUM_DEPS_MAX_AGE_DAYS must be a positive integer (got '$1')" >&2; exit 2; }
# At most 9 digits after stripping leading zeros: d * 86400 then fits in 64-bit arithmetic with
# room to spare, so the division below cannot wrap to a bogus bucket.
case "$d" in ??????????*) echo "ARMARIUM_DEPS_MAX_AGE_DAYS must be a positive integer (got '$1')" >&2; exit 2;; esac
now=$(date +%s)
printf '%s\n' $((now / (d * 86400)))
