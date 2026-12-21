#!/bin/bash
# Mac, wireless ADB. Explicitly target the measured OnePlus 13 transport only.
set -euo pipefail
adb_bin=${ADB:-adb}
phone_ip=${HERMES_PHONE_IP:?Set to the phone IPv4 address}
wireless_port=${HERMES_ADB_PORT:?Set to the current wireless ADB TCP port}
transport=${HERMES_ADB_TRANSPORT:?Set to the wireless transport shown first by adb devices -l}
device_serial=${HERMES_DEVICE_SERIAL:?Set to the phone hardware serial number}
ipv4='^((25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9][0-9]?|0)\.){3}(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9][0-9]?|0)$'
if [[ ! "$phone_ip" =~ $ipv4 || ! "$wireless_port" =~ ^[1-9][0-9]{0,4}$ ]] || (( wireless_port > 65535 )); then
    echo 'Set HERMES_PHONE_IP and HERMES_ADB_PORT to the active wireless ADB endpoint.' >&2
    exit 1
fi
if [[ ! "$device_serial" =~ ^[A-Za-z0-9_-]+$ || "$transport" != "adb-$device_serial-"*._adb-tls-connect._tcp ]]; then
    echo 'Set HERMES_DEVICE_SERIAL and HERMES_ADB_TRANSPORT to the matching wireless ADB device.' >&2
    exit 1
fi
jar=out/panel-check.jar
apk=out/hermes-m1-debug.apk
test -s "$jar" && test -s "$apk" || exit 2
"$adb_bin" devices -l | awk -v transport="$transport" '
    $1 == transport && $2 == "device" {
        for (i = 3; i <= NF; i++) if ($i == "product:PJZ110") found = 1
    }
    END { exit !found }
'
netstat -an -p tcp | awk -v endpoint="$phone_ip.$wireless_port" '
    $1 ~ /^tcp/ && $5 == endpoint && $6 == "ESTABLISHED" { found = 1 }
    END { exit !found }
'
phone() { "$adb_bin" -s "$transport" "$@"; }
module_hash=$(shasum -a 256 "$apk" | cut -d' ' -f1)
jar_hash=$(shasum -a 256 "$jar" | cut -d' ' -f1)
stage=/data/local/tmp/hermes-m1-panel-$$
phone shell sh -s "$stage" "$module_hash" "$device_serial" <<'CHECK'
set -eu
[ "$(getprop ro.serialno)" = "$3" ] && [ "$(getprop ro.product.vendor.model)" = PJZ110 ] || exit 68
[ "$(cmd display get-displays -i)" = 0 ] || exit 69
pm list packages -U --user 999 cc.nanci.hermes.m1 | grep -qx 'package:cc.nanci.hermes.m1 uid:99910048'
apk=$(pm path --user 999 cc.nanci.hermes.m1 | head -1 | cut -d: -f2-)
[ "$(sha256sum "$apk" | cut -d' ' -f1)" = "$2" ]
dumpsys SurfaceFlinger | grep 'powerMode=Off' >/dev/null
mkdir -m 700 "$1"
CHECK
trap 'phone shell "cd $stage && rm -f check.jar result && cd .. && rmdir $stage"' EXIT
phone push "$jar" "$stage/check.jar"
phone shell sh -s "$stage" "$jar_hash" <<'PANEL'
set -eu
cd "$1"
[ "$(sha256sum check.jar | cut -d' ' -f1)" = "$2" ]
chmod 400 check.jar
off_time() { dumpsys display | grep 'mScreenOffTime =' | head -1; }
before=$(off_time)
[ -n "$before" ]
echo "$before"
timeout 13 env CLASSPATH="$PWD/check.jar" app_process /system/bin PanelCheck </dev/null >result 2>&1 &
child=$!
for i in $(seq 1 45); do
    if grep -q '^READY id=' result; then break; fi
    kill -0 "$child" 2>/dev/null || break
    sleep 0.1
done
did=$(sed -n 's/^READY id=\([1-9][0-9]*\) primaryOff=true$/\1/p' result | head -1)
virtual_only() {
    [ -n "$did" ] && [ "$did" -gt 0 ] && kill -0 "$child" 2>/dev/null &&
    cmd display get-displays -t virtual | grep -F "Display id $did:" | grep -q 'HermesM1PanelCheck' &&
    dumpsys SurfaceFlinger | grep powerMode=Off >/dev/null
}
fixture_log() {
    logcat -d --uid=99910048 -v brief HermesPanel:I '*:S' | grep -F "$1 id=$did primaryOff=true" | tail -1
}
if virtual_only; then
    am start -W --user 999 --display "$did" -n cc.nanci.hermes.m1/.PanelFixture --ei display "$did" </dev/null
    sleep 0.65
    if [ -n "$(fixture_log ready)" ] && virtual_only &&
        dumpsys window displays | grep 'mCurrentFocus=.*u999 cc.nanci.hermes.m1/.*PanelFixture' >/dev/null; then
        fixture_log ready
        input -d "$did" tap 240 320
    fi
fi
wait "$child"
cat result
[ -n "$did" ] && [ -n "$(fixture_log click)" ] || exit 70
fixture_log click
grep -Eq '^END primaryOff=true frames=[1-9][0-9]*$' result
[ "$(cmd display get-displays -i)" = 0 ] && [ "$before" = "$(off_time)" ] || exit 71
dumpsys SurfaceFlinger | grep powerMode=Off
off_time
PANEL
