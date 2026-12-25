#!/usr/bin/env bash
# Point libvirt at the image build.sh just wrote. A domain that does not exist or is shut off is
# moved onto it unasked. Any other state is moved only on the operator's word: --replace attempts
# the move whatever the state reports, or a yes at the prompt on a terminal. Without either, the
# recipe is printed and nothing is touched. A failed destroy stops the move unless the domain is
# dead enough (shut off or crashed) to undefine anyway.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOMAIN="armarium-guest"
XML="$HERE/domain.xml"
VIRSH="virsh -c qemu:///system"

[ "$(id -u)" = 0 ] || { echo "needs root: $VIRSH is the system connection" >&2; exit 2; }

REPLACE=""
for arg in "$@"; do
  case "$arg" in
    --replace) REPLACE=1 ;;
    *) echo "unknown argument: $arg (the only one is --replace)" >&2; exit 2 ;;
  esac
done

[ -f "$XML" ] || { echo "no $XML: build.sh renders it from domain.xml.in, so run that first" >&2; exit 2; }

refuse_live() {
  cat >&2 <<EOF
  $DOMAIN is $STATE, and this will not move it onto the image just built: define only rewrites the
  persistent config, so it does not move a guest that is already up onto the new disk. To run the
  new image — stopping the guest and starting it from the disk just built, so whatever the old one
  had accumulated that the image does not carry is not migrated:
    $VIRSH destroy $DOMAIN
    $VIRSH undefine $DOMAIN
    $VIRSH define $XML && $VIRSH start $DOMAIN
  Or skip the copying: --replace (sudo make guest REPLACE=1), or a yes at the prompt on a terminal,
  does these acts, waking a pmsuspended guest first.
EOF
  exit 1
}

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
    # The domain exists and is not shut off: moving it onto the new image destroys whatever it
    # had accumulated, so it takes the operator's word — --replace, or a yes at a terminal's
    # prompt. --replace never refuses on the reported state: it attempts the move, and a real
    # failure surfaces from the destroy check below or from undefine/define/start.
    if [ -z "$REPLACE" ]; then
      if [ -t 0 ]; then
        printf '  %s is %s: replace it with the image just built? this destroys the guest — in-flight work is re-queued by the app, and its tmpfs state is not carried. [y/N] ' "$DOMAIN" "$STATE" >&2
        ans=""
        # read returns non-zero on EOF even when it read a partial line; keep what it read.
        read -r ans || true
        case "$ans" in
          [yY]|[yY][eE][sS]) ;;
          *) refuse_live ;;
        esac
      else
        refuse_live
      fi
    fi
    echo "  $DOMAIN is $STATE: destroying it, undefining the old definition, then defining onto the image just built and starting it"
    # A pmsuspended guest has to be woken before it can be destroyed.
    if [ "$STATE" = "pmsuspended" ]; then $VIRSH dompmwakeup "$DOMAIN" || true; fi
    # A failed destroy must not fall through to undefine: on a domain that is still up, undefine
    # only converts it to a transient domain without stopping it, and the define below then fails
    # on the name/uuid clash with the old guest still running. Only a domain that is dead enough
    # (shut off, or crashed and already dead) may be undefined after a failed destroy.
    if ! $VIRSH destroy "$DOMAIN"; then
      now="$($VIRSH domstate "$DOMAIN" 2>/dev/null || echo unknown)"
      case "$now" in
        "shut off"|"crashed") echo "  destroy reported failure, but $DOMAIN is $now: undefining it anyway" ;;
        *) echo "  destroy failed and $DOMAIN is still $now: leaving its definition alone; destroy it, then run again" >&2; exit 1 ;;
      esac
    fi
    $VIRSH undefine "$DOMAIN"
    $VIRSH define "$XML"
    $VIRSH start "$DOMAIN"
    ;;
esac
echo "  $DOMAIN: $($VIRSH domstate "$DOMAIN" 2>/dev/null || echo 'state unreadable')"
