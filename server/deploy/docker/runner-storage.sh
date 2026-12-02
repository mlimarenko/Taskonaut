#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo "Usage: bash runner-storage.sh create ROOT PROJECT BYTES INODES" >&2
    echo "       bash runner-storage.sh recover|release ROOT PROJECT" >&2
    exit 2
}
die() { echo "runner-storage: $*" >&2; exit 1; }
[[ $# -ge 3 ]] || usage
action=$1 root=$2 project=$3
case "$action:$#" in create:5|recover:3|release:3) ;; *) usage ;; esac
[[ $root =~ ^/[a-zA-Z0-9._/-]+$ && $root != */ && $root != *//* ]] || die "ROOT must be a normalized absolute path"
[[ $project =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "Invalid Compose project"
parent=${root%/*}
[[ $(realpath -e "$parent") == "$parent" ]] || die "ROOT parent must exist without symlinks"
sudo -n true || die "Passwordless sudo is required"
command -v docker >/dev/null || die "Docker is required"
docker info >/dev/null 2>&1 || die "Docker daemon is unavailable"
for cmd in /usr/sbin/mkfs.ext4 /usr/sbin/losetup /usr/sbin/blkid /usr/sbin/tune2fs /usr/bin/findmnt /usr/bin/mountpoint /usr/bin/fallocate; do
    [[ -x $cmd ]] || die "Missing $cmd"
done

if [[ $action == create ]]; then
    bytes=$4 inodes=$5
    [[ $bytes =~ ^[1-9][0-9]{0,14}$ && $inodes =~ ^[1-9][0-9]{0,9}$ ]] || die "Limits must be decimal integers"
    (( bytes >= 16777216 && inodes >= 1024 && inodes <= 4294967295 )) || die "Invalid filesystem limits"
    [[ ! -e $root && ! -L $root ]] || die "ROOT already exists"
    backing=$(/usr/bin/findmnt -n -o FSTYPE --target "$parent") || die "Cannot inspect backing filesystem"
    [[ $backing == ext4 ]] || die "Backing filesystem must be ext4 for guaranteed allocation"
    for part in projects home downloads journal; do
        if docker volume inspect "${project}-runner-${part}" >/dev/null 2>&1; then
            die "Docker volume ${project}-runner-${part} already exists"
        fi
    done
    (umask 077; mkdir "$root")
    printf '%s\n' "$project" > "$root/project"
else
    [[ -d $root && ! -L $root && $(realpath -e "$root") == "$root" ]] || die "Invalid ROOT"
    [[ $(stat -c '%u:%a' "$root") == "$(id -u):700" ]] || die "ROOT must be owned by the operator and mode 700"
    [[ -f $root/project && ! -L $root/project && $(<"$root/project") == "$project" ]] || die "Project receipt mismatch"
fi

verify_allocation() {
    local image=$1 size=$2 actual blocks
    actual=$(stat -c '%s' "$image") || die "Cannot inspect image size"
    blocks=$(stat -c '%b' "$image") || die "Cannot inspect image allocation"
    [[ $actual == "$size" && $blocks =~ ^[0-9]+$ ]] && (( blocks * 512 >= size )) ||
        die "Image size or reserved allocation mismatch"
}

verify_image() {
    local part=$1 image=$root/$1.img expected actual max_inodes count size
    [[ -f $image && ! -L $image && -f $root/$part.receipt && ! -L $root/$part.receipt ]] || die "Missing image or receipt for $part"
    IFS=' ' read -r expected uuid max_inodes size < "$root/$part.receipt"
    actual=$(stat -c '%d:%i:%u:%a' "$image")
    [[ $actual == "$expected" && $(stat -c '%h' "$image") == 1 && $uuid =~ ^[0-9a-f-]{36}$ ]] || die "Image identity mismatch for $part"
    [[ $size =~ ^[1-9][0-9]{0,14}$ ]] || die "Invalid image size receipt"
    verify_allocation "$image" "$size"
    [[ $(sudo -n /usr/sbin/blkid -s UUID -o value "$image") == "$uuid" ]] || die "Filesystem UUID mismatch for $part"
    [[ $(sudo -n /usr/sbin/blkid -s TYPE -o value "$image") == ext4 ]] || die "Filesystem type mismatch for $part"
    [[ $max_inodes =~ ^[1-9][0-9]*$ ]] || die "Invalid inode limit receipt for $part"
    count=$(/usr/sbin/tune2fs -l "$image" | awk -F: '$1 == "Inode count" {gsub(/[[:space:]]/, "", $2); print $2}')
    [[ $count =~ ^[1-9][0-9]*$ ]] && (( count <= max_inodes )) || die "Filesystem inode limit exceeded for $part"
}

mapping() {
    local image=$1 rows
    rows=$(sudo -n /usr/sbin/losetup -j "$image" -O NAME --noheadings) || die "Cannot inspect loop mappings"
    rows=${rows//[[:space:]]/}
    [[ -z $rows || $rows =~ ^/dev/loop[0-9]+$ ]] || die "Ambiguous loop mapping for $image"
    printf '%s' "$rows"
}

is_mounted() {
    local rc
    if /usr/bin/mountpoint -q "$1"; then return 0; else rc=$?; fi
    [[ $rc == 32 ]] || die "Cannot inspect mountpoint $1"
    return 1
}

if [[ $action == create ]]; then
    # Reserve every image before formatting or exposing any of them.
    for part in projects home downloads journal; do
        image=$root/$part.img
        (umask 077; set -o noclobber; : > "$image")
        [[ -f $image && ! -L $image && $(stat -c '%u:%a:%h:%s' "$image") == "$(id -u):600:1:0" ]] || die "Fresh image verification failed"
        /usr/bin/fallocate -l "$bytes" "$image" || die "Cannot reserve backing storage for $part"
        verify_allocation "$image" "$bytes"
    done
    for part in projects home downloads journal; do
        image=$root/$part.img
        # The file was created exclusively above; nodiscard preserves its reservation.
        /usr/sbin/mkfs.ext4 -q -F -E nodiscard,lazy_itable_init=0,lazy_journal_init=0 -m 0 -N "$inodes" "$image"
        verify_allocation "$image" "$bytes"
        uuid=$(/usr/sbin/blkid -s UUID -o value "$image")
        printf '%s %s %s %s\n' "$(stat -c '%d:%i:%u:%a' "$image")" "$uuid" "$inodes" "$bytes" > "$root/$part.receipt"
        mkdir -m 700 "$root/$part.mnt"
        verify_image "$part"
    done
fi

for part in projects home downloads journal; do
    image=$root/$part.img mount=$root/$part.mnt volume=${project}-runner-${part}
    verify_image "$part"
    [[ -d $mount && ! -L $mount ]] || die "Missing mountpoint for $part"
    loop=$(mapping "$image") || die "Cannot inspect image mapping for $part"
    if [[ $action == create ]]; then
        [[ -z $loop ]] || die "Fresh image is already attached"
        loop=$(sudo -n /usr/sbin/losetup --find --show "$image")
        [[ $loop =~ ^/dev/loop[0-9]+$ && $(mapping "$image") == "$loop" ]] || die "Loop mapping mismatch"
        (umask 077; set -o noclobber; printf '%s\n' "$loop" > "$root/$part.loop")
    fi
    [[ -f $root/$part.loop && ! -L $root/$part.loop ]] || die "Missing loop device receipt for $part"
    saved_loop=$(<"$root/$part.loop")
    [[ $saved_loop =~ ^/dev/loop[0-9]+$ && -b $saved_loop ]] || die "Recorded loop device is unavailable for $part"
    [[ -z $loop || $loop == "$saved_loop" ]] || die "Image is attached to a different loop device"
    if [[ -z $loop ]]; then
        active=$(sudo -n /usr/sbin/losetup --list --noheadings --raw -O NAME) || die "Cannot inspect active loop devices"
        if [[ " $active " == *" $saved_loop "* ]] || [[ $'\n'$active$'\n' == *$'\n'"$saved_loop"$'\n'* ]]; then
            die "Recorded loop device is occupied for $part"
        fi
    fi
    if [[ $action == release ]]; then
        if [[ -z $loop ]]; then
            if is_mounted "$mount"; then die "Unexpected mount with no matching loop device for $part"; fi
            continue
        fi
        users=$(docker ps -aq --filter "volume=$volume") || die "Cannot inspect Docker volume users for $part"
        [[ -z $users ]] || die "Volume $volume is used by a container"
        if is_mounted "$mount"; then
            source=$(/usr/bin/findmnt -n -o SOURCE,FSTYPE --target "$mount") || die "Cannot inspect mount for $part"
            [[ $source == "$loop ext4" ]] || die "Unexpected mount source for $part"
            mounts=$(/usr/bin/findmnt -rn -o TARGET,SOURCE) || die "Cannot inspect mount table"
            [[ $(printf '%s\n' "$mounts" | awk -v d="$loop" -v m="$mount" '$2 == d || index($2,d "[") == 1 {if ($1 != m) print}') == "" ]] || die "Loop device has other mounts"
            sudo -n umount "$mount"
        fi
        mounts=$(/usr/bin/findmnt -rn -o SOURCE) || die "Cannot inspect mount table"
        [[ $(printf '%s\n' "$mounts" | awk -v d="$loop" '$1 == d || index($1,d "[") == 1') == "" ]] || die "Loop device is still mounted"
        current=$(mapping "$image") || die "Cannot inspect image mapping for $part"
        [[ $current == "$loop" ]] || die "Loop mapping changed"
        sudo -n /usr/sbin/losetup -d "$loop"
        continue
    fi
    if [[ -z $loop ]]; then
        if is_mounted "$mount"; then die "Unexpected mount with no matching loop device for $part"; fi
        sudo -n /usr/sbin/losetup "$saved_loop" "$image"
        loop=$saved_loop
        [[ $(mapping "$image") == "$loop" ]] || die "Loop mapping mismatch"
    fi
    if ! is_mounted "$mount"; then
        sudo -n mount -t ext4 -o nodev,nosuid,nodiscard "$loop" "$mount"
    fi
    [[ $(/usr/bin/findmnt -n -o SOURCE,FSTYPE --target "$mount") == "$loop ext4" ]] || die "Unexpected mount for $part"
    # This directory exists only on the mounted filesystem. Docker fails closed
    # rather than bind-mounting the bare mountpoint if the filesystem is absent.
    target=$mount/volume-$uuid
    if [[ $action == create ]]; then
        sudo -n mkdir -m 700 "$target"
        if [[ $part != journal ]]; then sudo -n chown 10000:10000 "$target"; fi
    fi
    [[ -d $target && ! -L $target ]] || die "Filesystem volume directory is missing"
    [[ $(/usr/bin/findmnt -n -o SOURCE,FSTYPE --target "$target") == "$loop ext4" ]] || die "Unexpected volume directory mount"
    expected_owner=10000:10000:700
    [[ $part != journal ]] || expected_owner=0:0:700
    [[ $(stat -c '%u:%g:%a' "$target") == "$expected_owner" ]] || die "Volume ownership mismatch"
done

[[ $action != release ]] || exit 0
# No volume is published until every mounted filesystem retains its reservation.
for part in projects home downloads journal; do verify_image "$part"; done
for part in projects home downloads journal; do
    verify_image "$part"
    mount=$root/$part.mnt
    volume=${project}-runner-${part}
    target=$mount/volume-$uuid
    if ! docker volume inspect "$volume" >/dev/null 2>&1; then
        docker volume create --driver local --opt type=none --opt o=bind --opt "device=$target" "$volume" >/dev/null
    fi
    # Docker can return an existing volume from create. Check what consumers would actually mount.
    options=$(docker volume inspect -f '{{.Driver}} {{index .Options "type"}} {{index .Options "o"}} {{index .Options "device"}}' "$volume") ||
        die "Cannot inspect Docker volume $volume"
    [[ $options == "local none bind $target" ]] || die "Docker volume configuration mismatch"
done
