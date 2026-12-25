#!/usr/bin/env bash
# Full WebUI lifecycle against the unmodified released Hermes image.
set -eu -o pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
unset DOCKER_HOST DOCKER_CONTEXT COMPOSE_FILE COMPOSE_ENV_FILES
test "$(docker context show)" = default
test "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" = unix:///var/run/docker.sock
test -z "${HERMES_DISABLE_LAZY_INSTALLS+x}"
name=$(cat tmp/name)
[[ $name =~ ^wn-live-[0-9a-f]{12}$ ]]
own() {
    test "$(docker inspect -f '{{index .Config.Labels "wn.live"}}' "$name")" = "$name"
    test "$(docker inspect -f '{{.Config.Image}}' "$name")" = 'ghcr.io/jinshenganyuci/docker-hermes@sha256:af55802d50dff2fa5f7a2775668d9e775ada1744a4d9226572e50b79111fdd30'
}
own
test "$(docker network inspect "$name" -f '{{index .Labels "wn.live"}} {{len .Containers}}')" = "$name 1"
test ! -e tmp/events
test -n "${NODE_PATH:-}"
python3 -Bu "$here/peer.py" >logs/peer.log 2>&1 &
peer=$!
cleanup() {
    touch tmp/stop-peer
    wait "$peer" || true
}
trap cleanup EXIT
ui() {
    own
    nsenter --target "$(docker inspect -f '{{.State.Pid}}' "$name")" --net node "$here/ui.cjs" "$1"
}
ui upgrade
ui rollback
ui upgrade
ui create
sleep 90
python3 -B "$here/check.py" before
own
docker restart -t 75 "$name"
ui verify
python3 -B "$here/check.py" after
own
(cd build/lab && docker compose -p "$name" down --timeout 75)
test "$(docker network inspect "$name" -f '{{index .Labels "wn.live"}} {{len .Containers}}')" = "$name 0"
docker network rm "$name"
echo 'PASS v1.0.8 signed upgrade, rollback, profiles, WebUI, sessions, resources, reboot and regrant'
