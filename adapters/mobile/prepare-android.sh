#!/bin/sh
# The generated Gradle project is disposable. Keep Android customizations here.
set -eu
cd "$(dirname "$0")"
tauri android init --ci --skip-targets-install
app=gen/android/app
main=$app/src/main
cp android/*.kt "$main/java/app/clonoth/mobile/"
cp android/AndroidManifest.xml "$main/AndroidManifest.xml"
# Run the same CLI from Gradle even when the npm binary is installed outside this directory.
task=gen/android/buildSrc/src/main/java/app/clonoth/mobile/kotlin/BuildTask.kt
sed -i 's/val executable = """node"""/val executable = """tauri"""/; s/listOf("tauri", "android",/listOf("android",/' "$task"
# Tauri writes the Android launcher icons directly into gen/android.
tauri icon ../web/frontend/public/favicon-192.png -o icons
python3 launcher.py
# Pin the SDK to the version used by tauri 2.13.1 and our build machine.
sed -i 's/compileSdk = 37/compileSdk = 36/; s/targetSdk = 37/targetSdk = 36/' "$app/build.gradle.kts"
