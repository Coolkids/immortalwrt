#!/usr/bin/env bash

cd "$PROJECT_ROOT/feeds/packages/devel/rust-bindgen/"
git apply "$PATCH_DIR/files/001_Makefile_pkg_hash.patch"
