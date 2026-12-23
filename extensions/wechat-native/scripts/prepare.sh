#!/usr/bin/env bash
# Prepare an immutable, image-specific directory. Never attach a running service or a data volume.
set -euo pipefail
extension=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$extension/../.."
image=${1:?provide an image pinned by digest}
name=${2:?provide a NEW release name}
[[ $image =~ ^(ghcr.io/jinshenganyuci/docker-hermes|docker.io/nousresearch/hermes-agent)(:[A-Za-z0-9._-]+)?@sha256:[a-f0-9]{64}$ ]] || exit 2
[[ $name =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$ ]] || exit 2
private=$PWD/wechat-native-private
releases=$private/releases
[[ ! -L $private && ! -L $releases && ! -e $releases/$name && ! -L $releases/$name ]] || exit 2
mkdir -p -m 0700 "$releases"
stage=$(mktemp -d "$releases/.prepare-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
mkdir "$stage/output"
runner=(docker run --rm --security-opt no-new-privileges --entrypoint /bin/bash -w /opt/hermes)
offline=("${runner[@]}" --network none -v "$extension:/extension:ro")
# Reject drift before downloading web dependencies. The input image never changes.
"${offline[@]}" "$image" -ec '
    python3 -B /extension/ui/apply.py apps/desktop
    base=/opt/hermes
    if [ -f .wechat-native-builtin ]; then base=/opt/wn-upstream; fi
    python3 -B /extension/runtime/cron_patch.py "$base" /tmp/check'
# Only the pristine image resolves the frozen upstream dependency graph. The
# directory is disposable and contains no phone, account or plugin configuration.
if [[ -n ${WN_DEPS_DIR:-} ]]; then
    deps=$(cd -- "$WN_DEPS_DIR" && pwd -P)
    [[ -f $deps/deps.tar && -f $deps/image && $(cat "$deps/image") == "$image" ]] || exit 2
else
    deps=$stage/deps
    mkdir "$deps"
    "${runner[@]}" -i -v "$deps:/assets" "$image" -es <<'DEPS'
set -eu
# Docker-Hermes already has pnpm. A pristine Desktop image needs its pinned tool.
if ! command -v pnpm >/dev/null; then
    mv manifest.json /tmp/webapp-build-manifest
    HERMES_HOME=/tmp/pm /usr/local/bin/python3 -c 'from pm import ensure,installed_package;ensure("pnpm",explicit=True);print(installed_package("pnpm").binary)' >/tmp/pnpm-bootstrap
    mv /tmp/webapp-build-manifest manifest.json
    export PATH="$(dirname "$(tail -n1 /tmp/pnpm-bootstrap)"):$PATH"
fi
node apps/desktop/scripts/build-webapp.mjs --deps-only
cp -L "$(command -v pnpm)" /assets/pnpm
tar -C .build/webapp-workspace -cf /assets/deps.tar .
DEPS
fi
"${offline[@]}" --tmpfs /opt/hermes/.build:rw,exec,size=2g -v "$deps:/deps:ro" -v "$stage/output:/output" \
    -e "OUTPUT_OWNER=$(id -u):$(id -g)" "$image" -ec '
    set -eu
    if ! command -v pnpm >/dev/null; then export PATH=/deps:$PATH; fi
    base=/opt/hermes
    if [ -f .wechat-native-builtin ]; then base=/opt/wn-upstream; fi
    python3 -B /extension/runtime/cron_patch.py "$base" /output/runtime
    mkdir -p .build/webapp-workspace
    tar -xf /deps/deps.tar -C .build/webapp-workspace
    python3 -B /extension/ui/apply.py apps/desktop
    python3 -B /extension/ui/apply.py apps/desktop
    # Drop old assets in this disposable build container only.
    rm -rf apps/desktop/dist-webapp
    node apps/desktop/scripts/build-webapp.mjs --no-install
    test -s apps/desktop/dist-webapp/index.html
    cp -r apps/desktop/dist-webapp /output/webapp
    chown -R "$OUTPUT_OWNER" /output'
cp -R "$extension/plugin/wechat_native" "$stage/output/plugin"
find "$stage/output/plugin" -type f ! -name '*.py' ! -name plugin.yaml ! -name manifest.json ! -name compatibility.json -delete
if find "$stage/output" -type l -print -quit | grep -q .; then echo 'Unexpected symbolic link in release' >&2; exit 1; fi
printf '%s\n' "$image" >"$stage/output/image"
chmod -R a+rX,go-w "$stage/output"
(cd "$stage/output" && find . -type f ! -name SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum >SHA256SUMS)
mv -Tn "$stage/output" "$releases/$name"
test ! -e "$stage/output"
echo "Prepared $name for $image. No instance was changed."
