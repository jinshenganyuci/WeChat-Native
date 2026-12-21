#!/bin/zsh
# A single-device, on-demand pairing action. The code never appears in argv or logs.
set -euo pipefail
cd "$(dirname "$0")/.."
phone_ip=${HERMES_PHONE_IP:?请设置手机的 IPv4 地址}
serial=${HERMES_ADB_TRANSPORT:?请设置 adb devices -l 第一列的目标无线传输标识}
device_serial=${HERMES_DEVICE_SERIAL:?请设置目标手机的硬件序列号}
ipv4='^((25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9][0-9]?|0)\.){3}(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9][0-9]?|0)$'
[[ "$phone_ip" =~ $ipv4 ]] || { echo 'HERMES_PHONE_IP 必须是手机的 IPv4 地址。' >&2; exit 1; }
if [[ "$serial" != "adb-$device_serial-"*._adb-tls-connect._tcp && "$serial" != "$phone_ip":<1-65535> ]]; then
  echo 'HERMES_ADB_TRANSPORT 必须是目标手机的无线 ADB 传输标识。' >&2
  exit 1
fi
adb13=$(command -v "${ADB:-adb}" || true)
[[ -x "$adb13" ]] || { echo '请通过 PATH 或 ADB 指定已配对的 ADB。' >&2; exit 1; }
if ! "$adb13" devices -l | awk -v serial="$serial" '
  $1 == serial && $2 == "device" {
    product = model = 0
    for (i = 3; i <= NF; i++) {
      if ($i == "product:PJZ110") product = 1
      if ($i == "device:OP5D0DL1") model = 1
    }
    if (product && model) found = 1
  }
  END { exit !found }
'; then
  echo '一加 13 未通过指定的无线 ADB 传输连接，未签发配对码。' >&2
  exit 1
fi
[[ "$("$adb13" -s "$serial" shell getprop ro.serialno)" == "$device_serial" ]]
[[ "$("$adb13" -s "$serial" shell getprop ro.product.name)" == PJZ110 ]]
url="https://$phone_ip:38444/"
curl --max-time 6 --fail --silent --show-error --noproxy '*' --cacert out/m2-lab/ca.pem -o /dev/null "$url"
code=$("$adb13" -s "$serial" shell -T "su -c 'sh -s'" <<'DEVICE'
set -eu
umask 077
test "$(id -u)" = 0
cd /data/local/hermes-m2
test ! -L data
test "$(stat -c '%u:%g:%a' data)" = 99909041:99909041:700
test ! -d data/console.code
f=$(mktemp .console-code.XXXXXXXX)
trap 'rm -f "$f"' EXIT
dd if=/dev/urandom bs=16 count=1 2>/dev/null | od -An -tx1 | tr -d ' \n' >"$f"
test "$(wc -c <"$f")" -eq 32
value=$(cat "$f")
chown 99909041:99909041 "$f"
mv -f "$f" data/console.code
printf '%s' "$value"
DEVICE
)
[[ ${#code} = 32 && "$code" != *[^0-9a-f]* ]]
if [[ "${1:-}" = --pipe && ! -t 1 ]];then
  printf '%s' "$code"
  exit
fi
printf '%s' "$code" | pbcopy
echo '一次性配对码已复制。请在 10 分钟内粘贴到已核对证书的手机控制台。'
echo "$url"
echo '手机 HTTPS 证书指纹如下。'
openssl x509 -in out/m2-lab/server.pem -noout -fingerprint -sha256
open "$url"
