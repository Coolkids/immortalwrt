#!/usr/bin/env bash

cd "$PROJECT_ROOT/feeds/custom/openwrt-passwall-packages/shadowsocks-rust/"
git apply "$PATCH_DIR/files/001_makefile.patch"
