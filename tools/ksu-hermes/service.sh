#!/system/bin/sh
# Fixed, user-installed KernelSU late-start service. No app launch, mounts,
# policy changes, package updates, command channels or inbound parameters.
set -eu
umask 077
export PATH=/system/bin:/system/xbin
base=/data/local/hermes-m2
[ "$(getprop ro.product.name)" = PJZ110 ] || exit 0
[ "$(getprop ro.serialno)" = '@DEVICE_SERIAL@' ] || exit 0
[ "$(id -u)" = 0 ] || exit 1
[ ! -L "$base" ] && [ -d "$base" ] && [ "$(stat -c '%u:%g:%a' "$base")" = '0:0:711' ] || exit 1
cd "$base"
[ ! -L supervisor ] && [ -f supervisor ] && [ "$(stat -c '%u:%g:%a:%h' supervisor)" = '0:0:755:1' ] || exit 1
[ "$(sha256sum supervisor | cut -d' ' -f1)" = 7c49f975d8e6b96c86225bca846051aae9c140fb8f596346a44b0b9c14596323 ] || exit 1
# Never wait on unlock in the module runner. A future manual start after a
# timeout remains possible. The C supervisor enforces its own file lock.
(
  n=0
  while [ "$n" -lt 300 ]; do
    if [ "$(getprop sys.boot_completed)" = 1 ] && [ "$(am get-started-user-state 999 2>/dev/null)" = RUNNING_UNLOCKED ]; then
      pm list packages --user 999 -U com.tencent.mm | grep -qx 'package:com.tencent.mm uid:99910355' || exit 1
      pm list packages --user 999 cc.nanci.hermes.m1 | grep -qx 'package:cc.nanci.hermes.m1' || exit 1
      [ ! -L boot.log ] || exit 1
      if [ -e boot.log ]; then
        [ -f boot.log ] && [ "$(stat -c '%u:%g:%h' boot.log)" = 0:0:1 ] || exit 1
        mv -f boot.log boot.previous
      fi
      exec >boot.log 2>&1
      echo "kernel_boot=$(cat /proc/sys/kernel/random/boot_id)"
      exec ./supervisor
    fi
    sleep 2
    n=$((n+1))
  done
) </dev/null >/dev/null 2>&1 &
