#!/bin/sh
# Builds pp_ooz for every system the add-on ships it for, from one Linux machine.
# Needs: a Rust toolchain with its `rust-src` component (`rustup component add rust-src`),
# and `pip install ziglang cargo-zigbuild` (zig is the cross linker; no SDKs are needed).
# The libraries land in native/<system>/ where game_pull.py looks for them.
set -e
cd "$(dirname "$0")/pp_ooz"
export MACOSX_DEPLOYMENT_TARGET=11.0
cargo zigbuild --release --locked --target x86_64-unknown-linux-gnu.2.17
export RUSTC_BOOTSTRAP=1   # (-Zbuild-std on a stable toolchain: std is built for the other targets)
B="-Zbuild-std=std,panic_unwind"
cargo zigbuild --release --locked $B --target aarch64-unknown-linux-gnu.2.17
cargo zigbuild --release --locked $B --target x86_64-pc-windows-gnu
cargo zigbuild --release --locked $B --target aarch64-pc-windows-gnullvm
cargo zigbuild --release --locked $B --target universal2-apple-darwin
T=target
mkdir -p ../linux-x86_64 ../linux-aarch64 ../windows-x86_64 ../windows-arm64 ../macos-universal2
cp $T/x86_64-unknown-linux-gnu/release/libpp_ooz.so ../linux-x86_64/
cp $T/aarch64-unknown-linux-gnu/release/libpp_ooz.so ../linux-aarch64/
cp $T/x86_64-pc-windows-gnu/release/pp_ooz.dll ../windows-x86_64/
cp $T/aarch64-pc-windows-gnullvm/release/pp_ooz.dll ../windows-arm64/
cp $T/universal2-apple-darwin/release/libpp_ooz.dylib ../macos-universal2/
