# Source from the build scripts. A plain Linux checkout can use its own SDK,
# JDK, Go and Gradle cache. Pre-provisioned builders can use an offline cache.
if [[ -f /srv/buildlab/control/cache-env.sh ]]; then
    source /srv/buildlab/control/cache-env.sh
fi
if [[ -n ${BUILDLAB_CACHE_ROOT:-} ]]; then
    export PATH="$BUILDLAB_CACHE_ROOT/toolchains/go-1.26/bin:$PATH"
    export ANDROID_HOME="${ANDROID_HOME:-$BUILDLAB_CACHE_ROOT/android-sdk}"
    export GRADLE_USER_HOME="${GRADLE_USER_HOME:-$BUILDLAB_CACHE_ROOT/gradle}"
    export JAVA_HOME="${JAVA_HOME:-/usr/lib/jvm/java-21-openjdk-amd64}"
    : "${HERMES_GRADLE_OFFLINE:=1}"
fi
export GOTOOLCHAIN="${GOTOOLCHAIN:-local}"
export ANDROID_HOME="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
gradle_flags=(--no-daemon --max-workers 4)
if [[ ${HERMES_GRADLE_OFFLINE:-0} == 1 ]]; then
    gradle_flags+=(--offline)
fi
