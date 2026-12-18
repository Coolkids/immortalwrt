#!/usr/bin/env bash

set -e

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

function main(){
	case $1 in
	"feed")
		echo "update feed"
		feed
		echo "update feed finish"
		;;
	"build")
		build $2
		;;
	"docker-build")
		docker-build $2
		;;
	"restore")
		restore_config $2
		;;
	"save")
		save_config $2
		;;
	*)
		echo "param invalid"
		;;
	esac
}

# 版本比较函数（返回 0 表示 $1 < $2）
function version_lt() {
    local v1="$1"
    local v2="$2"

    # 按 . 分割
    IFS='.' read -ra arr1 <<< "$v1"
    IFS='.' read -ra arr2 <<< "$v2"

    local len=${#arr1[@]}
    [[ ${#arr2[@]} -gt $len ]] && len=${#arr2[@]}

    for ((i=0; i<len; i++)); do
        local n1=${arr1[i]:-0}
        local n2=${arr2[i]:-0}

        # 去掉前导0
        n1=$((10#$n1))
        n2=$((10#$n2))

        if (( n1 < n2 )); then
            return 0
        elif (( n1 > n2 )); then
            return 1
        fi
    done

    return 1
}

function delete_dep(){
	# 定义A和B文件夹的路径
	A_DIR="./feeds/custom/openwrt-passwall-packages"
	B_DIR="./feeds/packages/net"

	# 遍历A文件夹中的子文件夹
	for subdir in "$A_DIR"/*; do
		if [ -d "$subdir" ]; then
			# 提取子文件夹的名字
			subdir_name=$(basename "$subdir")
			
			# 在B文件夹中查找并删除同名的文件夹
			if [ -d "$B_DIR/$subdir_name" ]; then
				rm -rf "$B_DIR/$subdir_name"
				echo "Deleted $B_DIR/$subdir_name"
			fi
		fi
	done
}

function install_dep(){
	# 定义A和B文件夹的路径
	A_DIR="./feeds/custom/openwrt-passwall-packages"

	# 遍历A文件夹中的子文件夹
	for subdir in "$A_DIR"/*; do
		if [ -d "$subdir" ]; then
			# 提取子文件夹的名字
			subdir_name=$(basename "$subdir")
			./scripts/feeds install -p custom -f "$subdir_name"
			echo "install $subdir_name"
		fi
	done
}

function remove_old_packages(){
	echo "===> Remove old packages"
	for pkg in "${PKGS[@]}"; do
		path="${PKG_PATHS[$pkg]}"
		if [[ -n "$path" ]]; then
			echo "Removing $path"
			rm -rf "./$path"
		fi
	done
}

function install_new_package(){
	echo "===> Install packages from custom feed"
	for pkg in "${PKGS[@]}"; do
		echo "Installing $pkg"
		./scripts/feeds install -p custom -f "$pkg"
	done
}


function feed(){
	if [ -d "./tmp" ]; then
		rm -rf ./tmp
	fi
	rm -rf ./feeds/*
	./scripts/feeds update -a
	rm -rf ./feeds/custom/openwrt-passwall-packages/smartdns
	delete_dep
	remove_old_packages
	apply_patches
	##sed -i 's/--set=llvm\.download-ci-llvm=true/--set=llvm.download-ci-llvm=false/' ./feeds/packages/lang/rust/Makefile
	./scripts/feeds install -a
	install_new_package
	install_dep
}

function apply_patches(){
	local patch_dir patch_script
	local project_root="$PWD"

	while IFS= read -r -d '' patch_dir; do
		patch_script="$patch_dir/patch.sh"
		if [[ ! -f "$patch_script" ]]; then
			echo "Missing patch definition: $patch_script" >&2
			return 1
		fi

		echo "===> Apply patch: $(basename "$patch_dir")"
		PATCH_DIR="$patch_dir" PROJECT_ROOT="$project_root" bash -e "$patch_script"
	done < <(find "$project_root/patchs" -mindepth 1 -maxdepth 1 -type d -print0 | sort -z)
}

function restore_config(){
	echo "restore $1 config"
	cp ./configs/$1 .config
	make defconfig
}

function docker_restore_config(){
	echo "restore $1 config"
	cp $1 .config
	make defconfig
}

function save_config(){
	echo "save $1 config"
	./scripts/diffconfig.sh > ./configs/$1
}

function build(){
	feed
	restore_config $1
	make download -j8
	time make -j$(($(nproc) + 1))  || make -j1 V=s
}

function docker-build(){
	feed
	docker_restore_config $1
	make download -j8
	time make -j$(($(nproc) + 1))  || make -j1 V=s
}
main $1 $2
