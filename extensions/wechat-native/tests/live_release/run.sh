#!/usr/bin/env bash
# Full WebUI lifecycle against the isolated Hermes release candidate.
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
    test "$(docker inspect -f '{{.Image}}' "$name")" = "$(cat tmp/image)"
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
    if [[ -n ${public_peer:-} ]]; then wait "$public_peer" || true; fi
}
trap cleanup EXIT
ui() {
    own
    nsenter --target "$(docker inspect -f '{{.State.Pid}}' "$name")" --net node "$here/ui.cjs" "$1"
}
if [[ -n ${WN_TEST_UPGRADE:-} ]]; then
    ui upgrade
    ui rollback
    ui upgrade
fi
if [[ -n ${WN_PUBLIC_FIXTURE:-} ]]; then
    own
    launch=(nsenter --target "$(docker inspect -f '{{.State.Pid}}' "$name")" --net)
    "${launch[@]}" ip addr add 93.184.216.34/32 dev lo
    "${launch[@]}" python3 -Bu "$here/public.py" >logs/public.log 2>&1 &
    public_peer=$!
fi
ui create
own
docker exec -u 10000:10000 "$name" hermes --profile ordinary chat -q LAB_UNBOUND \
    --base-url http://10.233.115.1:18444/v1 --provider custom --model lab-standard >logs/normal-cli.log 2>&1
grep -q 'OK LAB_UNBOUND' logs/normal-cli.log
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
echo 'PASS v1.1.2 0.18.1 host integration, five default resources, profiles, WebUI, sessions, resources, reboot and regrant'
