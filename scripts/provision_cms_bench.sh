#!/usr/bin/env bash
# Provision the installed Raspberry Pi OS host for a CMS Bench.
# Run this on the bench through sudo from the operator shell. It does not install or start CMS.

set -Eeuo pipefail
IFS=$'\n\t'

readonly COMMANDER_VERSION="1v21p1b1949"
readonly COMMANDER_URL="https://artifactory.silabs.net/artifactory/hwtools-releases/Software/Simplicity-Commander/1v21p1/Commander-cli_linux_aarch64_1v21p1b1949.tar.bz"
readonly JOULESCOPE_RULES_URL="https://raw.githubusercontent.com/jetperch/pyjoulescope/master/99-joulescope.rules"
readonly COMMANDER_ROOT="/opt/cms/commander"
readonly UDEV_RULES_DIR="/etc/udev/rules.d"

BENCH_ID=""
OPERATOR_ACCOUNT=""
COMMANDER_ARCHIVE=""
JLINK_RULES_FILE=""
REBOOT_REQUIRED=0
WORK_DIR=""

usage() {
    cat <<'EOF'
Usage:
  sudo ./scripts/provision_cms_bench.sh --bench-id cms-bench-N [--commander-archive PATH] [--jlink-rules PATH]

Required values:
  --bench-id             Unique bench hostname, for example cms-bench-001

Optional values:
  --commander-archive    Local copy of the documented Commander archive.
                         If omitted, the script downloads the documented version.
  --jlink-rules          Local 99-jlink.rules file if it is not in the archive.
  -h, --help             Show this help.

The script configures the installed Raspberry Pi OS host. OS imaging, account
creation, physical wiring, and identification of the attached devices remain
manual setup steps.
EOF
}

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

info() {
    printf '==> %s\n' "$*"
}

parse_args() {
    while (($#)); do
        case "$1" in
            --bench-id)
                (($# >= 2)) || fail "--bench-id requires a value"
                BENCH_ID="$2"
                shift 2
                ;;
            --commander-archive)
                (($# >= 2)) || fail "--commander-archive requires a path"
                COMMANDER_ARCHIVE="$2"
                shift 2
                ;;
            --jlink-rules)
                (($# >= 2)) || fail "--jlink-rules requires a path"
                JLINK_RULES_FILE="$2"
                shift 2
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                fail "unknown argument: $1"
                ;;
        esac
    done
}

check_inputs() {
    [[ "$EUID" -eq 0 ]] || fail "run this script through sudo from the bench operator shell"
    [[ -n "$BENCH_ID" ]] || fail "provide an explicit --bench-id"
    [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]] || \
        fail "cannot identify the non-root sudo caller; run this script through sudo from the bench operator account"
    OPERATOR_ACCOUNT="$SUDO_USER"
    [[ "$BENCH_ID" =~ ^cms-bench-[0-9]{1,3}$ ]] || \
        fail "bench ID must match cms-bench-N, using the number reserved for this bench"
    id "$OPERATOR_ACCOUNT" >/dev/null 2>&1 || fail "sudo caller is not an existing account: $OPERATOR_ACCOUNT"

    [[ "$(uname -m)" == "aarch64" ]] || \
        fail "the documented Commander build requires 64-bit ARM (aarch64)"

    [[ -r /etc/os-release ]] || fail "cannot identify the installed operating system"
    # shellcheck disable=SC1091
    . /etc/os-release
    [[ "${ID:-}" == "debian" || "${ID:-}" == "raspbian" ]] || \
        fail "expected Raspberry Pi OS based on Debian; found ${PRETTY_NAME:-unknown OS}"
    [[ -e /etc/rpi-issue ]] || fail "this Debian system is not identified as Raspberry Pi OS"

    local model
    model="$(tr -d '\0' </proc/device-tree/model 2>/dev/null || true)"
    [[ "$model" == *"Raspberry Pi 4"* || "$model" == *"Raspberry Pi 5"* ]] || \
        fail "supported hardware is Raspberry Pi 4 or 5; found ${model:-unknown model}"

    if [[ -n "$COMMANDER_ARCHIVE" && ! -r "$COMMANDER_ARCHIVE" ]]; then
        fail "Commander archive is not readable: $COMMANDER_ARCHIVE"
    fi
    if [[ -n "$JLINK_RULES_FILE" && ! -r "$JLINK_RULES_FILE" ]]; then
        fail "J-Link udev rules file is not readable: $JLINK_RULES_FILE"
    fi

    command -v systemctl >/dev/null 2>&1 || fail "systemctl is unavailable on this host"
    [[ -f /boot/firmware/config.txt ]] || \
        fail "Raspberry Pi boot config not found at /boot/firmware/config.txt"
}

prepare_work_dir() {
    WORK_DIR="$(mktemp -d /var/tmp/cms-bench-provision.XXXXXXXX)"
    chmod 0700 "$WORK_DIR"
    trap cleanup_work_dir EXIT
}

cleanup_work_dir() {
    if [[ -n "$WORK_DIR" && "$WORK_DIR" == /var/tmp/cms-bench-provision.* && -d "$WORK_DIR" ]]; then
        rm -rf -- "$WORK_DIR"
    fi
}

update_and_install_host_packages() {
    info "Refreshing package metadata"
    if ! apt-get update; then
        fail "apt-get update failed. Check network access and system time; the bring-up guide uses 'date -s' to correct the clock before retrying."
    fi

    info "Installing host tools required for bring-up"
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        bzip2 \
        ca-certificates \
        curl \
        openssh-server \
        usbutils
}

prepare_commander_archive() {
    if [[ -n "$COMMANDER_ARCHIVE" ]]; then
        printf '%s\n' "$COMMANDER_ARCHIVE"
        return
    fi

    local archive="$WORK_DIR/Commander-cli_linux_aarch64_${COMMANDER_VERSION}.tar.bz"
    info "Downloading Simplicity Commander ${COMMANDER_VERSION}" >&2
    if ! curl --fail --location --silent --show-error \
        "$COMMANDER_URL" --output "$archive"; then
        fail "Commander download failed. Retry with --commander-archive after obtaining the documented archive through the approved artifact source."
    fi
    printf '%s\n' "$archive"
}

stage_commander() {
    local archive="${1:-}"
    local extracted="$WORK_DIR/commander-extracted"
    local command_path
    local jlink_rules
    local install_dir="$COMMANDER_ROOT/$COMMANDER_VERSION"

    if [[ -e "$install_dir" ]]; then
        [[ -x "$install_dir/commander" ]] || \
            fail "existing Commander install is incomplete: $install_dir"
        [[ -f "$install_dir/99-jlink.rules" ]] || \
            fail "existing Commander install is missing 99-jlink.rules: $install_dir"
        install_rule "$install_dir/99-jlink.rules" "$UDEV_RULES_DIR/99-jlink.rules"
        install_commander_link "$install_dir/commander"
        return
    fi

    [[ -n "$archive" ]] || fail "Commander archive is required for the initial installation"

    mkdir -p "$extracted"
    if ! tar -xjf "$archive" -C "$extracted"; then
        fail "Commander archive is not a readable bzip2 tar archive: $archive"
    fi

    command_path="$(find "$extracted" -type f -name commander-cli -perm /111 -print -quit)"
    [[ -n "$command_path" ]] || \
        fail "Commander archive does not contain an executable named 'commander-cli'"

    if [[ -n "$JLINK_RULES_FILE" ]]; then
        jlink_rules="$JLINK_RULES_FILE"
    else
        jlink_rules="$(find "$extracted" -type f -name 99-jlink.rules -print -quit)"
    fi
    [[ -n "$jlink_rules" ]] || \
        fail "Commander archive does not contain 99-jlink.rules; provide it with --jlink-rules"
    [[ -s "$jlink_rules" ]] || fail "J-Link udev rules file is empty: $jlink_rules"

    local command_relative="${command_path#"$extracted"/}"
    local rules_relative=""
    if [[ "$jlink_rules" == "$extracted"/* ]]; then
        rules_relative="${jlink_rules#"$extracted"/}"
    fi

    if [[ "$command_relative" != "commander" ]]; then
        ln -s "$command_relative" "$extracted/commander"
    fi
    if [[ "$rules_relative" != "99-jlink.rules" ]]; then
        cp "$jlink_rules" "$extracted/99-jlink.rules"
    fi

    mkdir -p "$COMMANDER_ROOT"
    mv "$extracted" "$install_dir"
    command_path="$install_dir/commander"
    jlink_rules="$install_dir/99-jlink.rules"

    install_rule "$jlink_rules" "$UDEV_RULES_DIR/99-jlink.rules"
    install_commander_link "$command_path"
}

install_commander_link() {
    local command_path="$1"
    local link_path="/usr/local/bin/commander"
    local current_target=""

    if [[ -L "$link_path" ]]; then
        current_target="$(readlink "$link_path" || true)"
        if [[ "$current_target" != "$command_path" && "$current_target" != "$COMMANDER_ROOT/"* ]]; then
            fail "$link_path already points outside the managed Commander directory: $current_target"
        fi
    elif [[ -e "$link_path" ]]; then
        fail "$link_path already exists and is not a symlink; refusing to replace it"
    fi

    if [[ "$current_target" != "$command_path" ]]; then
        local temporary_link="$WORK_DIR/commander-link"
        ln -s "$command_path" "$temporary_link"
        mv -Tf "$temporary_link" "$link_path"
    fi
}

install_rule() {
    local source_path="$1"
    local destination_path="$2"
    local temporary_path="${destination_path}.cms-tmp.$$"

    if [[ -f "$destination_path" ]] && cmp -s "$source_path" "$destination_path"; then
        return
    fi
    install -m 0644 "$source_path" "$temporary_path"
    mv -f "$temporary_path" "$destination_path"
}

prepare_joulescope_rules() {
    local downloaded="$WORK_DIR/99-joulescope.rules"
    local prepared="$WORK_DIR/99-joulescope.rules.prepared"

    info "Downloading Joulescope udev rules"
    if ! curl --fail --location --silent --show-error \
        "$JOULESCOPE_RULES_URL" --output "$downloaded"; then
        fail "Joulescope udev-rule download failed: $JOULESCOPE_RULES_URL"
    fi

    if grep -Fq 'ACTION!="add", SUBSYSTEM!="usb_device", GOTO="jlink_rules_end"' "$downloaded"; then
        sed 's/ACTION!="add", SUBSYSTEM!="usb_device", GOTO="jlink_rules_end"/ACTION!="add", SUBSYSTEM!="usb", GOTO="jlink_rules_end"/' \
            "$downloaded" >"$prepared"
    elif grep -Fq 'SUBSYSTEM=="usb"' "$downloaded"; then
        # Current upstream rules already match the usb subsystem directly.
        cp "$downloaded" "$prepared"
    else
        fail "Joulescope udev rules use an unsupported format; expected the documented usb_device line or current usb rules"
    fi

    grep -Fq 'ATTRS{idVendor}=="16d0"' "$prepared" || \
        fail "Joulescope udev rules do not contain the expected vendor ID"
    grep -Fq 'ATTRS{idProduct}=="10ba"' "$prepared" || \
        fail "Joulescope udev rules do not contain the expected JS220 product ID"

    install_rule "$prepared" "$UDEV_RULES_DIR/99-joulescope.rules"
}

configure_page_size() {
    local page_size
    local model
    local config="/boot/firmware/config.txt"
    local marker="# CMS bench: use the 4 KB page-size kernel"
    local backup="${config}.cms-bench-backup"

    page_size="$(getconf PAGESIZE)"
    if [[ "$page_size" == "4096" ]]; then
        info "Kernel page size is already 4096 bytes"
        return
    fi

    model="$(tr -d '\0' </proc/device-tree/model 2>/dev/null || true)"
    [[ "$model" == *"Raspberry Pi 5"* ]] || \
        fail "page size is $page_size bytes on unsupported hardware; no boot configuration was changed"
    [[ "$page_size" == "16384" ]] || \
        fail "unexpected Raspberry Pi 5 page size: $page_size"
    [[ -w "$config" ]] || fail "boot configuration is not writable: $config"
    [[ -f /boot/firmware/kernel8.img ]] || \
        fail "the 4 KB kernel image /boot/firmware/kernel8.img is missing; no boot configuration was changed"

    if grep -Fq "$marker" "$config"; then
        grep -A2 -F "$marker" "$config" | grep -Fxq 'kernel=kernel8.img' || \
            fail "existing CMS page-size marker is incomplete; inspect $config manually"
    else
        if [[ ! -e "$backup" ]]; then
            cp -p "$config" "$backup"
        fi
        printf '\n%s\n[all]\nkernel=kernel8.img\n' "$marker" >>"$config"
        info "Selected kernel8.img in $config; a reboot is required for 4096-byte pages"
    fi

    REBOOT_REQUIRED=1
}

configure_host_settings() {
    local target
    local current

    configure_page_size

    info "Masking sleep and suspend targets"
    systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target

    current="$(hostnamectl --static 2>/dev/null || hostname)"
    if [[ "$current" != "$BENCH_ID" ]]; then
        info "Setting hostname to $BENCH_ID"
        hostnamectl set-hostname "$BENCH_ID"
    else
        info "Hostname is already $BENCH_ID"
    fi

    info "Enabling SSH"
    systemctl enable --now ssh

    if ! getent group plugdev >/dev/null; then
        groupadd --system plugdev
    fi
    usermod -aG plugdev "$OPERATOR_ACCOUNT"

    install_rule "$WORK_DIR/99-joulescope.rules.prepared" "$UDEV_RULES_DIR/99-joulescope.rules"
    udevadm control --reload-rules
    udevadm trigger

    if ! command -v usbreset >/dev/null 2>&1; then
        fail "usbreset was not installed with usbutils"
    fi

    info "Added $OPERATOR_ACCOUNT to plugdev for J-Link and Joulescope device access"
}

install_just() {
    if [[ -x /home/admin/.cargo/bin/just ]]; then
        echo "Just already installed, nothing to do."
    else
        apt install cargo -y
        cargo install --root /usr/local just
        echo "Just installed successfully."
    fi
}

main() {
    parse_args "$@"
    check_inputs
    prepare_work_dir
    update_and_install_host_packages

    if [[ -e "$COMMANDER_ROOT/$COMMANDER_VERSION" ]]; then
        stage_commander
    else
        local commander_archive
        commander_archive="$(prepare_commander_archive)"
        stage_commander "$commander_archive"
    fi
    prepare_joulescope_rules
    configure_host_settings
    install_just

    printf '\nProvisioning completed for %s.\n' "$BENCH_ID"
    printf 'Reconnect the WPKs and Joulescope, then log out and back in as %s so the plugdev group change takes effect.\n' "$OPERATOR_ACCOUNT"
    printf 'Confirm Commander with: commander -v\n'
    if [[ "$REBOOT_REQUIRED" -eq 1 ]]; then
        printf 'Reboot required for the Raspberry Pi 5 4096-byte page-size kernel.\n'
    fi
}

main "$@"
