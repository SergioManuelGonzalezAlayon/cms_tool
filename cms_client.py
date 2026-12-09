"""Client-side helpers for talking to one CMS bench daemon.

`cms_client.py` is the remote control surface used by developers, CI, or other
automation. It speaks the daemon protocol and leaves bench-local hardware
control to `cmsd.py` and `cms_bench.py`.
"""

from __future__ import annotations

import argparse
import ast
import base64
from datetime import datetime
import difflib
import hashlib
from html import escape as html_escape
import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from typing import Any, Callable
from tqdm import tqdm

from cms_colors import COLOR_CHOICES, ColorFormatter, color_formatter, state_role
from cms_output import (
    TestExecutionRenderer,
    create_console,
    print_bench_status,
    print_health_report,
    print_measurement_result,
    print_measurement_summary,
    print_saved_measurements,
    print_test_catalog,
)
from cms_diff_comparison import (
    ComparisonStatus,
    DifferentialPairingError,
    create_diff_comparison_report,
    pair_downloaded_differential_results,
    prepare_comparison_inputs,
    render_diff_comparison_table,
    write_diff_comparison_report,
    write_diff_excel_report,
)
from cms_protocol import (
    CMS_OBSERVATION_PROTOCOL_VERSION,
    Artifacts,
    BenchHealthReport,
    BenchIdentity,
    BenchState,
    BenchStatus,
    DetectedTargetIdentity,
    DifferentialFirmwareData,
    FirmwareImage,
    FirmwareData,
    FirmwareRoleImage,
    EventCursor,
    MeasurementEventPage,
    MeasurementMode,
    MeasurementRequest,
    MeasurementResult,
    MeasurementState,
    MeasurementSummary,
    ResultType,
    SuiteSelector,
    VariableFilter,
    artifact_from_dict,
    artifact_to_dict,
    bench_health_report_from_dict,
    canonicalize_target_device,
    measurement_request_from_dict,
    measurement_request_to_dict,
    measurement_result_from_dict,
    measurement_event_page_from_dict,
    measurement_summary_from_dict,
)
from cms_variable_filters import (
    parse_variable_filters,
    validate_variable_filters,
    variable_help_text,
)
from apps.sisdk_manager import (
    DEFAULT_OUTPUT_ROOT as SISDK_CACHE_ROOT,
    ArtifactoryError,
    list_builds,
    list_sdk_versions,
)
from utils.config_loader import (
    load_test_config,
    validate_test_config_data,
    validate_test_config_set_data,
)

CMS_CLIENT_CONFIG = "cms_client_config.json"
FW_DATA_FILENAME = "fw_data.json"
ARTIFACT_CACHE_SCHEMA_VERSION = 1
REQUIRED_CACHED_FIRMWARE_ROLES = frozenset(
    {"dut_dcdc", "dut_no_dcdc", "tester", "bootloader"}
)
FIRMWARE_CACHE_IMAGE_SUFFIXES = {".s37", ".hex"}

_MEASUREMENT_ID_TIMESTAMP_RE = re.compile(
    r"(?P<date>\d{8})T(?P<time>\d{6})(?:\d{1,6})?Z"
)


def _friendly_measurement_directory_name(measurement_id: str) -> str:
    """Make a retained measurement ID readable as a local directory name."""

    match = _MEASUREMENT_ID_TIMESTAMP_RE.search(measurement_id)
    if match is None:
        return measurement_id

    timestamp = datetime.strptime(
        f"{match.group('date')}{match.group('time')}",
        "%Y%m%d%H%M%S",
    ).strftime("%Y-%m-%d_%H-%M-%S")
    prefix = measurement_id[: match.start()].rstrip("-")
    suffix = measurement_id[match.end() :].lstrip("-")[:6]
    return "-".join(part for part in (prefix, timestamp, suffix) if part)


def _junit_duration(value: str) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _write_junit_html_report(
    xml_path: Path,
    *,
    output_path: Path | None = None,
) -> Path:
    """Render one JUnit XML report as a self-contained local HTML report."""

    root = ET.parse(xml_path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if not suites:
        raise RuntimeError(f"JUnit report contains no test suites: {xml_path}")

    records: list[tuple[ET.Element, ET.Element, str, str]] = []
    for suite in suites:
        for testcase in suite.findall(".//testcase"):
            status = "passed"
            if testcase.find("error") is not None:
                status = "error"
            elif testcase.find("failure") is not None:
                status = "failed"
            elif testcase.find("skipped") is not None:
                status = "skipped"
            records.append(
                (
                    suite,
                    testcase,
                    status,
                    testcase.attrib.get("name", "unnamed test"),
                )
            )

    totals = {
        "tests": len(records),
        "passed": sum(status == "passed" for _, _, status, _ in records),
        "failed": sum(status == "failed" for _, _, status, _ in records),
        "errors": sum(status == "error" for _, _, status, _ in records),
        "skipped": sum(status == "skipped" for _, _, status, _ in records),
        "duration": sum(
            _junit_duration(testcase.attrib.get("time", ""))
            for _, testcase, _, _ in records
        ),
    }
    report_title = xml_path.stem
    report_path = output_path or xml_path.with_suffix(".html")
    page: list[str] = [
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
        f"<title>{html_escape(report_title)} - JUnit report</title>",
        "<style>",
        ":root { color-scheme: light dark; font-family: system-ui, sans-serif; }",
        "body { margin: 0 auto; max-width: 1180px; padding: 2rem; line-height: 1.4; }",
        "h1 { margin-top: 0; }",
        ".summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: .75rem; margin: 1.5rem 0; }",
        ".card { border: 1px solid #8886; border-radius: .6rem; padding: .8rem 1rem; }",
        ".card strong { display: block; font-size: 1.5rem; }",
        ".suite { border: 1px solid #8886; border-radius: .6rem; margin: 1rem 0; overflow: hidden; }",
        ".suite > summary { cursor: pointer; padding: .8rem 1rem; font-weight: 700; background: #8882; }",
        ".test { border-top: 1px solid #8884; padding: .65rem 1rem; }",
        ".test > summary { cursor: pointer; }",
        ".status { display: inline-block; min-width: 4.5rem; margin-right: .5rem; font-weight: 700; }",
        ".passed .status { color: #2e9b55; }",
        ".failed .status, .error .status { color: #e05252; }",
        ".skipped .status { color: #c58b2b; }",
        ".duration { float: right; opacity: .75; }",
        "pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #8882; border-radius: .4rem; padding: .75rem; }",
        "small { opacity: .75; }",
        "</style></head><body>",
        f"<h1>{html_escape(report_title)}</h1>",
        "<p><small>Generated from JUnit XML by CMS Bench.</small></p>",
        "<section class=\"summary\">",
    ]
    for label, value in (
        ("Tests", totals["tests"]),
        ("Passed", totals["passed"]),
        ("Failed", totals["failed"]),
        ("Errors", totals["errors"]),
        ("Skipped", totals["skipped"]),
        ("Duration", f"{totals['duration']:.3f}s"),
    ):
        page.append(
            f"<div class=\"card\"><strong>{html_escape(str(value))}</strong>{label}</div>"
        )
    page.append("</section>")

    for suite in suites:
        suite_cases = [record for record in records if record[0] is suite]
        suite_name = suite.attrib.get("name", "unnamed suite")
        suite_failed = any(status in {"failed", "error"} for _, _, status, _ in suite_cases)
        suite_open = " open" if suite_failed else ""
        page.append(
            f"<details class=\"suite\"{suite_open}><summary>"
            f"{html_escape(suite_name)} ({len(suite_cases)} tests)</summary>"
        )
        for _, testcase, status, testcase_name in suite_cases:
            classname = testcase.attrib.get("classname", "")
            duration = _junit_duration(testcase.attrib.get("time", ""))
            test_label = f"{classname}::" if classname else ""
            test_open = " open" if status != "passed" else ""
            details: list[str] = []
            for child in testcase:
                child_name = child.tag.rsplit("}", 1)[-1]
                if child_name not in {"failure", "error", "system-out", "system-err"}:
                    continue
                text = "".join(child.itertext()).strip()
                if text:
                    details.append(
                        f"<p><strong>{html_escape(child_name)}</strong></p>"
                        f"<pre>{html_escape(text)}</pre>"
                    )
            page.append(
                f"<details class=\"test {status}\"{test_open}><summary>"
                f"<span class=\"status\">{status.upper()}</span>"
                f"{html_escape(test_label)}{html_escape(testcase_name)}"
                f"<span class=\"duration\">{duration:.3f}s</span></summary>"
                f"{''.join(details)}</details>"
            )
        page.append("</details>")

    page.append("</section></body></html>")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("".join(page), encoding="utf-8")
    return report_path


def _write_measurement_test_results_report(
    client: CMSClient,
    measurement_id: str,
) -> Path:
    """Render the campaign JUnit artifact as HTML without retaining its XML copy."""

    campaign_artifact = next(
        (
            artifact
            for artifact in client.list_measurement_artifacts(measurement_id)
            if Path(artifact.name.replace("\\", "/")).name.lower() == "campaign.xml"
            and (
                artifact.result_type is ResultType.PYTEST_JUNIT
                or Path(artifact.name.replace("\\", "/")).suffix.lower() == ".xml"
            )
        ),
        None,
    )
    if campaign_artifact is None:
        raise RuntimeError(
            f"campaign JUnit report is unavailable for measurement: {measurement_id}"
        )

    report_path = (
        Path("artifacts")
        / _friendly_measurement_directory_name(measurement_id)
        / "campaign.html"
    )
    with tempfile.TemporaryDirectory(prefix="cms-result-") as temp_dir:
        xml_path = client.download_artifact(
            measurement_id,
            campaign_artifact.name,
            Path(temp_dir),
        )
        return _write_junit_html_report(xml_path, output_path=report_path)
TERMINAL_MEASUREMENT_STATES = frozenset(
    {
        MeasurementState.PASSED,
        MeasurementState.FAILED,
        MeasurementState.CANCELLED,
        MeasurementState.REJECTED,
        MeasurementState.INTERRUPTED,
    }
)


class CMSCLIExitCode(IntEnum):
    """Stable process outcomes for scripts, developers, and future CI."""

    SUCCESS = 0
    TEST_FAILED = 1
    USAGE_ERROR = 2
    TEST_CANCELLED = 3
    TEST_REJECTED = 4
    CONNECTION_FAILURE = 5
    PROTOCOL_MISMATCH = 6
    CLIENT_ERROR = 7
    COMPARISON_DATA_FAILURE = 8
    THRESHOLD_REGRESSION = 9


class CMSClientError(RuntimeError):
    """Base class for classified CMS Client failures."""


class CMSConnectionError(CMSClientError):
    """The daemon could not be reached or stopped responding."""


class CMSProtocolMismatchError(CMSClientError):
    """The daemon response is incompatible with the client protocol."""


class CMSDaemonError(CMSClientError):
    """The daemon rejected or could not complete a valid client request."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(f"CMS daemon returned HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


@dataclass(slots=True)
class CMSBenchEndpointConfig:
    """One named CMS Bench daemon endpoint from client configuration."""

    scheme: str
    host: str
    port: int
    api_token: str
    timeout_s: float = 30.0

    @property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"


@dataclass(frozen=True, slots=True)
class CMSResolvedEndpoint:
    """One concrete Client endpoint selected for the current invocation."""

    base_url: str
    api_token: str
    timeout_s: float
    source: str


@dataclass(slots=True)
class CMSClientConfig:
    """Configuration needed for one remote CMS daemon client."""

    base_url: str = ""
    api_token: str = ""
    timeout_s: float = 30.0
    target: dict[str, str] | None = None
    artifactory: dict[str, str] | None = None
    build: dict[str, str] | None = None
    tools: dict[str, str] | None = None
    diff: dict[str, str] | None = None
    benches: dict[str, CMSBenchEndpointConfig] | None = None


@dataclass(frozen=True, slots=True)
class TargetIdentityComparison:
    """Comparison evidence for one detected Bench target and requested target."""

    detected_board: str
    requested_board: str
    detected_device_raw: str
    detected_device_canonical: str
    requested_device: str
    requested_device_canonical: str
    mismatches: tuple[str, ...]

    @property
    def matches(self) -> bool:
        return not self.mismatches


def compare_detected_target_identity(
    detected: DetectedTargetIdentity,
    *,
    requested_board: str,
    requested_device: str,
) -> TargetIdentityComparison:
    """Compare detected Bench hardware with build/firmware target metadata."""

    detected_board = detected.radio_board_part_number.strip().upper()
    expected_board = requested_board.strip().upper()
    detected_device = detected.canonical_target_device or canonicalize_target_device(
        detected.target_device
    )
    expected_device = canonicalize_target_device(requested_device)
    mismatches: list[str] = []
    if not expected_board:
        mismatches.append("requested board is missing")
    elif detected_board != expected_board:
        mismatches.append(f"board detected={detected.radio_board_part_number} requested={requested_board}")
    if not expected_device:
        mismatches.append("requested device is missing")
    elif detected_device != expected_device:
        mismatches.append(
            "device "
            f"detected_raw={detected.target_device} "
            f"detected_canonical={detected_device} "
            f"requested={requested_device} "
            f"requested_canonical={expected_device}"
        )
    return TargetIdentityComparison(
        detected_board=detected.radio_board_part_number,
        requested_board=requested_board,
        detected_device_raw=detected.target_device,
        detected_device_canonical=detected_device,
        requested_device=requested_device,
        requested_device_canonical=expected_device,
        mismatches=tuple(mismatches),
    )


def refresh_and_record_bench_target(
    client: CMSClient,
    config_path: str | Path,
) -> DetectedTargetIdentity:
    """Fetch fresh Bench identity and record it in the sole Client config file."""

    report = client.get_health()
    if report.state is BenchState.ERROR:
        raise RuntimeError(f"CMS Bench health failed before workflow action: {report.summary}")
    detected = report.detected_identity
    if detected is None:
        raise RuntimeError("CMS Bench health did not provide a detected DUT identity")

    path = Path(config_path)
    if not path.is_file():
        raise RuntimeError(f"CMS client config does not exist: {path}")
    config = _read_json_file(path)
    target = config.get("target")
    if target is None:
        target = {}
        config["target"] = target
    if not isinstance(target, dict):
        raise RuntimeError("cms_client_config.json target must be an object")
    target.update(
        {
            "board": detected.radio_board_part_number.lower(),
            "board_rev": detected.radio_board_revision,
            "device": detected.target_device,
            "device_canonical": detected.canonical_target_device,
            "radio_board_serial": detected.radio_board_serial_number,
            "dut_jlink_serial": detected.dut_jlink_serial,
            "vcom_supported": detected.vcom_supported,
        }
    )
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return detected


def record_last_measurement(
    config_path: str | Path,
    result: MeasurementResult,
    *,
    mode: MeasurementMode,
    feature: str,
    config_name: str,
    run_name: str,
    variable_filters: tuple[VariableFilter, ...],
    endpoint: str,
) -> None:
    """Persist the locally recoverable identity of an accepted measurement."""

    if not result.measurement_id:
        return
    path = Path(config_path)
    if not path.is_file():
        return
    config = _read_json_file(path)
    config["last_measurement"] = {
        "measurement_id": result.measurement_id,
        "mode": mode.value,
        "feature": feature,
        "config": config_name,
        "run_name": run_name,
        "variable_filters": [
            {"name": item.name, "value": item.value}
            for item in variable_filters
        ],
        "endpoint": endpoint,
        "submitted_at": datetime.utcnow().isoformat(),
    }
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def require_firmware_target_match(
    detected: DetectedTargetIdentity,
    firmware: FirmwareData,
) -> TargetIdentityComparison:
    """Reject firmware that does not match one fresh detected Bench target."""

    comparison = compare_detected_target_identity(
        detected,
        requested_board=firmware.board,
        requested_device=firmware.device,
    )
    if not comparison.matches:
        raise RuntimeError(
            "Firmware target does not match freshly detected CMS Bench target: "
            + "; ".join(comparison.mismatches)
        )
    return comparison


def require_fresh_firmware_target_match(
    client: CMSClient,
    config_path: str | Path,
    firmware: FirmwareData,
) -> TargetIdentityComparison:
    """Compatibility helper for callers that need to refresh before comparison."""

    return require_firmware_target_match(
        refresh_and_record_bench_target(client, config_path),
        firmware,
    )


def require_firmware_request_target_match(
    detected: DetectedTargetIdentity,
    request: MeasurementRequest,
) -> tuple[TargetIdentityComparison, ...]:
    """Validate normal firmware or each differential variant before staging."""

    variants: tuple[tuple[str, FirmwareData], ...]
    if request.differential_firmware is None:
        variants = (("firmware", request.firmware),)
    else:
        variants = (
            ("differential version1", request.differential_firmware.version1),
            ("differential version2", request.differential_firmware.version2),
        )
    comparisons: list[TargetIdentityComparison] = []
    mismatches: list[str] = []
    for variant_name, firmware in variants:
        comparison = compare_detected_target_identity(
            detected,
            requested_board=firmware.board,
            requested_device=firmware.device,
        )
        comparisons.append(comparison)
        mismatches.extend(f"{variant_name}: {item}" for item in comparison.mismatches)
    if mismatches:
        raise RuntimeError(
            "Firmware target does not match freshly detected CMS Bench target: "
            + "; ".join(mismatches)
        )
    return tuple(comparisons)


@dataclass(slots=True)
class MeasurementWatchState:
    """Reconnectable client-side cursor and latest structured summary."""

    measurement_id: str
    cursor: EventCursor = EventCursor()
    summary: MeasurementSummary | None = None

    def __post_init__(self) -> None:
        if not self.measurement_id:
            raise ValueError("measurement watch requires a measurement id")

    @property
    def is_terminal(self) -> bool:
        return (
            self.summary is not None
            and self.summary.state in TERMINAL_MEASUREMENT_STATES
        )


@dataclass(frozen=True, slots=True)
class MeasurementWatchUpdate:
    """One independently fetched summary and cursor-based event page."""

    requested_cursor: EventCursor
    summary: MeasurementSummary
    event_page: MeasurementEventPage
    console_truncated: bool = False


class CMSClient:
    """Remote client for one CMS bench daemon endpoint."""

    def __init__(
        self,
        base_url: str = "",
        api_token: str = "",
        timeout_s: float | None = None,
        config_path: str | Path = CMS_CLIENT_CONFIG,
    ):
        config = load_client_config(config_path)
        self.base_url = (base_url or config.base_url).rstrip("/")
        self.api_token = api_token or config.api_token
        self.timeout_s = config.timeout_s if timeout_s is None else timeout_s

    def get_health(self) -> BenchHealthReport:
        """Fetch the daemon health view for operator and CI checks."""
        return bench_health_report_from_dict(self._request_json("GET", "/health"))

    def get_status(self) -> BenchStatus:
        """Ask whether the bench is idle, busy, offline, or in error."""
        payload = self._request_json("GET", "/bench")
        identity_data = payload.get("identity", {})
        identity = BenchIdentity(
            bench_id=str(identity_data.get("bench_id", "")),
            board=str(identity_data.get("board", "")),
            device=str(identity_data.get("device", "")),
            hostname=str(identity_data.get("hostname", "")),
            profile=str(identity_data.get("profile", "bench-lite")),
        )
        return BenchStatus(
            identity=identity,
            state=BenchState(str(payload.get("bench_state", BenchState.ERROR.value))),
            active_measurement_id=payload.get("active_measurement_id"),
            detail=str(payload.get("startup_error", "")),
        )

    def list_tests(self) -> dict[str, Any]:
        """Return test modes and features advertised by the bench."""
        return self._request_json("GET", "/tests")

    def generate_full_sweep_configs(self, steps: int) -> dict[str, Any]:
        """Regenerate the selected bench's full-sweep config matrices."""
        if type(steps) is not int or steps < 1:
            raise ValueError("full_sweep_steps must be a positive integer")
        return self._request_json(
            "POST",
            "/configs/full-sweep/generate",
            {"full_sweep_steps": steps},
        )

    def submit_measurement(self, request: MeasurementRequest) -> MeasurementResult:
        """Send one measurement request to the daemon and receive an accepted/busy reply."""
        payload = self._request_json("POST", "/measurement", measurement_request_to_dict(request))
        return measurement_result_from_dict(payload)

    def send_firmware(self, request: MeasurementRequest) -> MeasurementResult:
        """Stage firmware and metadata on the remote bench."""
        payload = measurement_request_to_dict(request)
        payload["image_payloads"] = _local_firmware_payloads(request)
        try:
            payload = self._request_json("POST", "/firmware", payload)
        except CMSConnectionError as exc:
            if str(exc) != "CMS daemon request timed out":
                raise
            reconciled = self._reconcile_timed_out_firmware_stage(request)
            if reconciled is None:
                raise
            return reconciled
        return measurement_result_from_dict(payload)

    def _reconcile_timed_out_firmware_stage(
        self,
        request: MeasurementRequest,
    ) -> MeasurementResult | None:
        """Return a completed stage only when its request ID exactly matches the timed-out POST."""

        try:
            result = self.get_measurement(request.request_id)
        except CMSConnectionError:
            return None
        if result.measurement_id != request.request_id:
            return None
        if result.state in {
            MeasurementState.ACCEPTED,
            MeasurementState.FAILED,
            MeasurementState.REJECTED,
        }:
            return result
        return None

    def get_staged(self) -> dict[str, Any]:
        """Return the daemon's current normal and differential firmware stages."""

        return self._request_json("GET", "/staged")

    def run_test(
        self,
        mode: MeasurementMode,
        feature: str,
        config: str = "default",
        run_name: str = "",
        variable_filters: tuple[VariableFilter, ...] = (),
        upload_results_to_database: bool = True,
        debug_artifact_streaming: bool = False,
        custom_config_set_data: list[dict[str, Any]] | None = None,
        samples: int = 1,
    ) -> MeasurementResult:
        """Start a remote test using the most recently staged firmware."""

        if type(samples) is not int or samples < 1:
            raise ValueError("samples must be a positive integer")
        if mode is not MeasurementMode.DIFF and samples != 1:
            raise ValueError("--samples is only supported with --mode diff")
        if mode is MeasurementMode.DIFF:
            if config != "default":
                raise ValueError("differential sampling only supports the default config")
            if variable_filters:
                raise ValueError("differential sampling does not support variable filters")
            if custom_config_set_data is not None:
                raise ValueError("differential sampling does not support custom config sets")

        config_hash = ""
        custom_config_data = None
        is_custom_config_set = _is_custom_config_set_name(config)
        if is_custom_config_set:
            if feature.strip().lower() == "all":
                raise RuntimeError("CUSTOM config sets require one named BLE feature")
            if custom_config_set_data is None:
                raise RuntimeError("CUSTOM config set payload is required")
            try:
                validate_test_config_set_data(custom_config_set_data)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f"custom test config set is invalid: {exc}") from exc
        elif custom_config_set_data is not None:
            raise RuntimeError("custom config set payload requires config custom_set")
        if not is_custom_config_set and feature != "all" and not (
            mode is not MeasurementMode.DEFAULT and config == "default"
        ):
            if _is_mutable_custom_config_name(config):
                _, custom_config_data = _load_validated_local_test_config(feature, config)
            else:
                config_hash = _validate_local_test_config(feature, config)
        request = {
            "mode": mode.value,
            "feature": feature,
            "config": config,
            "config_hash": config_hash,
            "variable_filters": [
                {"name": item.name, "value": item.value}
                for item in variable_filters
            ],
            "run_name": run_name,
            "upload_results_to_database": upload_results_to_database,
            "debug_artifact_streaming": debug_artifact_streaming,
            "samples": samples,
        }
        if custom_config_data is not None:
            request["custom_config_data"] = custom_config_data
        if custom_config_set_data is not None:
            request["custom_config_set_data"] = custom_config_set_data
        payload = self._request_json(
            "POST",
            "/test",
            request,
        )
        return measurement_result_from_dict(payload)

    def get_measurement(self, measurement_id: str) -> MeasurementResult:
        """Fetch the current state and result summary for one submitted measurement."""
        return measurement_result_from_dict(self._request_json("GET", f"/measurement/{measurement_id}"))

    def get_active_measurement_id(self) -> str | None:
        """Discover the measurement currently controlled by the daemon."""

        payload = self._request_json("GET", _observation_path("/measurement/active"))
        _validate_observation_envelope(payload)
        measurement_id = payload.get("measurement_id")
        if measurement_id is None:
            return None
        if not isinstance(measurement_id, str) or not measurement_id:
            raise CMSProtocolMismatchError(
                "active measurement response contains an invalid measurement id"
            )
        return measurement_id

    def get_measurement_summary(self, measurement_id: str) -> MeasurementSummary:
        """Fetch concise authoritative test state for one measurement."""

        encoded_id = urllib.parse.quote(measurement_id, safe="")
        payload = self._request_json(
            "GET",
            _observation_path(f"/measurement/{encoded_id}/summary"),
        )
        _validate_observation_envelope(payload, measurement_id)
        try:
            return measurement_summary_from_dict(payload)
        except (TypeError, ValueError) as exc:
            raise CMSProtocolMismatchError(
                f"measurement summary response is invalid: {exc}"
            ) from exc

    def get_measurement_events(
        self,
        measurement_id: str,
        after_cursor: EventCursor = EventCursor(),
    ) -> MeasurementEventPage:
        """Fetch retained events strictly after the supplied client cursor."""

        encoded_id = urllib.parse.quote(measurement_id, safe="")
        path = _observation_path(
            f"/measurement/{encoded_id}/events",
            after=str(after_cursor.value),
        )
        payload = self._request_json("GET", path)
        _validate_observation_envelope(payload, measurement_id)
        try:
            page = measurement_event_page_from_dict(payload)
        except (TypeError, ValueError) as exc:
            raise CMSProtocolMismatchError(
                f"measurement event response is invalid: {exc}"
            ) from exc
        if page.next_cursor < after_cursor:
            raise CMSProtocolMismatchError(
                "measurement event response moved the cursor backwards"
            )
        if any(event.cursor <= after_cursor for event in page.events):
            raise CMSProtocolMismatchError(
                "measurement event response repeated an acknowledged cursor"
            )
        return page

    def list_measurement_artifacts(
        self,
        measurement_id: str,
        *,
        debug_persisted: bool = False,
    ) -> list[Artifacts]:
        """List RAM artifacts or the persisted debug bundle for one measurement."""

        encoded_id = urllib.parse.quote(measurement_id, safe="")
        payload = self._request_json(
            "GET",
            _observation_path(
                f"/measurement/{encoded_id}/artifacts",
                storage="debug" if debug_persisted else "runtime",
            ),
        )
        _validate_observation_envelope(payload, measurement_id)
        try:
            return [artifact_from_dict(artifact) for artifact in payload.get("artifacts", [])]
        except (TypeError, ValueError) as exc:
            raise CMSProtocolMismatchError(
                f"measurement artifact response is invalid: {exc}"
            ) from exc

    def list_saved_measurements(self) -> list[dict[str, Any]]:
        """List recoverable measurement directories retained by the bench."""

        payload = self._request_json(
            "GET",
            _observation_path("/artifacts/measurements"),
        )
        _validate_observation_envelope(payload)
        measurements = payload.get("measurements", [])
        if not isinstance(measurements, list):
            raise CMSProtocolMismatchError(
                "saved measurement response contains an invalid measurements list"
            )
        return [item for item in measurements if isinstance(item, dict)]

    def list_bench_artifacts(self, scope: str) -> list[dict[str, Any]]:
        """List files in one bench-local artifact scope."""

        encoded_scope = urllib.parse.quote(scope, safe="")
        payload = self._request_json(
            "GET",
            _observation_path(f"/bench/artifacts/{encoded_scope}"),
        )
        _validate_observation_envelope(payload)
        artifacts = payload.get("artifacts", [])
        if not isinstance(artifacts, list):
            raise CMSProtocolMismatchError(
                f"bench artifact response is invalid for scope: {scope}"
            )
        return [item for item in artifacts if isinstance(item, dict)]

    def download_bench_artifacts(
        self,
        scope: str,
        out_dir: Path,
    ) -> list[Path]:
        """Download one complete bench-local artifact scope."""

        artifacts = self.list_bench_artifacts(scope)
        if not artifacts:
            raise RuntimeError(f"bench artifact scope is empty or unavailable: {scope}")
        scope_dir = out_dir / scope
        return self._download_artifact_list(
            artifacts,
            scope_dir,
            description=scope,
        )

    def download_debug_measurement_tree(
        self,
        measurement_id: str,
        out_dir: Path,
    ) -> list[Path]:
        """Download every retained file for one measurement, including raw logs."""

        artifacts = self.list_measurement_artifacts(
            measurement_id,
            debug_persisted=True,
        )
        if not artifacts:
            raise RuntimeError(f"measurement has no retained artifacts: {measurement_id}")
        measurement_dir = (
            out_dir
            / "cmsd"
            / "measurements"
            / _friendly_measurement_directory_name(measurement_id)
        )
        return self._download_artifact_list(
            [artifact_to_dict(artifact) for artifact in artifacts],
            measurement_dir,
            description=f"debug {measurement_id}",
        )

    def download_debug_junit_artifacts(self, out_dir: Path) -> list[Path]:
        """Download only JUnit XML files from all retained debug measurements."""

        downloaded: list[Path] = []
        for measurement in self.list_saved_measurements():
            measurement_id = str(measurement.get("measurement_id", "")).strip()
            if not measurement_id:
                continue
            artifacts = self.list_measurement_artifacts(
                measurement_id,
                debug_persisted=True,
            )
            junit_artifacts = [
                artifact
                for artifact in artifacts
                if artifact.result_type is ResultType.PYTEST_JUNIT
                or Path(artifact.name.replace("\\", "/")).suffix.lower() == ".xml"
            ]
            if not junit_artifacts:
                continue
            measurement_dir = (
                out_dir
                / "cmsd"
                / "measurements"
                / _friendly_measurement_directory_name(measurement_id)
            )
            downloaded.extend(
                self._download_artifact_list(
                    [artifact_to_dict(artifact) for artifact in junit_artifacts],
                    measurement_dir,
                    description=f"junit {measurement_id}",
                )
            )
        if not downloaded:
            raise RuntimeError("no persisted debug JUnit artifacts are available")
        return downloaded

    def cancel_measurement(self, measurement_id: str) -> MeasurementResult:
        """Request cancellation for the active measurement when the daemon allows it."""
        return measurement_result_from_dict(
            self._request_json("POST", f"/measurement/{measurement_id}/cancel")
        )

    def cancel_active_test(self) -> MeasurementResult:
        """Request cancellation for the active measurement, if any."""
        return measurement_result_from_dict(self._request_json("POST", "/cancel"))

    def download_artifact(self, measurement_id: str, artifact_name: str, out_dir: Path) -> Path:
        """Copy one published result artifact from the daemon to the client host."""
        artifacts = self.list_measurement_artifacts(measurement_id)
        artifact = next((item for item in artifacts if item.name == artifact_name), None)
        if artifact is None:
            raise RuntimeError(f"artifact is not available: {artifact_name}")

        return self._download_artifact_payload(artifact_to_dict(artifact), out_dir)

    def download_measurement_artifacts(
        self,
        measurement_id: str,
        out_dir: Path,
        *,
        debug_persisted: bool = False,
    ) -> list[Path]:
        """Download the RAM artifacts or persisted debug bundle for one measurement."""

        artifacts = self.list_measurement_artifacts(
            measurement_id,
            debug_persisted=debug_persisted,
        )
        if not artifacts:
            raise RuntimeError(f"measurement has no published artifacts: {measurement_id}")
        return self._download_artifact_list(
            [artifact_to_dict(artifact) for artifact in artifacts],
            out_dir,
            description=measurement_id,
        )

    def _download_artifact_list(
        self,
        artifacts: list[dict[str, Any]],
        out_dir: Path,
        *,
        description: str,
    ) -> list[Path]:
        downloaded: list[Path] = []
        with tqdm(
            total=len(artifacts),
            desc=description,
            unit="file",
            dynamic_ncols=True,
            leave=False,
            file=sys.stderr,
        ) as progress:
            for artifact in artifacts:
                path = self._download_artifact_payload(artifact, out_dir)
                downloaded.append(path)
                name = Path(str(artifact.get("name", ""))).name
                progress.set_postfix_str(name[:48], refresh=False)
                progress.update(1)
        return downloaded

    def failed_tests(self, measurement_id: str) -> list[dict[str, str]]:
        """Return failed test identities from structured orchestrator results."""

        artifacts = self.list_measurement_artifacts(measurement_id)
        results_artifact = next(
            (
                artifact
                for artifact in artifacts
                if Path(artifact.name.replace("\\", "/")).name == "orchestrator_results.jsonl"
            ),
            None,
        )
        if results_artifact is None:
            raise RuntimeError(
                f"measurement has no structured job-result artifact: {measurement_id}"
            )
        with tempfile.TemporaryDirectory() as temp_dir:
            results_path = self._download_artifact_payload(
                artifact_to_dict(results_artifact),
                Path(temp_dir),
            )
            records = [
                json.loads(line)
                for line in results_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        return _failed_test_records_from_job_results(records)

    def download_last_artifacts(self, out_dir: Path) -> list[Path]:
        """Download every artifact from the last completed remote test."""
        payload = self._request_json("GET", "/artifacts/last")
        measurement_id = str(payload.get("measurement_id", ""))
        artifacts = payload.get("artifacts", [])
        if not measurement_id or not artifacts:
            raise RuntimeError("no completed test artifacts are available")

        saved: list[Path] = []
        for artifact in artifacts:
            name = str(artifact.get("name", ""))
            if not name:
                continue
            saved.append(self._download_artifact_payload(artifact, out_dir))
        return saved

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"

        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                response_body = response.read().decode("utf-8")
                try:
                    return json.loads(response_body)
                except json.JSONDecodeError as exc:
                    raise CMSProtocolMismatchError(
                        "CMS daemon returned invalid JSON"
                    ) from exc
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if _http_error_code(detail) == "incompatible_protocol":
                raise CMSProtocolMismatchError(
                    f"CMS daemon rejected the observation protocol: {detail}"
                ) from exc
            raise CMSDaemonError(exc.code, detail) from exc
        except urllib.error.URLError as exc:
            raise CMSConnectionError(f"CMS daemon is unreachable: {exc.reason}") from exc
        except TimeoutError as exc:
            raise CMSConnectionError("CMS daemon request timed out") from exc

    def _download_artifact_payload(self, artifact: dict[str, Any], out_dir: Path) -> Path:
        name = str(artifact.get("name", ""))
        out_dir.mkdir(parents=True, exist_ok=True)
        destination = out_dir / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        source_url = str(artifact.get("url", ""))
        source_path = str(artifact.get("path", ""))
        if source_path:
            local_source = Path(source_path)
            if local_source.is_absolute() and local_source.exists():
                try:
                    same_file = local_source.resolve() == destination.resolve()
                except OSError:
                    same_file = False
                if not same_file:
                    shutil.copy2(local_source, destination)
                    return destination
        try:
            if source_url.startswith("http://") or source_url.startswith("https://"):
                urllib.request.urlretrieve(source_url, destination)
                return destination
            if source_url.startswith("/"):
                with urllib.request.urlopen(
                    f"{self.base_url}{source_url}",
                    timeout=self.timeout_s,
                ) as response:
                    destination.write_bytes(response.read())
                return destination
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise CMSDaemonError(exc.code, detail) from exc
        except urllib.error.URLError as exc:
            raise CMSConnectionError(f"CMS artifact download failed: {exc.reason}") from exc
        except TimeoutError as exc:
            raise CMSConnectionError("CMS artifact download timed out") from exc
        raise RuntimeError(f"artifact has no downloadable location: {name}")


def _observation_path(path: str, **query: str) -> str:
    parameters = {
        **query,
        "protocol_version": str(CMS_OBSERVATION_PROTOCOL_VERSION),
    }
    return f"{path}?{urllib.parse.urlencode(parameters)}"


def _validate_observation_envelope(
    payload: dict[str, Any],
    expected_measurement_id: str | None = None,
) -> None:
    try:
        protocol_version = int(payload.get("protocol_version", 0))
    except (TypeError, ValueError) as exc:
        raise CMSProtocolMismatchError(
            "observation response contains an invalid protocol version"
        ) from exc
    if protocol_version != CMS_OBSERVATION_PROTOCOL_VERSION:
        raise CMSProtocolMismatchError(
            "CMS observation protocol mismatch: "
            f"client={CMS_OBSERVATION_PROTOCOL_VERSION}, daemon={protocol_version}"
        )
    if expected_measurement_id is None:
        return
    response_measurement_id = payload.get("measurement_id")
    if response_measurement_id != expected_measurement_id:
        raise CMSProtocolMismatchError(
            "observation response measurement id does not match the requested measurement"
        )


def _http_error_code(detail: str) -> str:
    try:
        payload = json.loads(detail)
    except (TypeError, json.JSONDecodeError):
        return ""
    error_detail = payload.get("detail", {}) if isinstance(payload, dict) else {}
    return str(error_detail.get("code", "")) if isinstance(error_detail, dict) else ""


def poll_measurement_watch(
    client: CMSClient,
    state: MeasurementWatchState,
) -> MeasurementWatchUpdate:
    """Fetch one summary and one event page, advancing state only on success."""

    requested_cursor = state.cursor
    summary = client.get_measurement_summary(state.measurement_id)
    event_page = client.get_measurement_events(state.measurement_id, requested_cursor)
    console_truncated = (
        event_page.truncated
        and event_page.oldest_retained_cursor.value > 0
        and requested_cursor.value < event_page.oldest_retained_cursor.value - 1
    )
    state.summary = summary
    state.cursor = event_page.next_cursor
    return MeasurementWatchUpdate(
        requested_cursor=requested_cursor,
        summary=summary,
        event_page=event_page,
        console_truncated=console_truncated,
    )


def watch_measurement(
    client: CMSClient,
    state: MeasurementWatchState,
    *,
    poll_interval_s: float = 1.0,
    on_summary: Callable[[MeasurementSummary], None] | None = None,
    on_events: Callable[[MeasurementEventPage], None] | None = None,
    on_truncation: Callable[[EventCursor], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> MeasurementWatchState:
    """Watch until terminal state while preserving cursor state for reconnect."""

    if poll_interval_s < 0:
        raise ValueError("watch poll interval cannot be negative")
    while True:
        update = poll_measurement_watch(client, state)
        if on_summary is not None:
            on_summary(update.summary)
        if update.console_truncated and on_truncation is not None:
            on_truncation(update.event_page.oldest_retained_cursor)
        if update.event_page.events and on_events is not None:
            on_events(update.event_page)
        if state.is_terminal:
            return state
        sleep(poll_interval_s)


def load_client_config(path: str | Path = CMS_CLIENT_CONFIG) -> CMSClientConfig:
    """Load client connection settings from persistent JSON config."""

    config_path = Path(path)
    if not config_path.exists():
        return CMSClientConfig(base_url=f"http://{platform.node()}:8000", api_token="silabs-cms")

    with config_path.open("r", encoding="utf-8") as config_file:
        config = json.load(config_file)

    daemon = config.get("daemon", {})
    host = str(daemon.get("host", config.get("host", platform.node())))
    port = int(daemon.get("port", config.get("port", 8000)))
    scheme = str(daemon.get("scheme", config.get("scheme", "http")))
    base_url = str(daemon.get("base_url", config.get("base_url", ""))).strip()
    if not base_url:
        base_url = f"{scheme}://{host}:{port}"

    benches: dict[str, CMSBenchEndpointConfig] = {}
    raw_benches = config.get("benches", {})
    if not isinstance(raw_benches, dict):
        raise ValueError("cms_client_config.json benches must be an object keyed by bench ID")
    for bench_id, raw_endpoint in raw_benches.items():
        if not isinstance(raw_endpoint, dict):
            raise ValueError(f"cms_client_config.json benches.{bench_id} must be an object")
        benches[str(bench_id)] = CMSBenchEndpointConfig(
            scheme=str(raw_endpoint.get("scheme", "http")),
            host=str(raw_endpoint.get("host", "")),
            port=int(raw_endpoint.get("port", 8000)),
            api_token=str(raw_endpoint.get("api_token", "")),
            timeout_s=float(raw_endpoint.get("timeout_s", daemon.get("timeout_s", 30.0))),
        )

    raw_artifactory = config.get("artifactory", {})
    if not isinstance(raw_artifactory, dict):
        raise ValueError("cms_client_config.json artifactory must be an object")

    return CMSClientConfig(
        base_url=base_url,
        api_token=str(daemon.get("api_token", config.get("api_token", "silabs-cms"))),
        timeout_s=float(daemon.get("timeout_s", config.get("timeout_s", 30.0))),
        target={str(key): str(value) for key, value in config.get("target", {}).items()},
        artifactory={str(key): str(value) for key, value in raw_artifactory.items()},
        build={str(key): str(value) for key, value in config.get("build", {}).items()},
        tools={str(key): str(value) for key, value in config.get("tools", {}).items()},
        diff={str(key): str(value) for key, value in config.get("diff", {}).items()},
        benches=benches,
    )


def resolve_client_endpoint(
    config: CMSClientConfig,
    *,
    base_url: str = "",
    api_token: str = "",
    bench_id: str = "",
    bench_ip: str = "",
) -> CMSResolvedEndpoint:
    """Resolve one endpoint without persisting a command-specific selection."""

    endpoint_selectors = [
        name
        for name, value in (("--base-url", base_url), ("--bench-id", bench_id), ("--bench-ip", bench_ip))
        if value
    ]
    if len(endpoint_selectors) > 1:
        raise ValueError("endpoint selectors cannot be combined: " + ", ".join(endpoint_selectors))

    if base_url:
        return CMSResolvedEndpoint(
            base_url=base_url.rstrip("/"),
            api_token=api_token or config.api_token,
            timeout_s=config.timeout_s,
            source="--base-url",
        )
    if bench_id:
        endpoint = (config.benches or {}).get(bench_id)
        if endpoint is None:
            raise ValueError(f"unknown CMS bench ID: {bench_id}")
        return CMSResolvedEndpoint(
            base_url=endpoint.base_url,
            api_token=api_token or endpoint.api_token,
            timeout_s=endpoint.timeout_s,
            source=f"bench ID {bench_id}",
        )
    if bench_ip:
        if "://" in bench_ip or "/" in bench_ip:
            raise ValueError("--bench-ip must be a host name or IP address, not a URL")
        parsed_default = urllib.parse.urlsplit(config.base_url)
        if not parsed_default.scheme or not parsed_default.hostname or parsed_default.port is None:
            raise ValueError("default daemon endpoint is invalid; cannot resolve --bench-ip")
        return CMSResolvedEndpoint(
            base_url=f"{parsed_default.scheme}://{bench_ip}:{parsed_default.port}",
            api_token=api_token or config.api_token,
            timeout_s=config.timeout_s,
            source="--bench-ip",
        )
    return CMSResolvedEndpoint(
        base_url=config.base_url,
        api_token=api_token or config.api_token,
        timeout_s=config.timeout_s,
        source="default daemon configuration",
    )


def _print_explicit_endpoint_selection(args: argparse.Namespace, client: CMSClient) -> None:
    """Show a one-shot endpoint choice without changing normal command output."""

    if args.base_url or args.bench_id or args.bench_ip:
        print(f"endpoint: {client.base_url}")


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must be non-negative")
    return parsed


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return parsed


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("value must be non-negative")
    return parsed


def _add_bench_endpoint_arguments(parser: argparse.ArgumentParser) -> None:
    """Add non-persistent bench selection options to one remote-workflow command."""

    parser.add_argument("--bench-id", default="", help="configured bench ID from the benches mapping")
    parser.add_argument("--bench-ip", default="", help="one-shot bench host name or IP address")


class CMSCLIArgumentParser(argparse.ArgumentParser):
    """Keep unknown-command errors concise while retaining argparse behavior."""

    command_names: tuple[str, ...] = ()

    def error(self, message: str) -> None:
        prefix = "argument command: invalid choice: "
        if message.startswith(prefix):
            command_repr = message[len(prefix) :].partition(" (choose from ")[0]
            try:
                command = ast.literal_eval(command_repr)
            except (SyntaxError, ValueError):
                command = command_repr.strip("'\"")
            if isinstance(command, str):
                matches = difflib.get_close_matches(
                    command.lower(), self.command_names, n=1, cutoff=0.6
                )
                error = f"unknown command {command!r}"
                if matches:
                    error += f". Did you mean {matches[0]!r}?"
                self.exit(2, f"{self.prog}: error: {error}\n")
        super().error(message)


def build_cli_parser() -> argparse.ArgumentParser:
    parser = CMSCLIArgumentParser(
        prog="cms",
        description="CMS bench client",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Normal workflow:\n"
            "  1. cms health\n"
            "  2. cms status\n"
            "  3. cms tests\n"
            "  4. cms BUILD\n"
            "  5. cms SEND_FW\n"
            "  6. cms TEST --mode default --feature beacon --config-name default --preview\n"
            "  7. cms TEST --mode default --feature beacon --config-name default --out-dir artifacts\n"
            "  8. cms WATCH <measurement_id> --cursor <last_cursor>\n"
            "  9. cms CANCEL\n"
            " 10. cms ARTIFACTS <measurement_id> --out-dir artifacts\n\n"
            "Differential workflow:\n"
            "  cms HEALTH\n"
            "  cms BUILD --diff\n"
            "  cms SEND_FW --diff\n"
        "  cms TEST --mode diff --feature beacon --verbose\n"
        "  cms CUSTOM --feature beacon --set advertiser.interval=100\n\n"
            "  cms RECIPES prints copy/paste command recipes for the common workflows.\n\n"
            "  cms EXIT_CODES documents stable script outcomes.\n\n"
            "  cms TROUBLESHOOT prints operator diagnostics for common failures.\n\n"
            "Use cms <command> --help for command-specific examples and next steps."
        ),
    )
    parser.add_argument("--config", default=CMS_CLIENT_CONFIG, help="client config JSON path")
    parser.add_argument("--base-url", default="", help="override daemon base URL")
    parser.add_argument("--api-token", default="", help="override daemon API token")
    parser.add_argument(
        "--color",
        choices=COLOR_CHOICES,
        default="auto",
        help="color human output: auto, always, or never",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    health = subparsers.add_parser(
        "health",
        aliases=["HEALTH"],
        help="show daemon and bench health",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Endpoint selection:\n"
            "  With no endpoint option, use the default daemon configuration.\n"
            "  --bench-id selects one configured benches entry.\n"
            "  --bench-ip makes a one-shot host/IP override using default daemon settings.\n"
            "  --base-url makes a one-shot complete URL override.\n"
            "  Use only one endpoint selector; conflicting selectors are rejected.\n"
            "  --api-token may override the selected endpoint token.\n\n"
            "Examples:\n"
            "  cms HEALTH --bench-id cms-bench-001\n"
            "  cms HEALTH --bench-ip 192.0.2.10\n"
            "  cms --base-url http://cms-bench-001:8000 HEALTH"
        ),
    )
    _add_color_argument(health)
    _add_bench_endpoint_arguments(health)
    health.add_argument(
        "--verbose",
        action="store_true",
        help="show every health diagnostic and its details",
    )
    status = subparsers.add_parser("status", help="show bench status")
    _add_color_argument(status)
    tests = subparsers.add_parser("tests", aliases=["TESTS"], help="list test modes and features")
    _add_color_argument(tests)
    config = subparsers.add_parser(
        "config",
        aliases=["CONFIG"],
        help="generate CMS Bench full-sweep configs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms CONFIG --full-sweep-steps 10\n"
            "  cms CONFIG --full-sweep-steps 10 --bench-id cms-bench-001\n\n"
            "This regenerates full-sweep config matrices on the selected bench."
        ),
    )
    _add_color_argument(config)
    _add_bench_endpoint_arguments(config)
    config.add_argument(
        "--full-sweep-steps",
        required=True,
        type=_positive_int,
        metavar="K",
        help="number of generated values per full-sweep parameter (positive integer)",
    )
    exit_codes = subparsers.add_parser(
        "exit_codes",
        aliases=["EXIT_CODES"],
        help="document stable CLI exit codes",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms EXIT_CODES\n\n"
            "Use these codes to distinguish a completed test failure from a "
            "connection failure, protocol mismatch, rejected request, or client usage error."
        ),
    )
    _add_color_argument(exit_codes)
    troubleshoot = subparsers.add_parser(
        "troubleshoot",
        aliases=["TROUBLESHOOT"],
        help="print troubleshooting guidance for common CMS Client failures",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Topics:\n"
            "  health\n"
            "  hardware-mappings\n"
            "  firmware\n"
            "  configs\n"
            "  daemon\n"
            "  truncated-output\n"
            "  stalled-setup\n"
            "  artifacts\n\n"
            "Example:\n"
            "  cms TROUBLESHOOT --topic health"
        ),
    )
    _add_color_argument(troubleshoot)
    troubleshoot.add_argument(
        "--topic",
        default="all",
        choices=[
            "all",
            "health",
            "hardware-mappings",
            "firmware",
            "configs",
            "daemon",
            "truncated-output",
            "stalled-setup",
            "artifacts",
        ],
        help="show one troubleshooting topic instead of all topics",
    )

    build = subparsers.add_parser(
        "build",
        aliases=["BUILD"],
        help="build local firmware with SLC config",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms BUILD\n\n"
            "Next:\n"
            "  Run cms SEND_FW to stage the built firmware on the bench."
        ),
    )
    _add_color_argument(build)
    build.add_argument("targets", nargs="*", help="optional SDK app, device profile, or bootloader target")
    build.add_argument("--action", default="build", choices=["generate", "upgrade", "build", "rebuild"])
    build.add_argument(
        "--clean",
        action="store_true",
        help=(
            "nuke the configured build root (default: .fw_build), including firmware outputs "
            "and the SiSDK cache there; prompts [n/Y]"
        ),
    )
    build.add_argument("--sdk-package-path", default="", help="override unpacked SiSDK package path")
    build.add_argument("--sisdk-version", default="", help="override SiSDK release or installed package version")
    build.add_argument("--build-number", "-bn", default="", help="override Artifactory build number")
    build.add_argument("--device", default="", help="select one configured app profile")
    build.add_argument(
        "--artifactory",
        action="store_true",
        help=(
            "use Artifactory SDK builds configured in cms_client_config.json; "
            "--diff requires a release and build number for each variant"
        ),
    )
    build.add_argument("--build-root", default="", help="override firmware build root")
    build.add_argument(
        "--diff",
        action="store_true",
        help=(
            "build version1 and version2 SiSDK packages in isolated diff roots"
        ),
    )
    build.add_argument("--sisdkv1", default="", help="SiSDK release for differential variant version1")
    build.add_argument("--v1build", default="", help="Artifactory build number for differential variant version1")
    build.add_argument("--sisdkv2", "--sisdk2", dest="sisdkv2", default="", help="SiSDK release for differential variant version2")
    build.add_argument("--v2build", default="", help="Artifactory build number for differential variant version2")
    _add_bench_endpoint_arguments(build)

    send_fw = subparsers.add_parser(
        "send_fw",
        aliases=["SEND_FW"],
        help="send firmware and metadata to the bench",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  cms SEND_FW\n"
            "  cms SEND_FW --diff\n\n"
            "Defaults:\n"
            "  Firmware and sl_bt.xapi are discovered from the configured build root, or select an SDK cache build with --sisdk-version and --build-number.\n\n"
            "Next:\n"
            "  Run cms TEST --mode default --feature beacon --config-name default --preview before starting a test.\n"
            "  After cms SEND_FW --diff, run cms TEST --mode diff --feature beacon --verbose."
        ),
    )
    _add_color_argument(send_fw)
    _add_bench_endpoint_arguments(send_fw)
    send_fw.add_argument("--request-json", help="load the full firmware request from JSON")
    send_fw.add_argument(
        "--diff",
        action="store_true",
        help="stage the version1/version2 firmware pair from diff_fw_data.json",
    )
    send_fw.add_argument("--request-id", default="", help="firmware staging id")
    send_fw.add_argument("--dut-image", default="", help="DUT firmware path or URL")
    send_fw.add_argument("--tester-image", default="", help="tester firmware path or URL")
    send_fw.add_argument("--bootloader-image", default="", help="bootloader firmware path or URL")
    send_fw.add_argument("--dut-sha256", default="", help="expected DUT firmware SHA-256")
    send_fw.add_argument("--tester-sha256", default="", help="expected tester firmware SHA-256")
    send_fw.add_argument("--bootloader-sha256", default="", help="expected bootloader firmware SHA-256")
    send_fw.add_argument("--board", default="", help="target board id")
    send_fw.add_argument("--device", default="", help="target device id")
    send_fw.add_argument("--git-commit", default="", help="firmware source commit")
    send_fw.add_argument(
        "--sisdk-version",
        default="",
        help="SiSDK release to select from the artifact cache (YYYY.MM)",
    )
    send_fw.add_argument(
        "--build-number",
        "-bn",
        default="",
        help="numeric SiSDK build to select from the artifact cache",
    )
    send_fw.add_argument("--sisdk-commit", default="", help="SiSDK commit")
    send_fw.add_argument(
        "--build-root",
        default="",
        help="override firmware build root; unavailable with SDK cache selectors",
    )
    send_fw.add_argument("--requested-by", default="", help="request owner")

    staged = subparsers.add_parser(
        "staged",
        aliases=["STAGED"],
        help="show the current normal and differential firmware stages",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Read-only view:\n"
            "  cms STAGED\n\n"
            "Shows the one current normal stage and the one current differential stage, if present."
        ),
    )
    _add_color_argument(staged)
    _add_bench_endpoint_arguments(staged)

    test = subparsers.add_parser(
        "test",
        aliases=["TEST"],
        help="run a remote test with staged firmware",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms TEST --mode default --feature beacon --config-name default --preview\n"
            "  cms TEST -m default -f beacon --config-name default --out-dir artifacts\n"
            "  cms TEST --mode default --feature beacon --config-name dcdc --preview\n"
            "  cms TEST --mode full_sweep --feature beacon --variable phy=2m --preview\n"
            "  cms TEST -m full_sweep -f beacon --variable phy=2m --variable dcdc=On --out-dir artifacts\n\n"
            "  cms TEST --mode diff --feature beacon --verbose\n\n"
            "Required options:\n"
            "  --mode, -m      default, full_sweep, or diff\n"
            "  --feature, -f  BLE feature name such as beacon, or all\n\n"
            "Database policy:\n"
            "  all runs upload results to the configured database.\n\n"
            "Variable filters:\n"
            "  Use --variable name=value to target generated configs by parameter.\n"
            "  Names and values come from the selected feature's parameters.json.\n"
            "  For beacon today, parameters.json declares phy values coded, 1m, 2m.\n"
            "  Run --preview to print accepted variable names and values before testing.\n\n"
            "Defaults:\n"
            "  --config-name default\n"
            "  --out-dir artifacts\n"
            "  --poll-interval 1.0\n\n"
            "Next:\n"
            "  The command watches automatically. Reattach later with cms WATCH <measurement_id>."
        ),
    )
    _add_color_argument(test)
    _add_bench_endpoint_arguments(test)
    test.add_argument(
        "--mode",
        "-m",
        required=True,
        choices=[
            MeasurementMode.DEFAULT.value,
            MeasurementMode.FULL_SWEEP.value,
            MeasurementMode.DIFF.value,
        ],
    )
    test.add_argument(
        "--feature",
        "-f",
        required=True,
        help="BLE feature name, or all to select every available feature",
    )
    test.add_argument("--config-name", default="default", help="test config")
    test.add_argument(
        "--samples",
        type=int,
        default=None,
        metavar="N",
        help="number of measurements per differential job (positive integer; default: 1)",
    )
    test.add_argument(
        "--variable",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help=(
            "filter generated configs by a parameter declared in parameters.json; "
            "repeat to intersect filters"
        ),
    )
    test.add_argument(
        "--run-name",
        dest="run_name",
        default="",
        help="human-readable test run name",
    )
    test.add_argument(
        "--upload-results-to-database",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="upload completed results to the configured database (default: enabled)",
    )
    test.add_argument("--out-dir", default="artifacts", help="local artifact root")
    test.add_argument(
        "--debug",
        action="store_true",
        help="retrieve completed test result artifacts while the measurement is running",
    )
    test.add_argument(
        "--preview",
        action="store_true",
        help="show exactly what test would be submitted without starting it",
    )
    test.add_argument(
        "--verbose",
        action="store_true",
        help="show live stdout, stderr, and lifecycle events",
    )
    test.add_argument(
        "--poll-interval",
        type=_non_negative_float,
        default=1.0,
        help="seconds between observation polls",
    )
    custom = subparsers.add_parser(
        "custom",
        aliases=["CUSTOM"],
        help="run a feature's custom.json or a validated set of custom configs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms CUSTOM --feature beacon --set advertiser.interval=100\n"
            "  cms CUSTOM --feature beacon --config-set custom_set\n"
            "  cms CUSTOM --feature beacon --set advertiser.phy=2m --set hw.supply_v=3.3 --verbose\n\n"
            "Values are parsed as JSON when possible; unquoted text is stored as a string.\n"
            "A config set validates every JSON before the set is submitted to the selected Bench.\n"
            "Use cms TEST --mode default --feature beacon --config-name custom to rerun it without edits."
        ),
    )
    _add_color_argument(custom)
    _add_bench_endpoint_arguments(custom)
    custom.add_argument("--feature", "-f", required=True, help="BLE feature whose custom config will run")
    custom_source = custom.add_mutually_exclusive_group(required=True)
    custom_source.add_argument(
        "--set",
        action="append",
        metavar="PATH=VALUE",
        help="replace an existing custom.json value using a dotted object path; repeat as needed",
    )
    custom_source.add_argument(
        "--config-set",
        metavar="DIRECTORY",
        help="run all JSON configs beneath tests/configs/ble/<feature>/<DIRECTORY>",
    )
    custom.add_argument(
        "--mode",
        "-m",
        choices=[
            MeasurementMode.DEFAULT.value,
            MeasurementMode.FULL_SWEEP.value,
            MeasurementMode.DIFF.value,
        ],
        default=MeasurementMode.DEFAULT.value,
        help="measurement mode for the custom config run (default: default)",
    )
    custom.add_argument("--run-name", default="", help="human-readable test run name")
    custom.add_argument(
        "--upload-results-to-database",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="upload completed results to the configured database (default: enabled)",
    )
    custom.add_argument("--out-dir", default="artifacts", help="local artifact root")
    custom.add_argument(
        "--debug",
        action="store_true",
        help="retrieve completed test result artifacts while the measurement is running",
    )
    custom.add_argument(
        "--verbose",
        action="store_true",
        help="show live stdout, stderr, and lifecycle events",
    )
    custom.add_argument(
        "--poll-interval",
        type=_non_negative_float,
        default=1.0,
        help="seconds between observation polls",
    )
    measurement = subparsers.add_parser(
        "measurement",
        help="show measurement status",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms measurement <measurement_id>\n\n"
            "Next:\n"
            "  Use cms WATCH <measurement_id> to follow a running measurement."
        ),
    )
    _add_color_argument(measurement)
    measurement.add_argument("measurement_id")

    result = subparsers.add_parser(
        "result",
        aliases=["RESULT"],
        help="show the concise result summary for a measurement",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  cms RESULT --summary\n"
            "  cms RESULT --id <measurement_id> --summary\n"
            "  cms RESULT --test-results\n"
            "  cms RESULT --id <measurement_id> --summary --test-results\n\n"
            "Defaults:\n"
            "  --id omitted uses last_measurement.measurement_id from the client config.\n"
            "  With no output option, RESULT prints the summary."
        ),
    )
    _add_color_argument(result)
    result.add_argument(
        "--id",
        dest="measurement_id",
        default="",
        metavar="MEASUREMENT_ID",
        help="measurement to inspect; defaults to the last measurement saved in client config",
    )
    result.add_argument(
        "--summary",
        action="store_true",
        help="print the concise test summary to stdout",
    )
    result.add_argument(
        "--test-results",
        action="store_true",
        help="create an HTML report from the measurement campaign JUnit XML",
    )

    watch = subparsers.add_parser(
        "watch",
        aliases=["WATCH"],
        help="attach to an active or explicit measurement",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  cms WATCH\n"
            "  cms WATCH --reconnect\n"
            "  cms WATCH <measurement_id> --cursor 0\n"
            "  cms WATCH <measurement_id> --cursor <last_cursor> --verbose\n\n"
            "Defaults:\n"
            "  measurement_id omitted means attach to the active measurement.\n"
            "  --reconnect resumes the last submitted measurement recorded locally.\n"
            "  --cursor 0 starts from the beginning of retained events.\n"
            "  --poll-interval 1.0\n\n"
            "Next:\n"
            "  After completion, run cms ARTIFACTS <measurement_id> --out-dir artifacts."
        ),
    )
    _add_color_argument(watch)
    watch.add_argument("measurement_id", nargs="?", default="")
    watch.add_argument(
        "--reconnect",
        action="store_true",
        help="resume the last submitted measurement recorded in cms_client_config.json",
    )
    watch.add_argument(
        "--cursor",
        type=_non_negative_int,
        default=0,
        help="resume after this previously acknowledged event cursor",
    )
    watch.add_argument(
        "--verbose",
        action="store_true",
        help="show live stdout, stderr, and lifecycle events",
    )
    watch.add_argument(
        "--poll-interval",
        type=_non_negative_float,
        default=1.0,
        help="seconds between observation polls",
    )

    cancel = subparsers.add_parser(
        "cancel",
        aliases=["CANCEL"],
        help="cancel the active test",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms CANCEL\n\n"
            "Scope:\n"
            "  Requests cancellation of the active measurement on the bench.\n\n"
            "Next:\n"
            "  Run cms WATCH to observe the final cancelled state."
        ),
    )
    _add_color_argument(cancel)

    artifacts = subparsers.add_parser(
        "artifacts",
        aliases=["ARTIFACTS"],
        help="list or download artifacts from the CMS Bench",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms ARTIFACTS <measurement_id> --out-dir artifacts\n"
            "  cms ARTIFACTS --debug --out-dir artifacts  # saved debug bundle\n"
            "  cms ARTIFACTS --list\n"
            "  cms ARTIFACTS --debug --get all --out-dir artifacts\n"
            "  cms ARTIFACTS --debug --get junit --html --out-dir artifacts\n"
            "  cms ARTIFACTS --debug --get <measurement_id> --out-dir artifacts\n"
            "  cms ARTIFACTS --get-results ble --out-dir artifacts\n\n"
            "Arguments:\n"
            "  measurement_id   explicit measurement whose artifacts should be downloaded\n\n"
            "  --list            list recoverable measurement IDs\n"
            "  --get TARGET      download all CMSD/orchestrator, JUnit, or one debug measurement\n"
            "  --html            render downloaded JUnit XML as local HTML reports\n"
            "  --get-results P   download artifacts/<P> from the bench\n\n"
            "Defaults:\n"
            "  --out-dir artifacts\n\n"
            "Next:\n"
            "  Inspect the downloaded result JSON, JUnit XML, logs, and measurement artifacts."
        ),
    )
    _add_color_argument(artifacts)
    artifacts.add_argument(
        "measurement_id",
        nargs="?",
        default="",
        help="measurement id; omit to use the saved ongoing debug measurement",
    )
    artifacts.add_argument("--out-dir", default="artifacts")
    artifacts.add_argument(
        "--debug",
        action="store_true",
        help="download the saved debug measurement's persistent artifact bundle",
    )
    artifacts.add_argument(
        "--list",
        action="store_true",
        help="list recoverable measurement IDs retained by the bench",
    )
    artifacts.add_argument(
        "--get",
        default="",
        metavar="TARGET",
        help="download all bench debug scopes, JUnit reports, or one debug measurement ID",
    )
    artifacts.add_argument(
        "--html",
        action="store_true",
        help="render downloaded JUnit XML as local HTML reports; requires --get junit",
    )
    artifacts.add_argument(
        "--get-results",
        dest="get_results",
        default="",
        metavar="PROTOCOL",
        help="download the bench artifacts/<PROTOCOL> tree",
    )

    failed = subparsers.add_parser(
        "failed",
        aliases=["FAILED"],
        help="show failed test identities and rerun commands",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  cms FAILED <measurement_id>\n"
            "  cms FAILED <measurement_id> --json\n\n"
            "Source:\n"
            "  Uses structured orchestrator_results.jsonl records when available.\n\n"
            "Next:\n"
            "  Use the printed rerun command for each failed config."
        ),
    )
    _add_color_argument(failed)
    failed.add_argument("measurement_id")
    failed.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="emit machine-readable failed-test records",
    )

    recipes = subparsers.add_parser(
        "recipes",
        aliases=["RECIPES"],
        help="print copy/paste recipes for common CMS workflows",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Focused workflows:\n"
            "  default config\n"
            "  exact named config\n"
            "  attach or reconnect from a cursor\n"
            "  cancel the active measurement\n"
            "  download artifacts by explicit measurement ID\n\n"
            "Example:\n"
            "  cms RECIPES --feature beacon --config-name dcdc --measurement-id <id>"
        ),
    )
    _add_color_argument(recipes)
    recipes.add_argument("--feature", default="beacon", help="feature used in TEST examples")
    recipes.add_argument("--config-name", default="dcdc", help="named config used in exact-config examples")
    recipes.add_argument("--measurement-id", default="<measurement_id>", help="measurement ID used in WATCH and ARTIFACTS examples")
    recipes.add_argument("--cursor", type=_non_negative_int, default=0, help="cursor used in reconnect examples")
    recipes.add_argument("--out-dir", default="artifacts", help="artifact output directory used in examples")
    command_names: list[str] = []
    seen_parsers: set[int] = set()
    for name, command_parser in subparsers.choices.items():
        parser_id = id(command_parser)
        if parser_id in seen_parsers:
            continue
        seen_parsers.add(parser_id)
        command_names.append(name)
    parser.command_names = tuple(command_names)
    return parser


def _add_color_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--color",
        choices=COLOR_CHOICES,
        default=argparse.SUPPRESS,
        help="color human output: auto, always, or never",
    )


def _measurement_exit_code(
    state: MeasurementState | None,
) -> CMSCLIExitCode:
    return {
        MeasurementState.PASSED: CMSCLIExitCode.SUCCESS,
        MeasurementState.FAILED: CMSCLIExitCode.TEST_FAILED,
        MeasurementState.CANCELLED: CMSCLIExitCode.TEST_CANCELLED,
        MeasurementState.REJECTED: CMSCLIExitCode.TEST_REJECTED,
        MeasurementState.INTERRUPTED: CMSCLIExitCode.CLIENT_ERROR,
    }.get(state, CMSCLIExitCode.CLIENT_ERROR)


def _requested_color_mode(argv: list[str] | None) -> str:
    arguments = list(sys.argv[1:] if argv is None else argv)
    for index, argument in enumerate(arguments):
        if argument.startswith("--color="):
            return argument.split("=", 1)[1]
        if argument == "--color" and index + 1 < len(arguments):
            return arguments[index + 1]
    return "auto"


def _print_cli_error(error: object, color_mode: str = "auto") -> None:
    colors = color_formatter(color_mode, stream=sys.stderr)
    print(colors.color(str(error), "error"), file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    color_mode = _requested_color_mode(argv)
    try:
        return int(_main(argv))
    except CMSConnectionError as exc:
        _print_cli_error(exc, color_mode)
        return int(CMSCLIExitCode.CONNECTION_FAILURE)
    except CMSProtocolMismatchError as exc:
        _print_cli_error(exc, color_mode)
        return int(CMSCLIExitCode.PROTOCOL_MISMATCH)
    except CMSDaemonError as exc:
        _print_cli_error(exc, color_mode)
        return int(CMSCLIExitCode.CLIENT_ERROR)
    except (OSError, RuntimeError, ValueError) as exc:
        _print_cli_error(exc, color_mode)
        return int(CMSCLIExitCode.CLIENT_ERROR)


def _main(argv: list[str] | None = None) -> int:
    args = build_cli_parser().parse_args(argv)
    if args.command in {"send_fw", "SEND_FW"}:
        args._send_fw_cache_selection = _resolve_send_fw_cache_selection(args)
    colors = color_formatter(args.color)
    if args.command in {"custom", "CUSTOM"} and args.config_set:
        args.custom_config_set_data = _load_validated_local_custom_config_set(
            args.feature,
            args.config_set,
        )
    client_config = load_client_config(args.config)
    if args.command in {"build", "BUILD"} and args.clean:
        return _confirm_and_clean_build_root(args, client_config)

    uses_resolved_endpoint = (
        args.command == "health"
        or args.command in {"send_fw", "SEND_FW", "test", "TEST", "custom", "CUSTOM"}
        or args.command in {"config", "CONFIG"}
        or args.command in {"build", "BUILD"}
    )
    if uses_resolved_endpoint:
        endpoint = resolve_client_endpoint(
            client_config,
            base_url=args.base_url,
            api_token=args.api_token,
            bench_id=args.bench_id,
            bench_ip=args.bench_ip,
        )
        client = CMSClient(
            base_url=endpoint.base_url,
            api_token=endpoint.api_token,
            timeout_s=endpoint.timeout_s,
            config_path=args.config,
        )
    else:
        client = CMSClient(base_url=args.base_url, api_token=args.api_token, config_path=args.config)

    if args.command == "health":
        report = client.get_health()
        console = create_console(args.color)
        print_health_report(report, verbose=args.verbose, console=console)
        _print_explicit_endpoint_selection(args, client)
        return (
            CMSCLIExitCode.SUCCESS
            if report.state is not BenchState.ERROR
            else CMSCLIExitCode.CLIENT_ERROR
        )

    if args.command == "status":
        status = client.get_status()
        print_bench_status(status, color_mode=args.color)
        return (
            CMSCLIExitCode.SUCCESS
            if status.state is not BenchState.ERROR
            else CMSCLIExitCode.CLIENT_ERROR
        )

    if args.command in {"tests", "TESTS"}:
        payload = client.list_tests()
        print_test_catalog(payload, color_mode=args.color)
        return CMSCLIExitCode.SUCCESS

    if args.command in {"config", "CONFIG"}:
        _print_explicit_endpoint_selection(args, client)
        payload = client.generate_full_sweep_configs(args.full_sweep_steps)
        print(f"full_sweep_steps: {payload['full_sweep_steps']}")
        for feature in payload["features"]:
            print(f"{feature['feature']}: {feature['full_sweep_count']}")
        print(f"total_full_sweep_count: {payload['total_full_sweep_count']}")
        return CMSCLIExitCode.SUCCESS

    if args.command in {"exit_codes", "EXIT_CODES"}:
        _print_exit_codes()
        return CMSCLIExitCode.SUCCESS

    if args.command in {"troubleshoot", "TROUBLESHOOT"}:
        _print_troubleshooting(args.topic)
        return CMSCLIExitCode.SUCCESS

    if args.command in {"build", "BUILD"}:
        _print_explicit_endpoint_selection(args, client)
        detected = refresh_and_record_bench_target(client, args.config)
        print(
            "recorded_bench_target: "
            f"{detected.radio_board_part_number} {detected.target_device}"
        )
        return (
            CMSCLIExitCode.SUCCESS
            if _run_local_build(args, args.config) == 0
            else CMSCLIExitCode.CLIENT_ERROR
        )

    if args.command in {"send_fw", "SEND_FW"}:
        _print_explicit_endpoint_selection(args, client)
        detected = refresh_and_record_bench_target(client, args.config)
        client_config = load_client_config(args.config)
        request = _request_from_send_fw_args(args, client_config)
        require_firmware_request_target_match(detected, request)
        result = client.send_firmware(request)
        _print_measurement_result(result, colors=colors)
        if result.state is MeasurementState.REJECTED:
            return CMSCLIExitCode.TEST_REJECTED
        return (
            CMSCLIExitCode.CLIENT_ERROR
            if result.state is MeasurementState.FAILED
            else CMSCLIExitCode.SUCCESS
        )

    if args.command in {"staged", "STAGED"}:
        _print_explicit_endpoint_selection(args, client)
        _print_staged_firmware(client.get_staged())
        return CMSCLIExitCode.SUCCESS

    if args.command == "measurement":
        _print_measurement_result(client.get_measurement(args.measurement_id), colors=colors)
        return CMSCLIExitCode.SUCCESS

    if args.command in {"result", "RESULT"}:
        measurement_id = _resolve_result_measurement_id(
            args.measurement_id,
            config_path=args.config,
        )
        summary = client.get_measurement_summary(measurement_id)
        if args.summary or not args.test_results:
            _print_measurement_summary(summary, colors=colors)
        if args.test_results:
            report_path = _write_measurement_test_results_report(
                client,
                measurement_id,
            )
            print(f"test_results_html: {report_path}")
        return _measurement_exit_code(summary.state)

    if args.command in {"watch", "WATCH"}:
        measurement_id = _resolve_watch_measurement_id(
            client,
            args.measurement_id,
            reconnect=args.reconnect,
            config_path=args.config,
        )
        state = _watch_remote_measurement(
            client,
            measurement_id,
            after_cursor=EventCursor(args.cursor),
            verbose=args.verbose,
            poll_interval_s=args.poll_interval,
            colors=colors,
        )
        return _measurement_exit_code(
            state.summary.state if state.summary is not None else None
        )

    if args.command in {"test", "TEST"}:
        _print_explicit_endpoint_selection(args, client)
        if args.samples is not None:
            if args.samples < 1:
                raise RuntimeError("--samples must be a positive integer")
            if args.mode != MeasurementMode.DIFF.value:
                raise RuntimeError("--samples is only supported with --mode diff")
        variable_filters = parse_variable_filters(args.variable)
        if args.mode == MeasurementMode.DIFF.value:
            if args.config_name != "default":
                raise RuntimeError("differential sampling only supports the default config")
            if variable_filters:
                raise RuntimeError("differential sampling does not support variable filters")
        if args.feature == "all" and args.config_name != "default":
            raise RuntimeError("--feature all only supports the default config")
        if args.feature == "all" and variable_filters:
            raise RuntimeError("--feature all cannot be combined with --variable")
        if variable_filters:
            validate_variable_filters(_local_parameters_path(args.feature), variable_filters)
        if args.preview:
            _print_test_preview(args, variable_filters)
            return CMSCLIExitCode.SUCCESS
        return _run_test_feature(client, args, variable_filters, colors)

    if args.command in {"custom", "CUSTOM"}:
        _print_explicit_endpoint_selection(args, client)
        if args.config_set:
            print(
                f"validated {len(args.custom_config_set_data)} configs from "
                f"tests/configs/ble/{args.feature}/{args.config_set}"
            )
            args.config_name = "custom_set"
        else:
            path = update_custom_test_config(args.feature, args.set)
            print(path)
            args.config_name = "custom"
        return _run_test_feature(client, args, (), colors)

    if args.command in {"cancel", "CANCEL"}:
        result = client.cancel_active_test()
        _print_measurement_result(result, colors=colors, show_progress=False)
        if result.measurement_id:
            summary = client.get_measurement_summary(result.measurement_id)
            if summary.counts.total:
                _print_measurement_summary(
                    summary,
                    colors=colors,
                    show_header=False,
                    show_failed_tests=False,
                )
            else:
                print("tests: progress unavailable (test plan not available yet)")
        if result.state is MeasurementState.REJECTED:
            return CMSCLIExitCode.TEST_REJECTED
        return (
            CMSCLIExitCode.CLIENT_ERROR
            if result.state is MeasurementState.FAILED
            else CMSCLIExitCode.SUCCESS
        )

    if args.command in {"artifacts", "ARTIFACTS"}:
        if args.html and (not args.get or args.get.strip().lower() != "junit"):
            raise RuntimeError("ARTIFACTS --html requires --get junit")

        if args.list:
            if args.measurement_id or args.get or args.get_results or args.debug:
                raise RuntimeError("ARTIFACTS --list cannot be combined with download options")
            _print_saved_measurements(client.list_saved_measurements(), colors=colors)
            return CMSCLIExitCode.SUCCESS

        if args.get_results:
            if args.measurement_id or args.get or args.debug:
                raise RuntimeError("ARTIFACTS --get-results cannot be combined with other artifact options")
            downloaded = client.download_bench_artifacts(
                args.get_results,
                Path(args.out_dir),
            )
            print(f"downloaded {len(downloaded)} artifacts to {Path(args.out_dir) / args.get_results}")
            return CMSCLIExitCode.SUCCESS

        if args.get:
            if args.measurement_id or not args.debug:
                raise RuntimeError("ARTIFACTS --get requires --debug and no positional measurement ID")
            target = args.get.strip().lower()
            if target == "all":
                downloaded = []
                for scope in ("cmsd", "orchestrator"):
                    downloaded.extend(
                        client.download_bench_artifacts(
                            scope,
                            Path(args.out_dir),
                        )
                    )
            elif target == "junit":
                downloaded = client.download_debug_junit_artifacts(Path(args.out_dir))
            else:
                downloaded = client.download_debug_measurement_tree(
                    args.get,
                    Path(args.out_dir),
                )
            print(f"downloaded {len(downloaded)} artifacts to {Path(args.out_dir)}")
            if args.html:
                html_reports = [_write_junit_html_report(path) for path in downloaded]
                print(f"generated {len(html_reports)} HTML reports")
            return CMSCLIExitCode.SUCCESS

        measurement_id = (
            args.measurement_id
            or _saved_debug_measurement_id(args.config)
        )
        downloaded = client.download_measurement_artifacts(
            measurement_id,
            Path(args.out_dir),
            debug_persisted=args.debug,
        )
        print(f"downloaded {len(downloaded)} artifacts to {Path(args.out_dir)}")
        return CMSCLIExitCode.SUCCESS

    if args.command in {"failed", "FAILED"}:
        failed_tests = client.failed_tests(args.measurement_id)
        _print_failed_tests(args.measurement_id, failed_tests, as_json=args.as_json)
        return CMSCLIExitCode.SUCCESS

    if args.command in {"recipes", "RECIPES"}:
        _print_operator_recipes(args)
        return CMSCLIExitCode.SUCCESS

        return CMSCLIExitCode.USAGE_ERROR


def _print_saved_measurements(
    measurements: list[dict[str, Any]],
    *,
    colors: ColorFormatter | None = None,
) -> None:
    """Print a compact operator-facing list of retained measurement IDs."""

    colors = colors or color_formatter("never")
    print_saved_measurements(
        measurements,
        color_mode="always" if colors.enabled else "never",
    )


def _resolve_send_fw_cache_selection(
    args: argparse.Namespace,
) -> tuple[str, str, Path] | None:
    release_value = str(getattr(args, "sisdk_version", "")).strip()
    build_number = str(getattr(args, "build_number", "")).strip()
    if not release_value and not build_number:
        return None
    if not release_value or not build_number:
        raise RuntimeError("--sisdk-version and --build-number/-bn must be used together")
    if getattr(args, "request_json", ""):
        raise RuntimeError("SDK cache selectors cannot be combined with --request-json")
    if getattr(args, "diff", False):
        raise RuntimeError("SDK cache selectors cannot be combined with --diff")
    if getattr(args, "build_root", ""):
        raise RuntimeError(
            "SDK cache selectors use the repository SiSDK cache and cannot be combined with --build-root"
        )
    if any(
        getattr(args, option, "")
        for option in ("dut_image", "tester_image", "bootloader_image")
    ):
        raise RuntimeError("SDK cache selectors cannot be combined with explicit firmware image paths")

    release_match = re.fullmatch(r"(\d{4}\.\d+)(?:\.\d+)?", release_value)
    if release_match is None:
        raise RuntimeError("--sisdk-version must use the SiSDK release format YYYY.MM")
    if not build_number.isdecimal():
        raise RuntimeError("--build-number/-bn must be a numeric SiSDK build number")

    release = release_match.group(1)
    cache_base = SISDK_CACHE_ROOT.resolve()
    cache_root = (SISDK_CACHE_ROOT / release / build_number).resolve()
    if not cache_root.is_relative_to(cache_base):
        raise RuntimeError(f"Selected SDK cache path escapes {cache_base}: {cache_root}")
    return release, build_number, cache_root


def _sisdk_release_from_version(version: str) -> str:
    match = re.fullmatch(r"(\d{4}\.\d+)(?:\.\d+)?", version.strip())
    if match is None:
        raise RuntimeError(f"Invalid SiSDK version in build provenance: {version!r}")
    return match.group(1)


def _resolve_path_under(root: Path, value: str, label: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise RuntimeError(f"{label} escapes its cache directory: {path}")
    return resolved


def _validate_selected_cached_build(
    cache_root: Path,
    release: str,
    build_number: str,
) -> tuple[dict[str, Any], dict[str, Path]]:
    fw_data_path = cache_root / FW_DATA_FILENAME
    fw_data = _read_json_file(fw_data_path)
    if not isinstance(fw_data, dict):
        raise RuntimeError(f"Cached build manifest is invalid: {fw_data_path}")
    cache = fw_data.get("cache", {})
    if cache != {
        "schema_version": ARTIFACT_CACHE_SCHEMA_VERSION,
        "release": release,
        "build_number": build_number,
    }:
        raise RuntimeError(f"Cached build manifest selection metadata does not match: {fw_data_path}")
    firmware = fw_data.get("firmware", {})
    sdk = fw_data.get("sdk", {})
    if not isinstance(firmware, dict) or not isinstance(sdk, dict):
        raise RuntimeError(f"Cached build manifest has incomplete SDK or firmware data: {fw_data_path}")
    if _sisdk_release_from_version(str(sdk.get("version", ""))) != release:
        raise RuntimeError(f"Cached build manifest SiSDK release does not match {release}")
    if str(sdk.get("build_number") or sdk.get("artifactory_build") or "") != build_number:
        raise RuntimeError(f"Cached build manifest SiSDK build does not match {build_number}")

    firmware_cfg = dict(firmware)
    firmware_cfg["build_root"] = str(cache_root)
    image_paths = {
        role: _discover_built_firmware(role, firmware_cfg, cached_build=True)
        for role in REQUIRED_CACHED_FIRMWARE_ROLES
    }
    build = fw_data.get("build", {})
    if not isinstance(build, dict) or not build.get("xapi"):
        raise RuntimeError(f"Cached build manifest has no SiSDK xapi path: {fw_data_path}")
    image_paths["xapi"] = _resolve_path_under(
        cache_root, str(build["xapi"]), "cached SiSDK xapi file"
    )
    return fw_data, image_paths


def _request_from_send_fw_args(
    args: argparse.Namespace,
    client_config: CMSClientConfig | None = None,
) -> MeasurementRequest:
    cache_selection = getattr(args, "_send_fw_cache_selection", None)
    if not hasattr(args, "_send_fw_cache_selection"):
        cache_selection = (
            _resolve_send_fw_cache_selection(args)
            if hasattr(args, "build_number")
            else None
        )
    if args.request_json:
        with Path(args.request_json).open("r", encoding="utf-8") as request_file:
            return measurement_request_from_dict(json.load(request_file))

    target_cfg = client_config.target if client_config and client_config.target else {}
    build_cfg = client_config.build if client_config and client_config.build else {}
    if cache_selection is not None:
        selected_release, selected_build, build_root = cache_selection
        fw_data, cached_image_paths = _validate_selected_cached_build(
            build_root,
            selected_release,
            selected_build,
        )
    else:
        build_root = Path(args.build_root or str(build_cfg.get("root", ".fw_build")))
        fw_data = _read_json_file(build_root / FW_DATA_FILENAME)
        cached_image_paths = {}
    if getattr(args, "diff", False):
        return _request_from_diff_build_manifest(args, build_root)
    if not fw_data:
        raise RuntimeError(
            f"Build provenance is missing: {build_root / FW_DATA_FILENAME}. "
            "Run `cms build` before creating a firmware request."
        )
    firmware_cfg = dict(fw_data.get("firmware", {}))
    firmware_cfg["build_root"] = str(build_root)
    vcom_metadata = _vcom_metadata_from_fw_data(fw_data, build_root)
    sdk_cfg = fw_data.get("sdk", {})
    sdk_source = str(sdk_cfg.get("source", ""))
    sdk_version = str(sdk_cfg.get("version", firmware_cfg.get("sisdk", "")))
    sdk_commit = str(sdk_cfg.get("commit", ""))
    sdk_hash = str(sdk_cfg.get("hash", ""))
    recorded_xapi_hash = str(sdk_cfg.get("xapi_sha256", ""))
    missing_provenance = [
        name
        for name, value in (
            ("sdk.source", sdk_source),
            ("sdk.version", sdk_version),
            ("sdk.xapi_sha256", recorded_xapi_hash),
        )
        if not value
    ]
    if missing_provenance:
        raise RuntimeError(
            "Build provenance is incomplete in "
            f"{build_root / FW_DATA_FILENAME}: {', '.join(missing_provenance)}. "
            "Run `cms build` again before creating a firmware request."
        )
    if cache_selection is None:
        _require_matching_build_provenance("SiSDK version", args.sisdk_version, sdk_version)
    _require_matching_build_provenance("SiSDK commit", args.sisdk_commit, sdk_commit)
    cached_build = cache_selection is not None
    built_board = str(firmware_cfg.get("board", ""))
    built_device = str(firmware_cfg.get("device", ""))
    if cached_build:
        _require_matching_build_provenance("board", args.board, built_board)
        _require_matching_build_provenance("device", args.device, built_device)
    dut_image_arg = (
        str(cached_image_paths["dut_dcdc"])
        if cached_build
        else args.dut_image or str(target_cfg.get("dut_image", ""))
    )
    no_dcdc_arg = str(cached_image_paths["dut_no_dcdc"]) if cached_build else ""
    tester_image_arg = (
        str(cached_image_paths["tester"])
        if cached_build
        else args.tester_image or str(target_cfg.get("tester_image", ""))
    )
    bootloader_image_arg = (
        str(cached_image_paths["bootloader"])
        if cached_build
        else args.bootloader_image or str(target_cfg.get("bootloader_image", ""))
    )
    dut_image = _firmware_image_from_arg(dut_image_arg, "dut_dcdc", firmware_cfg)
    no_dcdc_dut_image = _firmware_image_from_arg(no_dcdc_arg, "dut_no_dcdc", firmware_cfg)
    tester_image = _firmware_image_from_arg(tester_image_arg, "tester", firmware_cfg)
    bootloader_image = _firmware_image_from_arg(
        bootloader_image_arg, "bootloader", firmware_cfg
    ) if bootloader_image_arg or firmware_cfg.get("bootloader_app_hash") else None
    dut_sha_fallback = str(target_cfg.get("dut_sha256", firmware_cfg.get("dut_app_hash", "")))
    tester_sha_fallback = str(target_cfg.get("tester_sha256", firmware_cfg.get("tester_app_hash", "")))
    bootloader_sha_fallback = str(target_cfg.get("bootloader_sha256", firmware_cfg.get("bootloader_app_hash", "")))
    request_board = (
        built_board if cached_build
        else args.board or str(target_cfg.get("board", firmware_cfg.get("board", "")))
    )
    request_device = (
        built_device if cached_build
        else args.device or str(target_cfg.get("device", firmware_cfg.get("device", "")))
    )
    dut_sha256 = _selected_firmware_sha256(
        dut_image,
        requested=args.dut_sha256,
        fallback=dut_sha_fallback,
    )
    no_dcdc_dut_sha256 = _selected_firmware_sha256(
        no_dcdc_dut_image,
        requested="",
        fallback="",
    )
    tester_sha256 = _selected_firmware_sha256(
        tester_image,
        requested=args.tester_sha256,
        fallback=tester_sha_fallback,
    )
    bootloader_sha256 = (
        _selected_firmware_sha256(
            bootloader_image,
            requested=args.bootloader_sha256,
            fallback=bootloader_sha_fallback,
        )
        if bootloader_image is not None
        else ""
    )
    sdk_package_path = Path(str(sdk_cfg.get("package_path", "")))
    sisdk_name = str(fw_data.get("sdk_id", "")).strip()
    if not sisdk_name and sdk_package_path.is_dir():
        sisdk_name = _sisdk_name_from_properties(sdk_package_path)
    if not sisdk_name:
        raise RuntimeError(
            "Selected firmware build does not record a usable SiSDK id or package path: "
            f"{sdk_package_path}"
        )
    if cached_build:
        xapi_file = cached_image_paths["xapi"]
    else:
        xapi_file = Path(str(fw_data.get("build", {}).get("xapi", "")))
        if not xapi_file.is_file():
            xapi_file = sdk_package_path / "bluetooth_le_host" / "api" / "sl_bt.xapi"
        if not xapi_file.is_file():
            raise RuntimeError(
                "Selected SiSDK BGAPI definition does not exist: "
                f"{xapi_file}"
            )
    xapi_hash = _sha256_file(xapi_file)
    if recorded_xapi_hash != xapi_hash:
        raise RuntimeError(
            "Selected SiSDK BGAPI definition hash does not match the firmware build provenance"
        )

    request_id = args.request_id or f"cms-{int(time.time())}"
    return MeasurementRequest(
        request_id=request_id,
        selector=SuiteSelector(mode="ble", feature="", config="default"),
        firmware=FirmwareData(
            dut_img=FirmwareImage(
                name=dut_image["name"],
                url=dut_image["url"],
                sha256=dut_sha256,
            ),
            tester_img=FirmwareImage(
                name=tester_image["name"],
                url=tester_image["url"],
                sha256=tester_sha256,
            ),
            dut_variants={
                "dcdc": FirmwareImage(
                    name=dut_image["name"],
                    url=dut_image["url"],
                    sha256=dut_sha256,
                ),
                "no_dcdc": FirmwareImage(
                    name=no_dcdc_dut_image["name"],
                    url=no_dcdc_dut_image["url"],
                    sha256=no_dcdc_dut_sha256,
                ),
            },
            bootloader_img=FirmwareImage(
                name=bootloader_image["name"],
                url=bootloader_image["url"],
                sha256=bootloader_sha256,
            ) if bootloader_image is not None else None,
            bootloader_img_hash=bootloader_sha256,
            board=request_board,
            device=request_device,
            xapi_file=FirmwareImage(
                name=xapi_file.name,
                url=str(xapi_file),
                sha256=xapi_hash,
            ),
            xapi_file_hash=xapi_hash,
            git_commit=args.git_commit,
            sisdk_name=sisdk_name,
            sisdk_source=sdk_source,
            sisdk_version=sdk_version,
            sisdk_artifactory_version=str(sdk_cfg.get("artifactory_version", "")),
            sisdk_artifactory_build=str(sdk_cfg.get("artifactory_build", "")),
            sisdk_commit=sdk_commit,
            sisdk_hash=sdk_hash,
            vcom=vcom_metadata,
        ),
        requested_by=args.requested_by,
    )


def _request_from_diff_build_manifest(args: argparse.Namespace, build_root: Path) -> MeasurementRequest:
    """Create one paired staging request from the app manager's diff build manifest."""

    diff_manifest = _read_json_file(build_root / "diff_fw_data.json")
    variants = diff_manifest.get("variants")
    if not isinstance(variants, dict):
        raise RuntimeError(
            f"Differential build provenance is missing: {build_root / 'diff_fw_data.json'}. "
            "Run `cms build --diff` before staging differential firmware."
        )

    def variant_firmware(name: str) -> FirmwareData:
        variant = variants.get(name)
        if not isinstance(variant, dict) or not isinstance(variant.get("manifest"), dict):
            raise RuntimeError(f"Differential build manifest is missing the {name} variant")
        manifest = variant["manifest"]
        firmware = manifest.get("firmware")
        build = manifest.get("build")
        sdk = manifest.get("sdk")
        if not isinstance(firmware, dict) or not isinstance(build, dict) or not isinstance(sdk, dict):
            raise RuntimeError(f"Differential {name} build manifest is incomplete")
        artifacts = firmware.get("artifacts")
        if not isinstance(artifacts, list):
            raise RuntimeError(f"Differential {name} build manifest has no firmware artifacts")
        xapi_path = str(build.get("xapi", ""))
        xapi_hash = str(sdk.get("xapi_sha256", ""))
        metadata = variant.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {"status": "unavailable", "reason": "build metadata missing"}
        else:
            metadata = dict(metadata)
            expected_build = str(sdk.get("build_number", ""))
            if (metadata.get("version") != sdk.get("version")
                    or str(metadata.get("build_number", "")) != expected_build or not expected_build):
                raise RuntimeError(f"Differential {name} SDK metadata identity does not match firmware")
            lock = metadata.get("conan_lock")
            if isinstance(lock, dict) and lock.get("status") == "complete":
                try:
                    lock_path = Path(lock["path"])
                    if _sha256_file(lock_path) != lock.get("sha256"):
                        raise ValueError("lockfile hash mismatch")
                    content = json.loads(lock_path.read_text(encoding="utf-8"))
                    entries = content["requires"]
                    if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
                        raise ValueError("invalid lockfile requires")
                    metadata["libraries"] = entries
                    metadata["status"] = "complete"
                except (OSError, ValueError, KeyError, TypeError) as error:
                    metadata["status"] = "unavailable"
                    metadata["reason"] = str(error)
            else:
                metadata["status"] = "unavailable"
                metadata["reason"] = "lockfile unavailable"
        all_role_images = tuple(
            FirmwareRoleImage(
                role=str(item.get("role", "")),
                project_name=str(item.get("project_name", "")),
                image=FirmwareImage(
                    name=Path(str(item.get("image", ""))).name,
                    url=str(item.get("image", "")),
                    sha256=str(item.get("sha256", "")),
                ),
            )
            for item in artifacts
            if isinstance(item, dict)
        )
        by_role = {item.role: item.image for item in all_role_images}
        required_roles = {"dut_dcdc", "dut_no_dcdc", "tester"}
        missing_roles = sorted(required_roles - set(by_role))
        if missing_roles:
            raise RuntimeError(f"Differential {name} build is missing roles: {', '.join(missing_roles)}")
        unsupported_roles = sorted(
            f"{item.role}={item.image.name}"
            for item in all_role_images
            if item.image.name and Path(item.image.name).suffix.lower() not in {".s37", ".hex"}
        )
        if unsupported_roles:
            raise RuntimeError(
                f"Differential {name} build contains non-flashable firmware artifact(s): "
                f"{', '.join(unsupported_roles)}. Run `cms BUILD --diff` to produce .s37 or .hex images."
            )
        return FirmwareData(
            dut_img=by_role["dut_dcdc"],
            tester_img=by_role["tester"],
            dut_variants={"dcdc": by_role["dut_dcdc"], "no_dcdc": by_role["dut_no_dcdc"]},
            bootloader_img=by_role.get("bootloader"),
            board=str(firmware.get("board", "")),
            device=str(firmware.get("device", "")),
            xapi_file=FirmwareImage(name=Path(xapi_path).name, url=xapi_path, sha256=xapi_hash),
            xapi_file_hash=xapi_hash,
            sisdk_source=str(sdk.get("source", "")),
            sisdk_version=str(sdk.get("version", "")),
            sisdk_artifactory_version=str(sdk.get("artifactory_version", "")),
            sisdk_artifactory_build=str(sdk.get("artifactory_build", "")),
            sisdk_commit=str(sdk.get("commit", "")),
            sisdk_hash=str(sdk.get("hash", "")),
            sisdk_metadata=metadata,
            role_images=tuple(item for item in all_role_images if item.role != "bootloader"),
        )

    version1 = variant_firmware("version1")
    version2 = variant_firmware("version2")
    request_id = args.request_id or f"cms-diff-{int(time.time())}"
    return MeasurementRequest(
        request_id=request_id,
        selector=SuiteSelector(mode="ble", feature="", config="default"),
        firmware=version2,
        mode=MeasurementMode.DIFF,
        requested_by=args.requested_by,
        differential_firmware=DifferentialFirmwareData(version1=version1, version2=version2),
    )


def _require_matching_build_provenance(label: str, requested: str, built: str) -> None:
    if requested and requested != built:
        raise RuntimeError(
            f"Requested {label} '{requested}' does not match the firmware build provenance '{built}'. "
            "Rebuild with the requested SDK selection before sending firmware."
        )


def _vcom_metadata_from_fw_data(fw_data: dict[str, Any], build_root: Path) -> dict[str, Any]:
    vcom_metadata = fw_data.get("vcom", {})
    if vcom_metadata is None:
        return {}
    if not isinstance(vcom_metadata, dict):
        raise RuntimeError(
            f"Build provenance has invalid VCOM metadata in {build_root / 'fw_data.json'}: "
            "field 'vcom' must be an object."
        )
    return dict(vcom_metadata)


def _sisdk_name_from_properties(sdk_package_path: Path) -> str:
    properties_path = sdk_package_path / ".properties"
    if not properties_path.is_file():
        return ""
    for line in properties_path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "id" and value.strip():
            return value.strip()
    return ""


def _confirm_and_clean_build_root(
    args: argparse.Namespace,
    client_config: CMSClientConfig,
) -> int:
    build_options = (
        args.action != "build",
        bool(args.targets),
        bool(args.sdk_package_path),
        bool(args.sisdk_version),
        bool(args.build_number),
        bool(args.device),
        bool(args.artifactory),
        bool(args.diff),
        bool(args.sisdkv1 or args.v1build or args.sisdkv2 or args.v2build),
    )
    if any(build_options):
        raise RuntimeError(
            "--clean cannot be combined with build, SDK, Artifactory, or differential options; "
            "--config and --build-root are supported"
        )

    repo_root = Path(__file__).resolve().parent
    build_config = client_config.build or {}
    configured_root = args.build_root or build_config.get("root") or ".fw_build"
    build_root = Path(configured_root).expanduser()
    if not build_root.is_absolute():
        build_root = repo_root / build_root
    build_root = build_root.resolve()

    if build_root == repo_root or repo_root.is_relative_to(build_root):
        raise RuntimeError(
            f"Refusing to clean a directory that contains the repository: {build_root}"
        )

    print("CMS build clean recursively deletes the selected firmware build root.")
    print(f"Target: {build_root}")
    if build_root == (repo_root / ".fw_build").resolve():
        print(
            "This also deletes firmware outputs and the cached SiSDK ZIPs, extracted "
            "packages, and status.json files under .fw_build."
        )
    print("Press Enter or type Y to proceed; type N to leave everything untouched.")

    while True:
        try:
            answer = input("Nuke this build root? [n/Y] ").strip().casefold()
        except EOFError:
            print("No confirmation received; clean cancelled.")
            return CMSCLIExitCode.SUCCESS

        if answer in {"", "y", "yes"}:
            break
        if answer in {"n", "no"}:
            print("Clean cancelled; no files were removed.")
            return CMSCLIExitCode.SUCCESS
        print("Please enter Y or N.")

    config_path = Path(args.config).expanduser().resolve()
    command = [
        sys.executable,
        str(repo_root / "apps" / "app_manager.py"),
        "clean",
        "--config",
        str(config_path),
        "--build-root",
        str(build_root),
    ]
    return subprocess.run(command, check=False, cwd=repo_root).returncode


def _sisdk_release(version: str) -> str:
    match = re.fullmatch(r"(\d{4}\.\d+)(?:\.\d+)?", version.strip())
    return match.group(1) if match else ""


def _configured_local_sdk_version(
    config_path: str | Path,
    client_config: CMSClientConfig,
    sdk_package_path: str = "",
) -> str:
    target = client_config.target or {}
    configured_path = sdk_package_path or str(target.get("sisdk_package_path", ""))
    if configured_path:
        sdk_path = Path(configured_path).expanduser()
        if not sdk_path.is_absolute():
            sdk_path = (Path(config_path).expanduser().resolve().parent / sdk_path).resolve()
        properties_path = sdk_path / ".properties"
        if properties_path.is_file():
            for line in properties_path.read_text(encoding="utf-8").splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip() == "version" and value.strip():
                    return value.strip()
    return str(target.get("sisdk", "")).strip()


def _prompt_for_sdk_option(
    title: str,
    options: list[str],
    *,
    default: str = "",
) -> str:
    if not options:
        raise RuntimeError(f"No options are available for {title}.")

    print(title)
    for index, option in enumerate(options, start=1):
        marker = " (default)" if option == default else ""
        print(f"  {index}. {option}{marker}")

    while True:
        try:
            answer = input(f"Select {title.lower()} [1-{len(options)}]: ").strip()
        except EOFError as error:
            raise RuntimeError("No SDK selection was received; build cancelled.") from error
        if not answer and default in options:
            return default
        if answer in options:
            return answer
        if answer.isdecimal():
            index = int(answer)
            if 1 <= index <= len(options):
                return options[index - 1]
        print("Please enter one of the listed values or its number.")


def _choose_artifactory_sdk_selection(*, default_version: str = "") -> tuple[str, str]:
    try:
        versions = list(reversed(list_sdk_versions()))
    except ArtifactoryError as error:
        raise RuntimeError(f"Could not list SiSDK releases in Artifactory: {error}") from error
    if not versions:
        raise RuntimeError("No SiSDK releases were found in Artifactory.")

    version = _prompt_for_sdk_option(
        "Available SiSDK versions:",
        versions,
        default=default_version if default_version in versions else "",
    )
    try:
        builds = list_builds(version)
    except ArtifactoryError as error:
        raise RuntimeError(f"Could not list SiSDK {version} builds in Artifactory: {error}") from error
    if not builds:
        raise RuntimeError(f"No builds were found for SiSDK {version} in Artifactory.")

    latest_builds = list(reversed(builds[-10:]))
    build = _prompt_for_sdk_option(
        f"Latest builds for SiSDK {version}:",
        latest_builds,
    )
    return version, build


def _latest_artifactory_build(version: str) -> str:
    try:
        builds = list_builds(version)
    except ArtifactoryError as error:
        raise RuntimeError(f"Could not list SiSDK {version} builds in Artifactory: {error}") from error
    if not builds:
        raise RuntimeError(f"No builds were found for SiSDK {version} in Artifactory.")
    return builds[-1]


def _confirm_sdk_selection(label: str) -> bool:
    print(f"SDK selection: {label}")
    while True:
        try:
            answer = input("Use this SDK selection? [Y/n] ").strip().casefold()
        except EOFError as error:
            raise RuntimeError("No SDK selection was received; build cancelled.") from error
        if answer in {"", "y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please enter Y or N.")


def _resolve_single_sdk_selection(
    args: argparse.Namespace,
    config_path: str,
    client_config: CMSClientConfig,
    *,
    use_artifactory: bool,
) -> tuple[bool, str, str]:
    """Confirm or interactively change the SDK for a non-differential build."""

    artifactory = client_config.artifactory or {}
    local_version = _configured_local_sdk_version(
        config_path,
        client_config,
        str(getattr(args, "sdk_package_path", "") or ""),
    )
    configured_release = str(artifactory.get("version", "") or "").strip()
    configured_build = str(artifactory.get("build", "") or "").strip()
    explicit_selection = bool(
        getattr(args, "sisdk_version", "")
        or getattr(args, "build_number", "")
        or getattr(args, "sdk_package_path", "")
    )
    interactive = sys.stdin.isatty() and sys.stdout.isatty()

    if use_artifactory:
        version = str(getattr(args, "sisdk_version", "") or configured_release).strip()
        if not version:
            version = _sisdk_release(local_version)
        build = str(getattr(args, "build_number", "") or configured_build).strip()
        if version and not re.fullmatch(r"\d{4}\.\d+", version):
            raise RuntimeError("SiSDK release must use the format YYYY.MM")
        if build and not build.isdecimal():
            raise RuntimeError("Artifactory build number must be numeric")

        if version and not build:
            build = _latest_artifactory_build(version)
        if not version:
            if not interactive:
                raise RuntimeError(
                    "No Artifactory release is configured. Set artifactory.version, "
                    "configure a local SiSDK package, or select a release interactively."
                )
            version, build = _choose_artifactory_sdk_selection(
                default_version=_sisdk_release(local_version)
            )
        elif interactive and not explicit_selection:
            label = f"SiSDK {version}, Artifactory build {build}"
            if not _confirm_sdk_selection(label):
                version, build = _choose_artifactory_sdk_selection(default_version=version)
        return True, version, build

    local_selection_version = str(getattr(args, "sisdk_version", "") or local_version).strip()
    if interactive and not explicit_selection:
        label = (
            f"SiSDK {local_selection_version}, local package "
            "(no Artifactory build number recorded)"
            if local_selection_version
            else "configured local SiSDK package (no Artifactory build number recorded)"
        )
        if not _confirm_sdk_selection(label):
            default_release = configured_release or _sisdk_release(local_version)
            version, build = _choose_artifactory_sdk_selection(default_version=default_release)
            return True, version, build

    if local_selection_version:
        print(
            f"Using local SiSDK package: version={local_selection_version} "
            "build=not recorded"
        )
    else:
        print("Using configured local SiSDK package; Artifactory build number is not recorded.")
    return False, local_selection_version, ""


def _run_local_build(args: argparse.Namespace, config_path: str) -> int:
    is_diff = bool(getattr(args, "diff", False))
    use_artifactory = bool(getattr(args, "artifactory", False))
    build_number_override = str(getattr(args, "build_number", "") or "")
    diff_options = {
        "sisdkv1": str(getattr(args, "sisdkv1", "") or "").strip(),
        "v1build": str(getattr(args, "v1build", "") or "").strip(),
        "sisdkv2": str(getattr(args, "sisdkv2", "") or "").strip(),
        "v2build": str(getattr(args, "v2build", "") or "").strip(),
    }
    if any(diff_options.values()) and not (is_diff and use_artifactory):
        raise RuntimeError("--sisdkv1/--sisdkv2/--v1build/--v2build require --diff --artifactory")
    if build_number_override and not use_artifactory:
        raise RuntimeError("--build-number can only be used with --artifactory")
    if use_artifactory and args.sdk_package_path:
        raise RuntimeError(
            "cms BUILD --artifactory cannot be combined with --sdk-package-path; "
            "the Artifactory selection supplies the SDK instead"
        )
    if use_artifactory and args.action == "clean":
        raise RuntimeError("cms BUILD clean does not use --artifactory")

    client_config = load_client_config(config_path)
    if not is_diff:
        use_artifactory, selected_version, selected_build = _resolve_single_sdk_selection(
            args,
            config_path,
            client_config,
            use_artifactory=use_artifactory,
        )
        if use_artifactory:
            args.artifactory = True
            args.sisdk_version = selected_version
            args.build_number = selected_build
            build_number_override = selected_build

    if use_artifactory:
        if is_diff:
            if getattr(args, "sisdk_version", "") or build_number_override:
                raise RuntimeError(
                    "--sisdk-version and --build-number cannot be combined with --diff; "
                    "use per-variant --sisdkv1/--v1build and --sisdkv2/--v2build"
                )
            diff_config = client_config.diff or {}
            resolved = {
                key: value or str(diff_config.get(key, "")).strip()
                for key, value in diff_options.items()
            }
            for release_key, build_key, release_option, build_option in (
                ("sisdkv1", "v1build", "--sisdkv1", "--v1build"),
                ("sisdkv2", "v2build", "--sisdkv2/--sisdk2", "--v2build"),
            ):
                release = resolved[release_key]
                build_number = resolved[build_key]
                if not release:
                    raise RuntimeError(
                        "cms BUILD --diff --artifactory requires both SDK releases; "
                        f"provide {release_option} or diff.{release_key} in cms_client_config.json"
                    )
                if not re.fullmatch(r"\d{4}\.\d+", release):
                    raise RuntimeError(f"{release_option} must use the SiSDK release format YYYY.MM")
                if not build_number:
                    raise RuntimeError(
                        "cms BUILD --diff --artifactory requires a build number for each SDK; "
                        f"provide {build_option} or diff.{build_key} in cms_client_config.json"
                    )
                if not build_number.isdecimal():
                    raise RuntimeError(f"{build_option} must be a numeric Artifactory build number")
            print(
                "Using differential SiSDK builds from Artifactory: "
                f"version1={resolved['sisdkv1']} build1={resolved['v1build']}, "
                f"version2={resolved['sisdkv2']} build2={resolved['v2build']}"
            )
        else:
            artifactory = client_config.artifactory or {}
            version = str(getattr(args, "sisdk_version", "") or artifactory.get("version", "")).strip()
            build_number = build_number_override or str(artifactory.get("build", "")).strip()
            if not version or not build_number:
                raise RuntimeError(
                    "cms BUILD --artifactory requires artifactory.version and "
                    "artifactory.build in cms_client_config.json"
                )
            if not re.fullmatch(r"\d{4}\.\d+", version):
                raise RuntimeError("artifactory.version must use the SiSDK release format YYYY.MM")
            if not build_number.isdecimal():
                raise RuntimeError("artifactory.build must be a numeric Artifactory build number")
            print(f"Using SiSDK from Artifactory: version={version} build={build_number}")
    elif not is_diff:
        _sync_config_sisdk_version(config_path, args.sdk_package_path)
    cmd = [sys.executable, str(Path("apps") / "app_manager.py"), args.action, *args.targets]
    if is_diff:
        cmd.append("--diff")
    if use_artifactory:
        cmd.append("--artifactory")
    for option, value in (
        ("--config", config_path),
        ("--sdk-package-path", args.sdk_package_path),
        ("--sisdk-version", getattr(args, "sisdk_version", "")),
        ("--build-number", build_number_override),
        ("--sisdkv1", diff_options["sisdkv1"]),
        ("--v1build", diff_options["v1build"]),
        ("--sisdkv2", diff_options["sisdkv2"]),
        ("--v2build", diff_options["v2build"]),
        ("--device", getattr(args, "device", "")),
        ("--build-root", args.build_root),
    ):
        if value:
            cmd.extend([option, value])
    result = subprocess.run(cmd, check=False)
    return result.returncode


def _sync_config_sisdk_version(config_path: str | Path, sdk_package_path: str = "") -> str:
    """Record the selected SDK's installed version in persistent client config."""

    path = Path(config_path)
    if not path.is_file():
        raise RuntimeError(f"CMS client config does not exist: {path}")
    config = _read_json_file(path)
    target = config.get("target")
    if not isinstance(target, dict):
        raise RuntimeError("cms_client_config.json must contain a target object")
    selected_path = sdk_package_path or str(target.get("sisdk_package_path", ""))
    if not selected_path:
        raise RuntimeError(
            "No SiSDK package path is configured. Set target.sisdk_package_path in "
            "cms_client_config.json or pass --sdk-package-path <path> to cms BUILD."
        )
    sdk_path = Path(selected_path).expanduser()
    if not sdk_path.is_absolute():
        sdk_path = (path.parent / sdk_path).resolve()
    properties_path = sdk_path / ".properties"
    if not properties_path.is_file():
        raise RuntimeError(f"SiSDK package path is missing .properties: {properties_path}")
    version = ""
    for line in properties_path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "version" and value.strip():
            version = value.strip()
            break
    if not version:
        raise RuntimeError(f"SiSDK package properties are missing version: {properties_path}")
    target["sisdk"] = version
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return version


def _record_debug_measurement(
    args: argparse.Namespace,
    measurement_id: str,
    variable_filters: tuple[VariableFilter, ...],
) -> None:
    """Record an ongoing debug measurement for later artifact retrieval."""

    path = Path(args.config)
    config = _read_json_file(path)
    record = _measurement_record(args, measurement_id, variable_filters)
    record["status"] = "ongoing"
    config["debug_measurement"] = record
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _record_last_measurement(
    args: argparse.Namespace,
    measurement_id: str,
    variable_filters: tuple[VariableFilter, ...],
) -> None:
    """Record the most recently accepted test measurement in client config."""

    path = Path(args.config)
    config = _read_json_file(path)
    config["last_measurement"] = _measurement_record(args, measurement_id, variable_filters)
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _measurement_record(
    args: argparse.Namespace,
    measurement_id: str,
    variable_filters: tuple[VariableFilter, ...],
) -> dict[str, Any]:
    """Build one persistent client-side measurement reference."""

    path = Path(args.config)
    config = _read_json_file(path)
    endpoint = args.base_url.strip()
    if not endpoint:
        daemon = config.get("daemon", {})
        if isinstance(daemon, dict):
            base_url = str(daemon.get("base_url", "")).strip()
            if base_url:
                endpoint = base_url.rstrip("/")
            else:
                scheme = str(daemon.get("scheme", config.get("scheme", "http")))
                host = str(daemon.get("host", config.get("host", platform.node())))
                port = int(daemon.get("port", config.get("port", 8000)))
                endpoint = f"{scheme}://{host}:{port}"
        else:
            endpoint = f"http://{platform.node()}:8000"

    return {
        "measurement_id": measurement_id,
        "mode": args.mode,
        "feature": args.feature,
        "config": args.config_name,
        "run_name": args.run_name,
        "variable_filters": [
            {"name": item.name, "value": item.value}
            for item in variable_filters
        ],
        "endpoint": endpoint,
        "out_dir": args.out_dir,
        "submitted_at": datetime.utcnow().isoformat(),
    }


def _saved_debug_measurement_id(config_path: str | Path) -> str:
    """Return the measurement recorded by the most recent ongoing debug run."""

    config = _read_json_file(Path(config_path))
    debug_measurement = config.get("debug_measurement")
    if not isinstance(debug_measurement, dict):
        raise RuntimeError(
            "no ongoing debug measurement is saved; pass a measurement_id explicitly"
        )
    if debug_measurement.get("status") != "ongoing":
        raise RuntimeError(
            "the saved debug measurement is not ongoing; pass a measurement_id explicitly"
        )
    measurement_id = str(debug_measurement.get("measurement_id", "")).strip()
    if not measurement_id:
        raise RuntimeError(
            "the saved debug measurement has no measurement_id; pass one explicitly"
        )
    return measurement_id


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _discover_built_firmware(
    role: str,
    firmware_cfg: dict[str, Any],
    *,
    cached_build: bool = False,
) -> Path:
    build_root = Path(str(firmware_cfg.get("build_root", ".fw_build")))
    candidates_by_role = {
        "dut": ("dut_dcdc", "dut_no_dcdc"),
        "dut_dcdc": ("dut_dcdc",),
        "dut_no_dcdc": ("dut_no_dcdc",),
        "tester": ("tester",),
        "bootloader": ("bootloader",),
    }
    requested_roles = candidates_by_role.get(role)
    if requested_roles is None:
        raise RuntimeError(f"Unsupported built firmware role: {role}")

    manifest_path = build_root / FW_DATA_FILENAME
    manifest = _read_json_file(manifest_path)
    if not isinstance(manifest, dict):
        raise RuntimeError(f"Build provenance is invalid: {manifest_path}")
    firmware = manifest.get("firmware")
    artifacts = firmware.get("artifacts") if isinstance(firmware, dict) else None
    if not isinstance(artifacts, list):
        raise RuntimeError(
            f"Build provenance is missing firmware artifacts: {manifest_path}. "
            "Run `cms BUILD` first or pass an explicit firmware image path."
        )

    missing_paths: list[str] = []
    for requested_role in requested_roles:
        role_artifacts = [
            artifact
            for artifact in artifacts
            if isinstance(artifact, dict) and str(artifact.get("role", "")) == requested_role
        ]
        if cached_build and len(role_artifacts) != 1:
            raise RuntimeError(
                f"Cached build must contain one {requested_role} firmware artifact: {manifest_path}"
            )
        for artifact in role_artifacts:
            image = str(artifact.get("image", ""))
            if not image:
                continue
            image_path = Path(image).expanduser()
            if not image_path.is_absolute():
                image_path = build_root / image_path
            if cached_build:
                image_path = _resolve_path_under(build_root, str(image_path), "cached firmware image")
            expected_sha256 = str(artifact.get("sha256", ""))
            if cached_build and not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
                raise RuntimeError(f"Cached firmware has no valid SHA-256: {image_path}")
            if expected_sha256 and image_path.is_file() and _sha256_file(image_path) != expected_sha256:
                raise RuntimeError(f"Built firmware failed its SHA-256 check: {image_path}")
            if cached_build and image_path.is_file() and image_path.suffix.lower() not in FIRMWARE_CACHE_IMAGE_SUFFIXES:
                raise RuntimeError(f"Built firmware is not flashable: {image_path}")
            if image_path.is_file():
                return image_path
            missing_paths.append(str(image_path))

    expected = ", ".join(requested_roles)
    detail = f" Manifest paths are missing: {', '.join(missing_paths)}." if missing_paths else ""
    raise RuntimeError(
        f"No built {role} firmware found in {manifest_path} for role(s) {expected}."
        f"{detail} "
        "Run `cms BUILD` first or pass an explicit firmware image path."
    )


def _firmware_image_from_arg(value: str, role: str, firmware_cfg: dict[str, Any]) -> dict[str, str]:
    if value.startswith("http://") or value.startswith("https://"):
        return {"name": value.rstrip("/").rsplit("/", 1)[-1], "url": value}
    path = Path(value) if value else _discover_built_firmware(role, firmware_cfg)
    return {"name": path.name, "url": str(path)}


def _selected_firmware_sha256(
    image: dict[str, str],
    *,
    requested: str,
    fallback: str,
) -> str:
    """Hash the exact local image that will be uploaded to the Bench."""

    source = image["url"]
    if source.startswith("http://") or source.startswith("https://"):
        return requested or fallback
    actual = _sha256_file(Path(source))
    if requested and requested.casefold() != actual:
        raise RuntimeError(
            f"Requested firmware SHA-256 does not match the selected image: {source}"
        )
    return actual


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text_file_lf_normalized(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(data).hexdigest()


def _validate_local_test_config(
    feature: str, config: str, *, include_hash: bool = True
) -> str:
    config_path, _ = _load_validated_local_test_config(feature, config)
    return _sha256_text_file_lf_normalized(config_path) if include_hash else ""


def _load_validated_local_test_config(feature: str, config: str) -> tuple[Path, dict[str, Any]]:
    config_path = _local_test_config_path(feature, config)
    if not config_path.exists():
        raise RuntimeError(f"test config does not exist: {config_path}")
    try:
        config_data = load_test_config(config_path)
        validate_test_config_data(config_data)
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"test config is invalid: {config_path}: {exc}") from exc
    return config_path, config_data


def _is_mutable_custom_config_name(config: str) -> bool:
    return config.strip().replace("\\", "/").lower() in {"custom", "custom.json"}


def _is_custom_config_set_name(config: str) -> bool:
    return config.strip().replace("\\", "/").lower() == "custom_set"


def update_custom_test_config(feature: str, assignments: list[str]) -> Path:
    """Apply explicit dotted-path updates to one feature's mutable custom config."""

    config_path = _local_test_config_path(feature, "custom")
    if not config_path.exists():
        raise RuntimeError(f"custom test config does not exist: {config_path}")
    try:
        config_data = load_test_config(config_path)
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"custom test config is invalid: {config_path}: {exc}") from exc

    for assignment in assignments:
        path, separator, raw_value = assignment.partition("=")
        parts = path.split(".")
        if not separator or not raw_value or not path or any(not part for part in parts):
            raise RuntimeError("custom updates must use PATH=VALUE with a dotted object path")
        current: dict[str, Any] = config_data
        for part in parts[:-1]:
            child = current.get(part)
            if not isinstance(child, dict):
                raise RuntimeError(f"custom config path does not exist: {path}")
            current = child
        if parts[-1] not in current:
            raise RuntimeError(f"custom config path does not exist: {path}")
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            value = raw_value
        current[parts[-1]] = value

    try:
        validate_test_config_data(config_data)
    except ValueError as exc:
        raise RuntimeError(f"custom test config is invalid: {config_path}: {exc}") from exc
    config_path.write_text(json.dumps(config_data, indent=4) + "\n", encoding="utf-8")
    return config_path


def _local_test_config_path(feature: str, config: str) -> Path:
    feature_name = feature.strip()
    if not feature_name:
        raise RuntimeError("test feature is required")
    if Path(feature_name).name != feature_name or feature_name in {".", ".."}:
        raise RuntimeError("test feature must be a single feature name")
    config_dir = Path("tests") / "configs" / "ble" / feature_name
    if not config_dir.is_dir():
        raise RuntimeError(f"test feature config directory does not exist: {config_dir}")
    config_name = (
        "custom.json"
        if _is_mutable_custom_config_name(config)
        else (config or "default").strip().replace("\\", "/")
    )
    if not config_name.endswith(".json"):
        config_name = f"{config_name}.json"
    relative = Path(config_name)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise RuntimeError("test config must be a single relative config path")
    resolved = (config_dir / relative).resolve()
    try:
        resolved.relative_to(config_dir.resolve())
    except ValueError as exc:
        raise RuntimeError("test config must stay beneath the selected feature directory") from exc
    return resolved


def _local_test_config_set_dir(feature: str, config_set: str) -> Path:
    feature_name = feature.strip()
    if not feature_name:
        raise RuntimeError("test feature is required")
    if Path(feature_name).name != feature_name or feature_name in {".", ".."}:
        raise RuntimeError("test feature must be a single feature name")
    feature_dir = Path("tests") / "configs" / "ble" / feature_name
    if not feature_dir.is_dir():
        raise RuntimeError(f"test feature config directory does not exist: {feature_dir}")

    set_name = config_set.strip().replace("\\", "/")
    relative = Path(set_name)
    if (
        not set_name
        or relative.is_absolute()
        or len(relative.parts) != 1
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise RuntimeError("custom config set must be a single directory beneath the feature config directory")
    resolved = (feature_dir / relative).resolve()
    try:
        resolved.relative_to(feature_dir.resolve())
    except ValueError as exc:
        raise RuntimeError("custom config set must stay beneath the feature config directory") from exc
    if not resolved.is_dir():
        raise RuntimeError(f"custom config set directory does not exist: {resolved}")
    return resolved


def _load_validated_local_custom_config_set(
    feature: str,
    config_set: str,
) -> list[dict[str, Any]]:
    config_dir = _local_test_config_set_dir(feature, config_set)
    try:
        config_paths = sorted(
            (
                path
                for path in config_dir.rglob("*")
                if path.is_file() and path.suffix.lower() == ".json"
            ),
            key=lambda path: (
                path.relative_to(config_dir).as_posix().casefold(),
                path.relative_to(config_dir).as_posix(),
            ),
        )
    except OSError as exc:
        raise RuntimeError(f"could not read custom config set directory: {config_dir}: {exc}") from exc
    if not config_paths:
        raise RuntimeError(f"custom config set contains no JSON configs: {config_dir}")

    configs: list[dict[str, Any]] = []
    errors: list[str] = []
    for path in config_paths:
        name = path.relative_to(config_dir).as_posix()
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(config_dir)
            config_data = load_test_config(resolved)
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"{name}: {exc}")
            continue
        configs.append({"name": name, "config": config_data})

    if configs:
        try:
            validate_test_config_set_data(configs)
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        detail = "; ".join(errors)
        raise RuntimeError(f"custom config set validation failed: {detail}")
    return configs


def _local_firmware_payloads(request: MeasurementRequest) -> dict[str, str]:
    payloads: dict[str, str] = {}
    if request.differential_firmware is not None:
        for variant_name, firmware in (
            ("version1", request.differential_firmware.version1),
            ("version2", request.differential_firmware.version2),
        ):
            for role_image in firmware.role_images:
                path = Path(role_image.image.url)
                if path.exists() and path.is_file():
                    payloads[
                        f"differential_firmware.{variant_name}.role_images.{role_image.project_name}"
                    ] = base64.b64encode(path.read_bytes()).decode("ascii")
            if firmware.xapi_file is not None:
                path = Path(firmware.xapi_file.url)
                if path.exists() and path.is_file():
                    payloads[f"differential_firmware.{variant_name}.xapi_file"] = (
                        base64.b64encode(path.read_bytes()).decode("ascii")
                    )
            if firmware.bootloader_img is not None:
                path = Path(firmware.bootloader_img.url)
                if path.exists() and path.is_file():
                    payloads[f"differential_firmware.{variant_name}.bootloader_img"] = (
                        base64.b64encode(path.read_bytes()).decode("ascii")
                    )
        return payloads
    for key, image in (("dut_img", request.firmware.dut_img), ("tester_img", request.firmware.tester_img)):
        path = Path(image.url)
        if path.exists() and path.is_file():
            payloads[key] = base64.b64encode(path.read_bytes()).decode("ascii")
    for name, image in request.firmware.dut_variants.items():
        path = Path(image.url)
        if path.exists() and path.is_file():
            payloads[f"dut_variant:{name}"] = base64.b64encode(path.read_bytes()).decode("ascii")
    if request.firmware.bootloader_img is not None:
        path = Path(request.firmware.bootloader_img.url)
        if path.exists() and path.is_file():
            payloads["bootloader_img"] = base64.b64encode(path.read_bytes()).decode("ascii")
    if request.firmware.xapi_file is not None:
        path = Path(request.firmware.xapi_file.url)
        if path.exists() and path.is_file():
            payloads["xapi_file"] = base64.b64encode(path.read_bytes()).decode("ascii")
    return payloads


def _print_measurement_result(
    result: MeasurementResult,
    *,
    colors: ColorFormatter | None = None,
    show_progress: bool = True,
) -> None:
    colors = colors or color_formatter("never")
    print_measurement_result(
        result,
        show_progress=show_progress,
        color_mode="always" if colors.enabled else "never",
    )


def _print_staged_firmware(payload: dict[str, Any]) -> None:
    """Render the read-only current-stage view without exposing stage IDs."""

    for stage_name in ("normal", "differential"):
        stage = payload.get(stage_name)
        if not isinstance(stage, dict):
            print(f"{stage_name}: none")
            continue
        print(f"{stage_name}: {stage.get('intended_use', '')}")
        print(f"  created_at: {stage.get('created_at', '')}")
        target = stage.get("target", {})
        if isinstance(target, dict):
            print(f"  target: {target.get('board', '')} {target.get('device', '')}".rstrip())
        if stage_name == "differential":
            for variant_name in ("version1", "version2"):
                variant = stage.get(variant_name, {})
                if isinstance(variant, dict):
                    _print_staged_firmware_variant(variant_name, variant)
        else:
            _print_staged_firmware_variant("firmware", stage)


def _print_staged_firmware_variant(label: str, stage: dict[str, Any]) -> None:
    sisdk = stage.get("sisdk", {})
    if isinstance(sisdk, dict):
        sdk_details = [str(sisdk.get("version", "")).strip()]
        artifactory_version = str(sisdk.get("artifactory_version", "")).strip()
        artifactory_build = str(sisdk.get("artifactory_build", "")).strip()
        if artifactory_version or artifactory_build:
            sdk_details.append(
                "Artifactory "
                f"version={artifactory_version or 'unknown'} "
                f"build={artifactory_build or 'unknown'}"
            )
        commit = str(sisdk.get("commit", "")).strip()
        if commit:
            sdk_details.append(commit)
        print(
            f"  {label} SiSDK: {'; '.join(part for part in sdk_details if part)}"
        )
    firmware = stage.get("firmware", [])
    if isinstance(firmware, list):
        names = ", ".join(
            f"{item.get('role', '')}={item.get('name', '')}"
            for item in firmware
            if isinstance(item, dict)
        )
        print(f"  {label} firmware: {names}")


def _local_parameters_path(feature: str) -> Path:
    feature_name = feature.strip()
    if not feature_name:
        raise RuntimeError("test feature is required")
    if Path(feature_name).name != feature_name or feature_name in {".", ".."}:
        raise RuntimeError("test feature must be a single feature name")
    parameters_path = Path("tests") / "configs" / "ble" / feature_name / "parameters.json"
    if not parameters_path.is_file():
        raise RuntimeError(f"test feature parameters do not exist: {parameters_path}")
    return parameters_path


def _run_test_feature(
    client: CMSClient,
    args: argparse.Namespace,
    variable_filters: tuple[VariableFilter, ...],
    colors: ColorFormatter,
) -> CMSCLIExitCode:
    """Submit, observe, and collect artifacts for one feature measurement."""

    result = client.run_test(
        MeasurementMode(args.mode),
        args.feature,
        config=args.config_name,
        run_name=args.run_name,
        variable_filters=variable_filters,
        upload_results_to_database=args.upload_results_to_database,
        debug_artifact_streaming=args.debug,
        custom_config_set_data=getattr(args, "custom_config_set_data", None),
        samples=getattr(args, "samples", None) or 1,
    )
    record_last_measurement(
        args.config,
        result,
        mode=MeasurementMode(args.mode),
        feature=args.feature,
        config_name=args.config_name,
        run_name=args.run_name,
        variable_filters=variable_filters,
        endpoint=getattr(client, "base_url", ""),
    )
    if not result.measurement_id or result.state in {
        MeasurementState.FAILED,
        MeasurementState.REJECTED,
    }:
        _print_measurement_result(result, colors=colors)
        return _measurement_exit_code(result.state)
    _record_last_measurement(args, result.measurement_id, variable_filters)
    if args.debug:
        _record_debug_measurement(args, result.measurement_id, variable_filters)
    state = _watch_remote_measurement(
        client,
        result.measurement_id,
        verbose=args.verbose,
        poll_interval_s=args.poll_interval,
        colors=colors,
    )
    result = client.get_measurement(result.measurement_id)
    downloaded_paths: list[Path] = []
    if result.artifacts:
        downloaded_paths = client.download_measurement_artifacts(
            result.measurement_id,
            Path(args.out_dir),
        )
        for path in downloaded_paths:
            print(f"saved {path}")
    execution_state = state.summary.state if state.summary is not None else result.state
    execution_exit = _measurement_exit_code(execution_state)
    if execution_exit is not CMSCLIExitCode.SUCCESS:
        return execution_exit
    if args.mode == MeasurementMode.DIFF.value:
        return _create_and_render_diff_comparison(Path(args.out_dir), downloaded_paths)
    return execution_exit


def _create_and_render_diff_comparison(
    out_dir: Path, downloaded_paths: list[Path]
) -> CMSCLIExitCode:
    """Create client-side differential output only after physical execution passed."""

    plan_paths = [path for path in downloaded_paths if path.name == "paired_default_plan.json"]
    if len(plan_paths) != 1:
        _print_cli_error("differential comparison data did not include one paired_default_plan.json")
        return CMSCLIExitCode.COMPARISON_DATA_FAILURE
    evidence_root = plan_paths[0].parent
    plan_path = evidence_root / "paired_default_plan.json"
    version1_root = evidence_root / "version1"
    version2_root = evidence_root / "version2"
    required = (plan_path, version1_root, version2_root)
    if not all(path.exists() for path in required):
        missing = ", ".join(str(path) for path in required if not path.exists())
        _print_cli_error(f"differential comparison data is incomplete: missing {missing}")
        return CMSCLIExitCode.COMPARISON_DATA_FAILURE
    try:
        pairing = pair_downloaded_differential_results(version1_root, version2_root, plan_path)
        inputs = prepare_comparison_inputs(pairing)
        report = create_diff_comparison_report(pairing, inputs)
        report_path = write_diff_comparison_report(report, evidence_root / "diff_comparison.json")
        date =  datetime.today().strftime('%Y_%m_%d_%Hh%Mm%Ss')
        print(f"saved {report_path}")
        excel_report_path = write_diff_excel_report(
            report, evidence_root / f"diff_comparison_{date}.xlsx"
        )
        print(f"saved {excel_report_path}")
        saved_report = json.loads(report_path.read_text(encoding="utf-8"))
        print(render_diff_comparison_table(saved_report))
    except (DifferentialPairingError, ValueError, OSError) as exc:
        _print_cli_error(f"differential comparison data is invalid: {exc}")
        return CMSCLIExitCode.COMPARISON_DATA_FAILURE

    statuses = {
        metric.get("status")
        for pair in report["pairs"]
        for metric in pair["metrics"]
    }
    if ComparisonStatus.FAIL.value in statuses:
        return CMSCLIExitCode.THRESHOLD_REGRESSION
    if report["diagnostics"]:
        return CMSCLIExitCode.COMPARISON_DATA_FAILURE
    return CMSCLIExitCode.SUCCESS


def _preview_job_count(
    args: argparse.Namespace,
    variable_filters: tuple[VariableFilter, ...],
) -> int:
    from test_orchestrator import build_jobs

    config_root = Path("tests") / "configs" / "ble"
    feature_filters = set()
    if args.feature != "all":
        config_root /= args.feature
        feature_filters.add(args.feature)
    exact_config = "" if args.config_name == "default" else args.config_name
    discovery_mode = "all" if exact_config else args.mode
    jobs = build_jobs(
        [config_root],
        mode=discovery_mode,
        feature_filters=feature_filters,
        partition_filters=set(),
        exact_config=exact_config,
        variable_filters=variable_filters,
    )
    return len(jobs)


def _print_test_preview(
    args: argparse.Namespace,
    variable_filters: tuple[VariableFilter, ...] = (),
) -> None:
    all_features = args.feature == "all"
    config_path = (
        Path("tests") / "configs" / "ble"
        if all_features
        else _local_test_config_path(args.feature, args.config_name)
    )
    config_hash = "" if all_features else _validate_local_test_config(
        args.feature,
        args.config_name,
        include_hash=not _is_mutable_custom_config_name(args.config_name),
    )
    parameters_path = None if all_features else _local_parameters_path(args.feature)
    if parameters_path is not None:
        validate_variable_filters(parameters_path, variable_filters)
    expected_job_count = _preview_job_count(args, variable_filters)
    print("test preview")
    print(f"mode: {args.mode}")
    print(f"feature: {args.feature}")
    print(f"config: {args.config_name}")
    print(f"config_path: {config_path}")
    if config_hash:
        print(f"config_hash: {config_hash}")
    if variable_filters:
        print(
            "variables: "
            + ", ".join(f"{item.name}={item.value}" for item in variable_filters)
        )
    print(f"expected_jobs: {expected_job_count}")
    if parameters_path is not None:
        print("available_variables:")
        for line in variable_help_text(parameters_path).splitlines():
            print(f"  {line}")
    if args.run_name:
        print(f"run_name: {args.run_name}")
    print("results_destination: database")


def _failed_test_records_from_job_results(records: list[dict[str, Any]]) -> list[dict[str, str]]:
    failed: list[dict[str, str]] = []
    for record in records:
        if record.get("record_type") != "job_completed":
            continue
        if record.get("status") != "failed":
            continue
        failed.append(
            {
                "job_id": str(record.get("job_id", "")),
                "feature": str(record.get("feature", "")),
                "config": str(record.get("config", "")),
                "mode": str(record.get("mode", "")),
                "partition": str(record.get("partition", "")),
                "config_hash": str(record.get("config_hash", "")),
            }
        )
    return failed


def _rerun_command(failed_test: dict[str, str]) -> str:
    feature = failed_test["feature"]
    config = Path(failed_test["config"]).stem
    return f"cms TEST --mode default --feature {feature} --config-name {config}"


def _print_failed_tests(
    measurement_id: str,
    failed_tests: list[dict[str, str]],
    *,
    as_json: bool = False,
) -> None:
    records = [
        {
            **failed_test,
            "rerun_command": _rerun_command(failed_test),
        }
        for failed_test in failed_tests
    ]
    if as_json:
        print(
            json.dumps(
                {
                    "measurement_id": measurement_id,
                    "failed_tests": records,
                },
                indent=2,
            )
        )
        return

    print(f"failed tests for {measurement_id}: {len(records)}")
    if not records:
        return
    for index, failed_test in enumerate(records, start=1):
        partition = failed_test["partition"] or "-"
        print(
            f"{index}. {failed_test['feature']} {failed_test['config']} "
            f"mode={failed_test['mode'] or '-'} partition={partition} "
            f"hash={failed_test['config_hash'] or '-'}"
        )
        print(f"   rerun: {failed_test['rerun_command']}")


def _print_operator_recipes(args: argparse.Namespace) -> None:
    feature = args.feature
    config_name = args.config_name
    measurement_id = args.measurement_id
    cursor = args.cursor
    out_dir = args.out_dir
    print("Default config:")
    print(f"  cms TEST --mode default --feature {feature} --config-name default --preview")
    print(f"  cms TEST --mode default --feature {feature} --config-name default --out-dir {out_dir}")
    print()
    print("Exact named config:")
    print(f"  cms TEST --mode default --feature {feature} --config-name {config_name} --preview")
    print(f"  cms TEST --mode default --feature {feature} --config-name {config_name} --out-dir {out_dir}")
    print()
    print("Attach or reconnect:")
    print("  cms WATCH")
    print(f"  cms WATCH {measurement_id} --cursor 0")
    print(f"  cms WATCH {measurement_id} --cursor {cursor}")
    print(f"  cms WATCH {measurement_id} --cursor {cursor} --verbose")
    print()
    print("Cancel the real run:")
    print("  cms CANCEL")
    print("  cms WATCH")
    print()
    print("Find failed tests to rerun:")
    print(f"  cms FAILED {measurement_id}")
    print(f"  cms FAILED {measurement_id} --json")
    print()
    print("Download artifacts by measurement ID:")
    print(f"  cms ARTIFACTS {measurement_id} --out-dir {out_dir}")


def _print_exit_codes() -> None:
    descriptions = {
        CMSCLIExitCode.SUCCESS: "command succeeded or watched measurement passed",
        CMSCLIExitCode.TEST_FAILED: "completed test failure",
        CMSCLIExitCode.USAGE_ERROR: "client usage error",
        CMSCLIExitCode.TEST_CANCELLED: "measurement cancelled",
        CMSCLIExitCode.TEST_REJECTED: "measurement request rejected",
        CMSCLIExitCode.CONNECTION_FAILURE: "connection failure",
        CMSCLIExitCode.PROTOCOL_MISMATCH: "protocol mismatch",
        CMSCLIExitCode.CLIENT_ERROR: "daemon, client, configuration, or operational error",
        CMSCLIExitCode.COMPARISON_DATA_FAILURE: "differential comparison data failure",
        CMSCLIExitCode.THRESHOLD_REGRESSION: "differential comparison threshold regression",
    }
    for code in CMSCLIExitCode:
        print(f"{int(code)} {code.name}: {descriptions[code]}")


def _troubleshooting_topics() -> dict[str, tuple[str, tuple[str, ...]]]:
    return {
        "health": (
            "health warnings",
            (
                "Run cms health first, then read each failed or warning check by name.",
                "Fix daemon_startup, runtime_storage, artifact_storage, bench_config, and tool checks before submitting tests.",
                "A runtime filesystem warning on Windows can be expected for hardware-free development.",
            ),
        ),
        "hardware-mappings": (
            "missing hardware mappings",
            (
                "Check cms_bench_runtime.json for board, device, DUT probe, tester probe, serial ports, and Joulescope mapping.",
                "Run cms health again after editing bench-local mappings.",
                "Do not try to repair bench hardware mappings from cms_client_config.json.",
            ),
        ),
        "firmware": (
            "stale or missing firmware",
            (
                "Run cms BUILD, then cms SEND_FW before cms TEST.",
                "If SEND_FW rejects hashes or xapi provenance, rebuild and restage firmware.",
                "TEST uses the most recently staged firmware; it does not upload firmware by itself.",
            ),
        ),
        "configs": (
            "unavailable named configs",
            (
                "Run cms tests and confirm the feature and config are advertised.",
                "Run cms TEST --mode <mode> --feature <feature> --config-name <name> --preview before submitting.",
                "The client and bench reject missing, malformed, path-traversal, and hash-mismatched configs before hardware execution.",
            ),
        ),
        "daemon": (
            "daemon connection failures",
            (
                "Check cms_client_config.json daemon.base_url or pass --base-url.",
                "Run cms health with the same --base-url and --api-token options you use for TEST.",
                "Exit code 5 means the daemon is unreachable or timed out; exit code 6 means protocol mismatch.",
            ),
        ),
        "truncated-output": (
            "truncated live output",
            (
                "WATCH continues from the oldest retained cursor when verbose console output is truncated.",
                "Structured summary, counts, current test, and failed identities do not depend on retained console text.",
                "Use cms WATCH <measurement_id> --verbose for retained stdout/stderr details.",
            ),
        ),
        "stalled-setup": (
            "stalled hardware setup",
            (
                "Watch lifecycle events with cms WATCH <measurement_id> --verbose.",
                "Look for the last setup step that started without a completion record.",
                "The bench execution timeout should report a terminal failure instead of hanging forever.",
            ),
        ),
        "artifacts": (
            "missing artifacts",
            (
                "Use cms ARTIFACTS <measurement_id> --out-dir artifacts; do not rely on last.",
                "Artifacts are published only after the measurement reaches a terminal state.",
                "Use cms FAILED <measurement_id> when you need failed test identities for rerun.",
            ),
        ),
    }


def _print_troubleshooting(topic: str = "all") -> None:
    topics = _troubleshooting_topics()
    selected = topics.items() if topic == "all" else [(topic, topics[topic])]
    for index, (_key, (title, lines)) in enumerate(selected):
        if index:
            print()
        print(f"{title}:")
        for line in lines:
            print(f"  - {line}")


def _resolve_watch_measurement_id(
    client: CMSClient,
    requested_measurement_id: str,
    *,
    reconnect: bool = False,
    config_path: str | Path = CMS_CLIENT_CONFIG,
) -> str:
    """Resolve an explicit, active, or locally recovered measurement identity."""

    measurement_id = requested_measurement_id.strip()
    if reconnect:
        if measurement_id:
            raise RuntimeError("cms WATCH --reconnect cannot be combined with a measurement ID")
        config_file = Path(config_path)
        if not config_file.is_file():
            raise RuntimeError(
                "cannot reconnect because the CMS client recovery record does not exist; "
                "submit a test first or use cms WATCH <measurement_id>"
            )
        record = _read_json_file(config_file).get("last_measurement")
        if not isinstance(record, dict) or not isinstance(record.get("measurement_id"), str):
            raise RuntimeError(
                "cannot reconnect because no submitted measurement is recorded; "
                "submit a test first or use cms WATCH <measurement_id>"
            )
        measurement_id = record["measurement_id"].strip()
        if not measurement_id:
            raise RuntimeError(
                "cannot reconnect because the recorded measurement ID is empty; "
                "use cms WATCH <measurement_id>"
            )
        return measurement_id
    if measurement_id:
        return measurement_id
    measurement_id = client.get_active_measurement_id()
    if measurement_id is None:
        raise RuntimeError("the CMS daemon has no active measurement")
    return measurement_id


def _resolve_result_measurement_id(
    requested_measurement_id: str,
    *,
    config_path: str | Path = CMS_CLIENT_CONFIG,
) -> str:
    """Resolve an explicit result ID or the last measurement saved by the client."""

    measurement_id = requested_measurement_id.strip()
    if measurement_id:
        return measurement_id

    config_file = Path(config_path)
    if not config_file.is_file():
        raise RuntimeError(
            "cannot show the last result because the CMS client config does not exist; "
            "submit a test first or pass --id <measurement_id>"
        )
    record = _read_json_file(config_file).get("last_measurement")
    if not isinstance(record, dict) or not isinstance(record.get("measurement_id"), str):
        raise RuntimeError(
            "cannot show the last result because no submitted measurement is recorded; "
            "submit a test first or pass --id <measurement_id>"
        )
    measurement_id = record["measurement_id"].strip()
    if not measurement_id:
        raise RuntimeError(
            "cannot show the last result because the saved measurement has no ID; "
            "pass --id <measurement_id>"
        )
    return measurement_id


def _measurement_summary_key(summary: MeasurementSummary) -> tuple[Any, ...]:
    return (
        summary.state,
        summary.counts,
        summary.current_test,
        summary.failed_tests,
    )


def _print_measurement_summary(
    summary: MeasurementSummary,
    *,
    colors: ColorFormatter | None = None,
    show_header: bool = True,
    show_failed_tests: bool = True,
) -> None:
    colors = colors or color_formatter("never")
    print_measurement_summary(
        summary,
        show_header=show_header,
        show_failed_tests=show_failed_tests,
        color_mode="always" if colors.enabled else "never",
    )


def _print_verbose_event_page(
    page: MeasurementEventPage,
    *,
    colors: ColorFormatter | None = None,
) -> None:
    colors = colors or color_formatter("never")
    for event in page.events:
        timestamp = event.timestamp.isoformat()
        if event.event_type == "console":
            source = str(event.details.get("source", "console"))
            variant = str(event.details.get("variant", ""))
            label = f"{variant} {source}" if variant else source
            text = str(event.details.get("text", ""))
            for line in text.splitlines() or [""]:
                print(f"{colors.color(timestamp, 'dim')} [{label}] {line}")
            continue
        state = str(event.details.get("state", event.event_type))
        print(f"{colors.color(timestamp, 'dim')} [event] {colors.color(state, state_role(state))}")


def _watch_remote_measurement(
    client: CMSClient,
    measurement_id: str,
    *,
    after_cursor: EventCursor = EventCursor(),
    verbose: bool = False,
    poll_interval_s: float = 1.0,
    colors: ColorFormatter | None = None,
) -> MeasurementWatchState:
    colors = colors or color_formatter("never")
    state = MeasurementWatchState(measurement_id, cursor=after_cursor)
    console = create_console("always" if colors.enabled else "never")
    renderer = TestExecutionRenderer(
        console,
        verbose=verbose,
        live_progress=bool(getattr(sys.stdout, "isatty", lambda: False)()),
    )
    started_at = time.monotonic()

    def render_summary(summary: MeasurementSummary) -> None:
        renderer.render_summary(
            summary,
            elapsed_seconds=_measurement_elapsed_seconds(summary, started_at),
        )

    def render_truncation(oldest_retained_cursor: EventCursor) -> None:
        renderer.render_truncation(oldest_retained_cursor.value)

    renderer.start()
    try:
        watched = watch_measurement(
            client,
            state,
            poll_interval_s=poll_interval_s,
            on_summary=render_summary,
            on_events=renderer.render_events,
            on_truncation=render_truncation,
        )
    finally:
        renderer.stop()
    final_summary = watched.summary
    renderer.print_final_summary(
        elapsed_seconds=(
            _measurement_elapsed_seconds(final_summary, started_at)
            if final_summary is not None
            else time.monotonic() - started_at
        )
    )
    return watched


def _measurement_elapsed_seconds(
    summary: MeasurementSummary,
    watch_started_at: float,
) -> float:
    created_at = summary.identity.created_at if summary.identity is not None else None
    if created_at is None:
        return time.monotonic() - watch_started_at
    now = datetime.now(created_at.tzinfo) if created_at.tzinfo is not None else datetime.now()
    try:
        return max(0.0, (now - created_at).total_seconds())
    except TypeError:
        return time.monotonic() - watch_started_at


if __name__ == "__main__":
    sys.exit(main())
