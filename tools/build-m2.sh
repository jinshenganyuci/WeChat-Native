#!/bin/bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/build-env.sh"
: "${ANDROID_HOME:?Set ANDROID_HOME to your Android SDK}"
clang="$ANDROID_HOME/ndk/27.3.13750724/toolchains/llvm/prebuilt/linux-x86_64/bin/aarch64-linux-android29-clang"
mkdir -p build/m2 build/native/arm64-v8a
case "${1:?prepare, daemon, clone, panel or power}" in
 prepare)
   python3 -B protocol/check_contract.py
   "$clang" -Wall -Wextra -Werror -O2 -fPIE -pie -Wl,-z,max-page-size=16384 -o build/m2/supervisor tools/m2-supervisor.c
   (cd daemon && go mod verify && go test -race -tags sqlite_omit_load_extension ./internal/{httpapi,ledger,media} && CGO_ENABLED=0 GOOS=android GOARCH=arm64 go build -trimpath -ldflags='-s -w' -o ../build/native/arm64-v8a/libmobileprobe.so .)
   ;;
 daemon)
   cd daemon
   go vet -tags sqlite_omit_load_extension ./...
   go test -race -tags sqlite_omit_load_extension ./...
   CC="$clang" CGO_ENABLED=1 GOOS=android GOARCH=arm64 go build -trimpath -tags sqlite_omit_load_extension -ldflags='-s -w -extldflags=-Wl,-z,max-page-size=16384' -o ../build/m2/m2d ./cmd/m2d
   cd ..
   file build/m2/*
   sha256sum build/m2/*
   ;;
 panel)
   cd android
   ./gradlew "${gradle_flags[@]}" :panel:testDebugUnitTest :panel:assembleDebug
   apk=panel/build/outputs/apk/debug/panel-debug.apk
   "$ANDROID_HOME/build-tools/35.0.0/apksigner" verify --print-certs "$apk"
   sha256sum "$apk"
   ;;
 power)
   cd android
   ./gradlew "${gradle_flags[@]}" -PhermesPowerDeepSleep=true :power:testDebugUnitTest :power:assembleDebug
   apk=power/build/outputs/apk/debug/power-debug.apk
   "$ANDROID_HOME/build-tools/35.0.0/apksigner" verify --print-certs "$apk"
   sha256sum "$apk"
   ;;
 clone) exec ./tools/build-android.sh ;;
 *) exit 2;;
esac
