#!/usr/bin/env bash
#
# ImmortalWrt build helper
#
# Usage:
#   ./tool.sh build <config> [--ccache] [--docker] [--no-feed]
#   ./tool.sh feed
#   ./tool.sh save <config>
#   ./tool.sh restore <config>
#
# Docker image default: immortalwrt-builder:ubuntu26.10
# Override with: BUILD_IMAGE=your-image:tag ./tool.sh build ...

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Build defaults can be overridden from the environment.
BUILD_JOBS="${BUILD_JOBS:-$(nproc 2>/dev/null || printf '1')}"
DOWNLOAD_JOBS="${DOWNLOAD_JOBS:-$BUILD_JOBS}"
CCACHE_MAXSIZE="${CCACHE_MAXSIZE:-10G}"

PKGS=(
    luci-app-passwall
    v2ray-geodata
    mosdns
    luci-app-unblockneteasemusic
    luci-theme-argon
    luci-app-argon-config
)

declare -A PKG_PATHS=(
    [luci-app-passwall]="feeds/luci/applications/luci-app-passwall"
    [v2ray-geodata]="feeds/packages/net/v2ray-geodata"
    [mosdns]="feeds/packages/net/mosdns"
    [luci-app-unblockneteasemusic]="feeds/luci/applications/luci-app-unblockneteasemusic"
    [luci-theme-argon]="feeds/luci/themes/luci-theme-argon"
    [luci-app-argon-config]="feeds/luci/applications/luci-app-argon-config"
)

log() {
    printf '[%s] %s\n' "$(date '+%F %T')" "$*"
}

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Usage:
  ./tool.sh build <config> [options]
  ./tool.sh feed
  ./tool.sh restore <config>
  ./tool.sh save <config>

Build options:
  --ccache       Enable compiler cache
  --docker       Run the build inside Docker
  --no-feed      Skip feed refresh and package patching
  -h, --help     Show this help

Options can be combined, for example:
  ./tool.sh build /workspace/configs/x86_64.config --docker --ccache

Environment:
  BUILD_JOBS        Parallel make jobs (default: nproc)
  DOWNLOAD_JOBS     Parallel download jobs (default: BUILD_JOBS)
  CCACHE_MAXSIZE    Maximum ccache size (default: 10G)

With --docker, the config argument is a direct file path, not a name
looked up under ./configs. With --docker --ccache, the cache directory
is <script-dir>/.ccache. Without --docker, ccache uses its normal default
directory or the user's existing ccache configuration.
EOF
}

# Replace a CONFIG_* assignment instead of appending duplicate entries.
set_config_value() {
    local key="$1"
    local value="$2"
    local config_file="$3"
    local escaped_key

    escaped_key="$(printf '%s' "$key" | sed 's/[][\/.*^$]/\\&/g')"
    if grep -qE "^${escaped_key}=" "$config_file"; then
        sed -i -E "s|^${escaped_key}=.*|${key}=${value}|" "$config_file"
    else
        printf '%s=%s\n' "$key" "$value" >> "$config_file"
    fi
}

validate_config() {
    local config_name="$1"
    [[ -n "$config_name" ]] || die "Missing config name."
    [[ -f "$SCRIPT_DIR/configs/$config_name" ]] ||
        die "Config not found: $SCRIPT_DIR/configs/$config_name"
}

delete_dep() {
    local custom_dir="./feeds/custom/openwrt-passwall-packages"
    local package_dir="./feeds/packages/net"
    local subdir

    [[ -d "$custom_dir" && -d "$package_dir" ]] || return 0

    for subdir in "$custom_dir"/*; do
        [[ -d "$subdir" ]] || continue
        local name
        name="$(basename "$subdir")"
        if [[ -d "$package_dir/$name" ]]; then
            rm -rf -- "$package_dir/$name"
            log "Deleted duplicate package: $package_dir/$name"
        fi
    done
}

install_dep() {
    local custom_dir="./feeds/custom/openwrt-passwall-packages"
    local subdir name

    [[ -d "$custom_dir" ]] || return 0

    for subdir in "$custom_dir"/*; do
        [[ -d "$subdir" ]] || continue
        name="$(basename "$subdir")"
        ./scripts/feeds install -p custom -f "$name"
        log "Installed custom dependency: $name"
    done
}

remove_old_packages() {
    log "Removing packages replaced by the custom feed"
    local pkg path

    for pkg in "${PKGS[@]}"; do
        path="${PKG_PATHS[$pkg]:-}"
        [[ -n "$path" ]] || continue
        if [[ -e "$path" ]]; then
            rm -rf -- "$path"
            log "Removed $path"
        fi
    done
}

install_new_packages() {
    log "Installing packages from custom feed"
    local pkg

    for pkg in "${PKGS[@]}"; do
        log "Installing $pkg"
        ./scripts/feeds install -p custom -f "$pkg"
    done
}

apply_patches() {
    local patch_dir patch_script

    [[ -d "$SCRIPT_DIR/patchs" ]] || return 0

    while IFS= read -r -d '' patch_dir; do
        patch_script="$patch_dir/patch.sh"
        [[ -f "$patch_script" ]] || die "Missing patch definition: $patch_script"

        log "Applying patch: $(basename "$patch_dir")"
        PATCH_DIR="$patch_dir" PROJECT_ROOT="$SCRIPT_DIR" bash -e "$patch_script"
    done < <(find "$SCRIPT_DIR/patchs" -mindepth 1 -maxdepth 1 -type d -print0 | sort -z)
}

feed() {
    log "Refreshing feeds"
    rm -rf -- ./tmp ./feeds/*
    ./scripts/feeds update -a

    rm -rf -- ./feeds/custom/openwrt-passwall-packages/smartdns
    delete_dep
    remove_old_packages
    apply_patches

    ./scripts/feeds install -a
    install_new_packages
    install_dep
    log "Feed update complete"
}

restore_config() {
    local config_name="$1"
    local use_docker="${2:-false}"
    local config_path

    if [[ "$use_docker" == "true" ]]; then
        config_path="$config_name"
    else
        config_path="$SCRIPT_DIR/configs/$config_name"
    fi

    [[ -f "$config_path" ]] || die "Config not found: $config_path"
    log "Restoring config: $config_path"
    cp -- "$config_path" "$SCRIPT_DIR/.config"
}

configure_ccache() {
    local enabled="$1"
    local use_docker="$2"
    local cache_dir=""

    if [[ "$enabled" == "true" ]]; then
        command -v ccache >/dev/null 2>&1 ||
            die "ccache is enabled, but ccache is not installed."

        set_config_value "CONFIG_DEVEL" "y" .config
        set_config_value "CONFIG_CCACHE" "y" .config

        if [[ "$use_docker" == "true" ]]; then
            cache_dir="$SCRIPT_DIR/.ccache"
            mkdir -p -- "$cache_dir"
            export CCACHE_DIR="$cache_dir"
            set_config_value "CONFIG_CCACHE_DIR" "\"$cache_dir\"" .config
        else
            # Preserve ccache's default/configured cache directory.
            unset CCACHE_DIR
            sed -i '/^CONFIG_CCACHE_DIR=/d' .config
        fi

        export CCACHE_MAXSIZE
        export CCACHE_COMPRESS=true
        export CCACHE_COMPRESSLEVEL=3
        ccache --set-config "max_size=$CCACHE_MAXSIZE"
        ccache --set-config "compression=true"
        ccache --set-config "compression_level=3"

        log "ccache enabled${cache_dir:+: $cache_dir} (max size: $CCACHE_MAXSIZE)"
    else
        set_config_value "CONFIG_CCACHE" "n" .config
        sed -i '/^CONFIG_CCACHE_DIR=/d' .config
        log "ccache disabled"
    fi
}

run_make_build() {
    log "Downloading sources (jobs: $DOWNLOAD_JOBS)"
    make download -j"$DOWNLOAD_JOBS"

    log "Starting build (jobs: $BUILD_JOBS)"
    if make -j"$BUILD_JOBS"; then
        log "Build completed"
    else
        log "Parallel build failed; retrying with verbose single-job output"
        make -j1 V=s
    fi
}

build() {
    local config_name="$1"
    local use_ccache="$2"
    local use_docker="$3"
    local no_feed="$4"

    if [[ "$use_docker" == "true" ]]; then
        [[ -f "$config_name" ]] ||
            die "Docker-mode config file not found: $config_name"
    else
        [[ -f "$SCRIPT_DIR/configs/$config_name" ]] ||
            die "Config not found: $SCRIPT_DIR/configs/$config_name"
    fi

    if [[ "$no_feed" != "true" ]]; then
        feed
    else
        log "Skipping feed refresh"
    fi

    restore_config "$config_name" "$use_docker"
    configure_ccache "$use_ccache" "$use_docker"

    make defconfig
    run_make_build

    if [[ "$use_ccache" == "true" ]]; then
        log "ccache statistics:"
        ccache --show-stats || true
    fi
}

save_config() {
    local config_name="$1"
    [[ -n "$config_name" ]] || die "Missing config name."
    mkdir -p -- "$SCRIPT_DIR/configs"
    ./scripts/diffconfig.sh > "$SCRIPT_DIR/configs/$config_name"
    log "Saved config: configs/$config_name"
}

main() {
    local command="${1:-}"
    shift || true

    case "$command" in
        build)
            local config_name="${1:-}"
            [[ -n "$config_name" ]] || { usage; die "Missing config name."; }
            shift

            local use_ccache=false
            local use_docker=false
            local no_feed=false

            while (($#)); do
                case "$1" in
                    --ccache) use_ccache=true ;;
                    --docker) use_docker=true ;;
                    --no-feed) no_feed=true ;;
                    -h|--help) usage; return 0 ;;
                    *) die "Unknown build option: $1" ;;
                esac
                shift
            done

            build "$config_name" "$use_ccache" "$use_docker" "$no_feed"
            ;;
        # Backward-compatible aliases.
        cache-build)
            [[ $# -ge 1 ]] || die "Usage: ./tool.sh cache-build <config>"
            build "$1" true false false
            ;;
        docker-build)
            [[ $# -ge 1 ]] || die "Usage: ./tool.sh docker-build <config>"
            build "$1" false true false
            ;;
        feed)
            feed
            ;;
        restore)
            [[ $# -ge 1 ]] || die "Usage: ./tool.sh restore <config>"
            restore_config "$1"
            make defconfig
            ;;
        save)
            [[ $# -ge 1 ]] || die "Usage: ./tool.sh save <config>"
            save_config "$1"
            ;;
        -h|--help|help|"")
            usage
            ;;
        *)
            usage >&2
            die "Unknown command: $command"
            ;;
    esac
}

main "$@"
