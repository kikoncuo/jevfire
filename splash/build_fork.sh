#!/bin/bash
# Build Splash with image scoring (https://github.com/incoai/splash/pull/1325) and
# lay it out as an install that splash/serve.py can run:
#   splash/build_fork.sh ~/splash-score-images
# Needs `brew install incoai/tap/splash` at the version the fork starts from: the
# fork changes no shader, so that install's compiled shaders and Python are reused
# and Xcode's Metal toolchain is not needed, only its C++ compiler.
set -euo pipefail

repo=https://github.com/kikoncuo/splash
commit=3cda14d0
version=1.8.2

dest=${1:?usage: splash/build_fork.sh FOLDER}
base=$(brew --prefix splash)/libexec
grep -q "\"version\": \"$version\"" "$base/release.json" ||
  { echo "Splash $version is needed; $base/release.json is another version" >&2; exit 1; }
test ! -e "$dest" || { echo "$dest already exists" >&2; exit 1; }

mkdir -p "$dest"
dest=$(cd "$dest" && pwd)
git clone -q --branch score-images "$repo" "$dest/src"
git -C "$dest/src" checkout -q --detach "$commit"
mkdir -p "$dest/src/build"
cp "$base"/engine/*.metallib "$dest/src/build/"
make -C "$dest/src" -j4 -o build/splash.metallib -o build/host-step.metallib all

mkdir "$dest/engine"
cp "$dest/src/build/splash" "$dest"/src/build/*.metallib "$dest/engine/"
cp -R "$dest/src/server" "$dest/src/install" "$dest/"
cp "$base/release.json" "$dest/"
ln -s "$base/python" "$dest/python"
echo "SPLASH_ROOT=$dest"
