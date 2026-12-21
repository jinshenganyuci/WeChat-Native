#!/bin/bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/build-env.sh"
cd daemon
mkdir -p ../build/native/arm64-v8a
go version
gofmt -l *.go
go vet ./...
go test -race -v ./...
CGO_ENABLED=0 GOOS=android GOARCH=arm64 go build -trimpath -ldflags='-s -w' -o ../build/native/arm64-v8a/libmobileprobe.so .
file ../build/native/arm64-v8a/libmobileprobe.so
readelf -lW ../build/native/arm64-v8a/libmobileprobe.so | grep -E 'LOAD|interpreter'
