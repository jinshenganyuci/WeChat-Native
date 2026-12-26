#!/usr/bin/env bash
# Run the test suite in short-lived containers. No deployment volumes or credentials.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
usage() {
    echo 'Usage: check.sh IMAGE@sha256:DIGEST | check.sh --local-image IMAGE' >&2
    exit 2
}
local_only=0
case ${1:-} in
    --local-image)
        [[ $# == 2 && $2 =~ ^[a-zA-Z0-9./:_-]+$ ]] || usage
        image=$(docker image inspect --format '{{.Id}}' -- "$2")
        [[ $image =~ ^sha256:[a-f0-9]{64}$ ]] || exit 2
        local_only=1
        ;;
    *)
        [[ $# == 1 && $1 =~ ^[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}$ ]] || usage
        image=$1
        ;;
esac
run=(docker run --rm --pull never --network none --cap-drop ALL --security-opt no-new-privileges
     --entrypoint /bin/bash -w /opt/hermes)
mode=$("${run[@]}" --user 10000:10000 "$image" -ec '
    marker=/opt/hermes/.wechat-native-builtin
    if [[ -e $marker || -L $marker ]]; then
        [[ -f $marker && ! -L $marker && $(cat "$marker") == 1 ]]
        echo builtin
    else
        echo external
    fi')
case $mode in
    builtin)
        "${run[@]}" --user 10000:10000 --tmpfs /tmp:rw,mode=1777,size=512m \
            -v "$root:/extension-source:ro" "$image" -ec '
            .venv/bin/python -B /extension-source/tests/builtin_check.py
            node --test /extension-source/ui/wechat-routes.test.mjs'
        run+=(-v "$root/tests:/extension/tests:ro")
        pythonpath=/opt/hermes/plugins:/opt/hermes
        modes='no-config unpaired off platform-off on'
        ;;
    external)
        if (( local_only )); then
            echo 'The local image is missing its WeChat Native build marker.' >&2
            exit 2
        fi
        work=$(mktemp -d)
        trap 'rm -rf -- "$work"' EXIT
        run+=(-v "$root:/extension:ro")
        "${run[@]}" --user "$(id -u):$(id -g)" -v "$work:/output" "$image" -ec '
            python3 -B /extension/runtime/cron_patch.py /opt/hermes /output
            node --test /extension/ui/wechat-routes.test.mjs'
        runtime_paths=(
            agent/interrupt_control.py
            cron/delivery_outcome.py
            tools/cronjob_consent.py
            tools/cronjob_tools.py
            cron/jobs.py
            cron/job_definition.py
            cron/scheduler.py
            cron/scheduler_prompt.py
            cron/scheduler_delivery.py
            hermes_cli/web_server_cron.py
            gateway/session_recovery.py
            gateway/run_turn.py
            gateway/session_execution.py
            tui_gateway/methods_projects.py
        )
        for path in "${runtime_paths[@]}"; do
            run+=(-v "$work/$path:/opt/hermes/$path:ro")
        done
        pythonpath=/extension/plugin:/opt/hermes
        modes='off platform-off on'
        ;;
    *) exit 2 ;;
esac
run+=(-e WN_CRON_HOME=owner -e WN_DELIVERY_SCOPE=owner_only)
run+=(--user 10000:10000 --tmpfs /tmp:rw,mode=1777,size=512m
      -e HOME=/tmp -e HERMES_HOME=/tmp/wn-check
      -e WECHAT_NATIVE_TEST_HERMES=1 -e PYTHONPATH="$pythonpath"
      -e WN_TEST_IMAGE_MODE="$mode" -e WN_TEST_DISCOVERY_MODES="$modes")
"${run[@]}" "$image" -ec '
    mkdir -p /tmp/wn-check
    if [[ $WN_TEST_IMAGE_MODE == builtin ]]; then
        [[ ! -e /extension/plugin && ! -L /extension/plugin ]]
    fi
    for mode in $WN_TEST_DISCOVERY_MODES; do
        .venv/bin/python -B /extension/tests/discovery_check.py "$mode"
    done
    exec .venv/bin/python -B -m unittest discover -v -s /extension/tests'
"${run[@]}" "$image" -ec '
    if [[ $WN_TEST_IMAGE_MODE == builtin ]]; then
        [[ ! -e /extension/plugin && ! -L /extension/plugin ]]
    fi
    exec .venv/bin/python -B -u /extension/tests/native_gateway_check.py'
