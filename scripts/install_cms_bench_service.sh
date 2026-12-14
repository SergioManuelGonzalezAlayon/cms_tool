#!/usr/bin/env bash
# Install and enable the CMS Bench foreground daemon under systemd.

if [ -z "${BASH_VERSION:-}" ]; then
    printf 'ERROR: this script requires Bash; run it with: sudo bash scripts/install_cms_bench_service.sh --repo PATH\n' >&2
    exit 2
fi

set -Eeuo pipefail
IFS=$'\n\t'

readonly SERVICE_NAME="cms-bench.service"
readonly UNIT_PATH="/etc/systemd/system/$SERVICE_NAME"
readonly UNIT_TEMPLATE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../systemd" && pwd -P)/cms-bench.service.in"

REPO_PATH=""
SERVICE_ACCOUNT=""
USER_HOME=""
PRIMARY_GROUP=""
RENDERED_UNIT=""
STAGED_UNIT=""

cleanup() {
    [[ -z "$RENDERED_UNIT" ]] || rm -f -- "$RENDERED_UNIT"
    [[ -z "$STAGED_UNIT" ]] || rm -f -- "$STAGED_UNIT"
}

usage() {
    cat <<'EOF'
Usage:
  sudo bash scripts/install_cms_bench_service.sh --repo PATH

Required values:
  --repo          Absolute path to this checkout on the bench
  -h, --help      Show this help.

The service installer expects the repository's locked Python environment to
already exist. The Justfile recipe runs `uv sync --frozen` for the current
operator before installing the systemd unit. The installer uses the non-root
account that invoked sudo. CMS Bench uses its default port and reads
`cms_bench_runtime.json` from the checkout. Bench configuration is managed
separately.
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
            --repo)
                (($# >= 2)) || fail "--repo requires a path"
                REPO_PATH="$2"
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

require_systemd_path() {
    local label="$1"
    local path="$2"
    [[ "$path" =~ ^/[A-Za-z0-9._/-]+$ ]] || \
        fail "$label must be an absolute path using only letters, numbers, '.', '_', '-', and '/'; systemd paths containing spaces or special characters are not supported: $path"
}

check_inputs() {
    [[ "$EUID" -eq 0 ]] || fail "run this installer with sudo from the bench operator account"
    [[ -n "$REPO_PATH" ]] || fail "provide an explicit --repo path"
    [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]] || \
        fail "cannot identify the non-root sudo caller; run this installer through sudo from the bench operator account"
    SERVICE_ACCOUNT="$SUDO_USER"
    [[ "$SERVICE_ACCOUNT" =~ ^[a-z_][a-z0-9_-]*[$]?$ ]] || \
        fail "unsupported Linux account name for the systemd service: $SERVICE_ACCOUNT"
    id "$SERVICE_ACCOUNT" >/dev/null 2>&1 || fail "sudo caller is not an existing account: $SERVICE_ACCOUNT"

    command -v systemctl >/dev/null 2>&1 || fail "systemctl is unavailable on this host"
    command -v runuser >/dev/null 2>&1 || fail "runuser is unavailable; cannot validate service-account access"
    [[ -d /run/systemd/system ]] || fail "systemd is not running as this host's init system"
    [[ -f "$UNIT_TEMPLATE" ]] || fail "systemd unit template is missing: $UNIT_TEMPLATE"

    REPO_PATH="$(realpath -e -- "$REPO_PATH")" || fail "repository path does not exist"
    USER_HOME="$(getent passwd "$SERVICE_ACCOUNT" | cut -d: -f6)"
    [[ -n "$USER_HOME" && -d "$USER_HOME" ]] || fail "cannot find the home directory for $SERVICE_ACCOUNT"
    PRIMARY_GROUP="$(id -gn "$SERVICE_ACCOUNT")"

    require_systemd_path "repository path" "$REPO_PATH"
    require_systemd_path "service account home" "$USER_HOME"
    [[ "$PRIMARY_GROUP" =~ ^[a-z_][a-z0-9_-]*[$]?$ ]] || \
        fail "unsupported primary group name for systemd service: $PRIMARY_GROUP"

    [[ -f "$REPO_PATH/cmsd.py" ]] || fail "cmsd.py is missing from the repository: $REPO_PATH"
    [[ -x "$REPO_PATH/.venv/bin/python" ]] || \
        fail "locked Python environment is missing at $REPO_PATH/.venv/bin/python; run 'uv sync --frozen' from the bench operator account"
    [[ -e /etc/systemd/system ]] || fail "systemd unit directory is missing: /etc/systemd/system"

    runuser -u "$SERVICE_ACCOUNT" -- test -x "$REPO_PATH" || \
        fail "$SERVICE_ACCOUNT cannot enter the repository directory: $REPO_PATH"
    runuser -u "$SERVICE_ACCOUNT" -- test -r "$REPO_PATH/cmsd.py" || \
        fail "$SERVICE_ACCOUNT cannot read cmsd.py in $REPO_PATH"
    runuser -u "$SERVICE_ACCOUNT" -- test -x "$REPO_PATH/.venv/bin/python" || \
        fail "$SERVICE_ACCOUNT cannot execute the repository Python environment; run uv sync --frozen from that account"

    if [[ -e "$UNIT_PATH" ]]; then
        [[ -f "$UNIT_PATH" && ! -L "$UNIT_PATH" ]] || \
            fail "$UNIT_PATH exists but is not a regular unit file; refusing to replace it"
        grep -Fxq '# Managed by scripts/install_cms_bench_service.sh.' "$UNIT_PATH" || \
            fail "$UNIT_PATH already exists and is not managed by this installer; inspect it before replacing it"
    fi
}

install_service() {
    local unit_changed=1

    RENDERED_UNIT="$(mktemp /tmp/cms-bench.service.XXXXXXXX)"
    STAGED_UNIT="${UNIT_PATH}.cms-tmp.$$"
    sed \
        -e "s|@CMS_REPO@|$REPO_PATH|g" \
        -e "s|@CMS_SERVICE_ACCOUNT@|$SERVICE_ACCOUNT|g" \
        -e "s|@CMS_SERVICE_GROUP@|$PRIMARY_GROUP|g" \
        -e "s|@CMS_SERVICE_HOME@|$USER_HOME|g" \
        "$UNIT_TEMPLATE" >"$RENDERED_UNIT"

    if [[ -f "$UNIT_PATH" ]] && cmp -s "$RENDERED_UNIT" "$UNIT_PATH"; then
        unit_changed=0
        info "systemd unit is already current"
    else
        install -m 0644 "$RENDERED_UNIT" "$STAGED_UNIT"
        mv -f -- "$STAGED_UNIT" "$UNIT_PATH"
        systemctl daemon-reload
        info "Installed systemd unit at $UNIT_PATH"
    fi

    systemctl enable "$SERVICE_NAME"
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        if ((unit_changed)); then
            systemctl restart "$SERVICE_NAME"
        fi
    else
        systemctl start "$SERVICE_NAME"
    fi

    info "CMS Bench is enabled at boot and is running as $SERVICE_ACCOUNT"
}

main() {
    trap cleanup EXIT
    parse_args "$@"
    check_inputs
    install_service
}

main "$@"
