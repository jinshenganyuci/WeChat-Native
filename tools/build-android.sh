#!/bin/bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/build-env.sh"
: "${ANDROID_HOME:?Set ANDROID_HOME to your Android SDK}"
cd android
test -s ../build/native/arm64-v8a/libmobileprobe.so
./gradlew "${gradle_flags[@]}" :app:testDebugUnitTest :app:assembleDebug
apk=app/build/outputs/apk/debug/app-debug.apk
"$ANDROID_HOME/build-tools/35.0.0/apksigner" verify --print-certs "$apk"
"$ANDROID_HOME/build-tools/35.0.0/aapt" dump badging "$apk" | grep -E '^(package|native-code|targetSdkVersion)'
unzip -p "$apk" assets/xposed_init
unzip -p "$apk" lib/arm64-v8a/libmobileprobe.so | cmp - ../build/native/arm64-v8a/libmobileprobe.so
sha256sum "$apk"
