#!/usr/bin/env bash
# Point libvirt at the image build.sh just wrote. Two of the three states below are safe to act on
# unasked; the third is the one build.sh refuses to convert under.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOMAIN="armarium-guest"
XML="$HERE/domain.xml"
VIRSH="virsh -c qemu:///system"

[ "$(id -u)" = 0 ] || { echo "needs root: $VIRSH is the system connection" >&2; exit 2; }
[ -f "$XML" ] || { echo "no $XML: build.sh renders it from domain.xml.in, so run that first" >&2; exit 2; }

STATE=""
if $VIRSH dominfo "$DOMAIN" >/dev/null 2>&1; then
  STATE="$($VIRSH domstate "$DOMAIN" 2>/dev/null || echo unknown)"
fi

case "$STATE" in
  "")
    echo "  defining $DOMAIN and starting it"
    $VIRSH define "$XML"
    $VIRSH start "$DOMAIN"
    ;;
  "shut off")
    # Defined but stopped. domain.xml carries no <uuid>, so a plain define mints a new one and
    # libvirt refuses it against the persistent definition's uuid; undefine first, then define.
    echo "  $DOMAIN was shut off: undefining the old definition, then defining onto the image just built and starting it"
    $VIRSH undefine "$DOMAIN"
    $VIRSH define "$XML"
    $VIRSH start "$DOMAIN"
    ;;
  *)
    cat >&2 <<EOF
  $DOMAIN is $STATE, and this will not move it onto the image just built: define only rewrites the
  persistent config under a running domain, and 'virsh start' on a running domain just errors, so the
  guest would go on running the disk it booted. To run the new image — stopping the guest and starting
  it from the disk just built, so whatever the old one had accumulated that the image does not carry
  is not migrated:
    $VIRSH destroy $DOMAIN
    $VIRSH undefine $DOMAIN
    $VIRSH define $XML && $VIRSH start $DOMAIN
EOF
    exit 1
    ;;
esac
echo "  $DOMAIN: $($VIRSH domstate "$DOMAIN" 2>/dev/null || echo 'state unreadable')"
