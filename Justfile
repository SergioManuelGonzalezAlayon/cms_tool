# Use the Windows-only legacy setting so older Linux Just versions can parse this file.
set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

default:
    @just --list

# Run the hardware-independent unit test suite.
test-unit:
    uv run pytest utest --ignore=utest/test_s3_upload_live.py

# Run the live data-lake tenant-key probe on the Linux bench.
# This uploads one small, uniquely named object and leaves it in the data lake.
test-datalake-tenant-key:
    #!/usr/bin/env bash
    CURRENT_MEASUREMENT_RUN_LIVE_DATALAKE_UPLOAD_PROBE=1 .venv/bin/python -m pytest -q utest/test_s3_upload_live.py

# Configure this Raspberry Pi host using its explicit bench identity. The
# account running the commands is detected automatically through sudo. If
# CMS_BENCH_ID is unset, use the bench's existing hostname.
bench-provision:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    bench_id="${CMS_BENCH_ID:-$(hostnamectl --static 2>/dev/null || hostname)}"
    args=(--bench-id "$bench_id")
    if [[ -n "${CMS_COMMANDER_ARCHIVE:-}" ]]; then args+=(--commander-archive "$CMS_COMMANDER_ARCHIVE"); fi
    if [[ -n "${CMS_JLINK_RULES:-}" ]]; then args+=(--jlink-rules "$CMS_JLINK_RULES"); fi
    sudo bash scripts/provision_cms_bench.sh "${args[@]}"

# Install only the CMS Bench systemd service. This does not run host provisioning
# or configure cms_bench_runtime.json; cmsd.py uses its own defaults and config.
bench-service-install:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    uv sync --frozen --project "$PWD"
    sudo bash scripts/install_cms_bench_service.sh \
        --repo "$PWD"

# Show the CMS Bench systemd unit and its current state.
bench-service-status:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    sudo systemctl status cms-bench.service --no-pager

# Start the CMS Bench daemon.
bench-service-start:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    sudo systemctl start cms-bench.service

# Stop the CMS Bench daemon.
bench-service-stop:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    sudo systemctl stop cms-bench.service

# Restart the CMS Bench daemon.
bench-service-restart:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    sudo systemctl restart cms-bench.service

# Show the most recent CMS Bench service logs.
bench-service-logs:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    sudo journalctl --unit cms-bench.service --lines 100 --no-pager

# Follow CMS Bench service logs as they are written.
bench-service-follow-logs:
    #!/usr/bin/env bash
    set -Eeuo pipefail
    sudo journalctl --unit cms-bench.service --follow

# Enable the repository's tracked Git hooks for this checkout.
install-hooks:
    git config core.hooksPath .githooks

# Install a thin global command that delegates to this checkout's uv environment.
cms-install:
    uv tool install --editable --force --no-deps .

# Build, stage, and run normal then differential beacon measurements through
# the configured CMS bench.
run-test-normal:
    uv run --project . cms health
    uv run --project . cms BUILD
    uv run --project . cms SEND_FW
    uv run --project . cms TEST --mode default --feature beacon --verbose

run-test-custom:
    uv run --project . cms health
    uv run --project . cms BUILD
    uv run --project . cms SEND_FW
    uv run --project . cms TEST --mode default --feature beacon --config-name custom --verbose
    
run-test-diff:
    uv run --project . cms health
    uv run --project . cms BUILD --diff
    uv run --project . cms SEND_FW --diff
    uv run --project . cms TEST --mode diff --feature beacon --verbose
