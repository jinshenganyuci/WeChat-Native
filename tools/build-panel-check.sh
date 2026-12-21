#!/bin/bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/build-env.sh"
: "${ANDROID_HOME:?Set ANDROID_HOME to your Android SDK}"
sdk="$ANDROID_HOME"
jar="$sdk/platforms/android-35/android.jar"
mkdir -p build/panel
"$JAVA_HOME/bin/javac" --release 11 -classpath "$jar" -d build/panel tools/PanelCheck.java
"$sdk/build-tools/35.0.0/d8" --min-api 34 --lib "$jar" --output build/panel-check.jar build/panel/PanelCheck.class
stat -c %s build/panel-check.jar
sha256sum build/panel-check.jar
