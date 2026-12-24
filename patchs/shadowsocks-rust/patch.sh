#!/usr/bin/env bash

cd "$PROJECT_ROOT/feeds/custom/openwrt-passwall-packages/shadowsocks-rust/"
rm Makefile
cp "$PATCH_DIR/files/Makefile" .
