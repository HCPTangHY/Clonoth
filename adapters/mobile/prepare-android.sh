#!/bin/sh
# The generated Gradle project is disposable. Keep Android customizations here.
set -eu
cd "$(dirname "$0")"
tauri android init --ci --skip-targets-install
app=gen/android/app
main=$app/src/main
cp android/*.kt "$main/java/app/clonoth/mobile/"
# An incremental Tauri init may leave the retired plugin bridge in generated sources.
rm -f "$main/java/app/clonoth/mobile/DeviceWorker.kt"
mkdir -p "$app/src/test/java/app/clonoth/mobile"
cp test/FileConsentTest.kt "$app/src/test/java/app/clonoth/mobile/"
cp android/AndroidManifest.xml "$main/AndroidManifest.xml"
mkdir -p "$main/assets"
cp android/device-draw.html android/worker-tools.json "$main/assets/"
# The relay shares the verified v3 handshake with the browser but runs on a
# separate Android origin, with no client bridge or plugin scripts.
../web/frontend/node_modules/.bin/esbuild ../web/frontend/src/androidRelay.ts \
    --bundle --format=iife --global-name=WorkerRelay --platform=browser --target=es2021 \
    --outfile="$main/assets/worker-relay.js"
if ! grep -q 'com.squareup.okhttp3:okhttp:' "$app/build.gradle.kts"; then
    sed -i '/^dependencies {$/a\    implementation("com.squareup.okhttp3:okhttp:4.12.0")' "$app/build.gradle.kts"
fi
# Use a separate application ID and storage for side-by-side preview builds.
if [ "${CLONOTH_DEVICE_PREVIEW:-0}" = 1 ]; then
    sed -i 's/applicationId = "app.clonoth.mobile"/applicationId = "app.clonoth.mobile.worker"/' "$app/build.gradle.kts"
    grep -q 'applicationId = "app.clonoth.mobile.worker"' "$app/build.gradle.kts"
    sed -i 's|<string name="app_name">[^<]*</string>|<string name="app_name">Clonoth Worker</string>|' "$main/res/values/strings.xml"
fi
mkdir -p "$main/res/xml"
cp android/file_paths.xml "$main/res/xml/file_paths.xml"
# Run the same CLI from Gradle even when the npm binary is installed outside this directory.
task=gen/android/buildSrc/src/main/java/app/clonoth/mobile/kotlin/BuildTask.kt
sed -i 's/val executable = """node"""/val executable = """tauri"""/; s/listOf("tauri", "android",/listOf("android",/' "$task"
# Tauri writes the Android launcher icons directly into gen/android.
tauri icon ../web/frontend/public/favicon-192.png -o icons
python3 launcher.py
# Pin the SDK to the version used by tauri 2.13.1 and our build machine.
sed -i 's/compileSdk = 37/compileSdk = 36/; s/targetSdk = 37/targetSdk = 36/' "$app/build.gradle.kts"
