#!/usr/bin/env bash
# Run inside an empty disposable work directory on a Linux/amd64 Docker VM.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
test "$#" = 2
test "$(uname -m)" = x86_64
test -z "$(ls -A)"
test -z "${HERMES_DISABLE_LAZY_INSTALLS+x}"
unset DOCKER_HOST DOCKER_CONTEXT COMPOSE_FILE COMPOSE_ENV_FILES
test "$(docker context show)" = default
test "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" = unix:///var/run/docker.sock
export COMPOSE_PROJECT_NAME=wn-live-$(openssl rand -hex 6)
export HERMES_IMAGE="$2"
[[ $HERMES_IMAGE =~ ^sha256:[0-9a-f]{64}$ ]]
revision=a5ce8f229757b7374b18da312e0db8d188b7b106
mkdir -p tmp logs build/lab/scripts
if [[ -n ${WN_PUBLIC_FIXTURE:-} ]]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 -keyout tmp/feed.key -out tmp/feed.pem \
      -subj '/CN=wn-test' -addext 'subjectAltName=DNS:html.duckduckgo.com,DNS:lab.openai.example.org,DNS:lab.web.example.org,DNS:api.github.com,DNS:raw.githubusercontent.com,DNS:codeload.github.com' 2>/dev/null
fi
printf '%s\n' "$COMPOSE_PROJECT_NAME" >tmp/name
for file in compose.yaml scripts/init.sh; do
    git -C "$1" show "$revision:$file" >"build/lab/$file"
done
test "$(docker image inspect "$HERMES_IMAGE" -f '{{.Architecture}} {{.Id}}')" = "amd64 $HERMES_IMAGE"
echo "$HERMES_IMAGE" >tmp/image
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
if os.getenv("WN_PUBLIC_FIXTURE"):
    # The test server lives only inside this disposable network namespace.
    server["extra_hosts"] = {h: "93.184.216.34" for h in
                             ("html.duckduckgo.com", "lab.openai.example.org", "lab.web.example.org")}
    server["volumes"].append({"type":"bind","source":"./feed.pem","target":"/etc/ssl/cert.pem","read_only":True})
server.update(restart="no", container_name=name, labels={"wn.live": name},
              image=os.environ["HERMES_IMAGE"], networks={"lab":{"ipv4_address":"10.233.115.2"}})
server["environment"].update(WN_LIVE_SCOPE="authorized", HERMES_NO_TELEMETRY="1")
cfg["networks"] = {"lab":{"external":True,"name":name}}
path.write_text(yaml.safe_dump(cfg))
PY
    if [[ -n ${WN_PUBLIC_FIXTURE:-} ]]; then
        cp ../../tmp/feed.pem .; chmod 644 feed.pem
    fi
    bash scripts/init.sh fixture <../../tmp/login
)
python3 -B "$here/seed.py"
(cd build/lab && docker compose up -d --pull never)
docker exec "$COMPOSE_PROJECT_NAME" sh -ec 'test -z "${HERMES_DISABLE_LAZY_INSTALLS+x}"'
