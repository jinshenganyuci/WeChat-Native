#!/usr/bin/env bash
# Choose a previously verified release explicitly, even during rollback.
set -euo pipefail
extension=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$extension/../.."
WN_RELEASE=${1:?select a prepared release}
shift
[[ $WN_RELEASE =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$ ]] || exit 2
bundle=$PWD/wechat-native-private/releases/$WN_RELEASE
[[ $(realpath -e "$bundle") == "$bundle" && -f $bundle/SHA256SUMS ]] || exit 2
(cd "$bundle" && sha256sum --quiet --strict -c SHA256SUMS)
WN_IMAGE=$(cat "$bundle/image")
[[ $WN_IMAGE =~ ^(ghcr.io/jinshenganyuci/docker-hermes|docker.io/nousresearch/hermes-agent)(:[A-Za-z0-9._-]+)?@sha256:[a-f0-9]{64}$ ]] || exit 2
export WN_RELEASE WN_IMAGE
exec docker compose -f compose.yaml -f "$extension/compose.wechat-native.yaml" "$@"
