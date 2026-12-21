#!/system/bin/sh
[ "$KSU" = true ] || abort '需要 KernelSU'
[ "$(getprop ro.product.name)" = PJZ110 ] && [ "$(getprop ro.serialno)" = '@DEVICE_SERIAL@' ] || abort '仅用于已配对的一加 13'
[ -x /data/local/hermes-m2/supervisor ] || abort '请先安装监护进程'
set_perm "$MODPATH/service.sh" 0 0 0755
ui_print '只注册 user 999 的独立服务，不启动微信界面。'
