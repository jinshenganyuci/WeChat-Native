#!/usr/bin/env bash
# Run inside an empty disposable work directory on a Linux/amd64 Docker VM.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
test "$#" = 1
test "$(uname -m)" = x86_64
test -z "$(ls -A)"
test -z "${HERMES_DISABLE_LAZY_INSTALLS+x}"
unset DOCKER_HOST DOCKER_CONTEXT COMPOSE_FILE COMPOSE_ENV_FILES
test "$(docker context show)" = default
test "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" = unix:///var/run/docker.sock
export COMPOSE_PROJECT_NAME=wn-live-$(openssl rand -hex 6)
export HERMES_IMAGE=ghcr.io/jinshenganyuci/docker-hermes@sha256:af55802d50dff2fa5f7a2775668d9e775ada1744a4d9226572e50b79111fdd30
revision=79d84229cc40e3b0076c78892a504c9e0618d5db
mkdir -p tmp logs build/lab/scripts
printf '%s\n' "$COMPOSE_PROJECT_NAME" >tmp/name
for file in compose.yaml scripts/init.sh; do
    git -C "$1" show "$revision:$file" >"build/lab/$file"
done
docker image inspect "$HERMES_IMAGE" >/dev/null 2>&1 || docker pull --platform linux/amd64 "$HERMES_IMAGE"
test "$(docker image inspect "$HERMES_IMAGE" -f '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = "$revision"
test -z "$(ss -H -lnt |grep -E ':(38445|18444|5279) ' || true)"
docker network create --label wn.live="$COMPOSE_PROJECT_NAME" --subnet 10.233.115.0/24 "$COMPOSE_PROJECT_NAME"
openssl rand -hex 24 >tmp/login
(
    cd build/lab
    python3 - <<'PY'
import os
from pathlib import Path
import yaml
path = Path("compose.yaml")
cfg = yaml.safe_load(path.read_text())
name = os.environ["COMPOSE_PROJECT_NAME"]
server = cfg["services"]["hermes"]
server.pop("ports")
server.update(restart="no", container_name=name, labels={"wn.live": name},
              image=os.environ["HERMES_IMAGE"], networks={"lab":{"ipv4_address":"10.233.115.2"}})
server["environment"].update(WN_LIVE_SCOPE="authorized", HERMES_NO_TELEMETRY="1")
cfg["networks"] = {"lab":{"external":True,"name":name}}
path.write_text(yaml.safe_dump(cfg))
PY
    bash scripts/init.sh fixture <../../tmp/login
)
python3 -B "$here/seed.py"
(cd build/lab && docker compose up -d --pull never)
docker exec "$COMPOSE_PROJECT_NAME" sh -ec 'test -z "${HERMES_DISABLE_LAZY_INSTALLS+x}"'
