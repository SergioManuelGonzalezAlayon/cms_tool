"""Stable version1/version2 result pairing for CMS differential campaigns.

This module intentionally performs no network or CLI work.  It consumes the
already downloaded ``results/version1`` and ``results/version2`` artifact roots,
then uses the retained paired job plan to supply the explicit partition and
DUT firmware role for every raw measurement result.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import json
import math
from pathlib import Path
import statistics
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo


class DifferentialPairingError(ValueError):
    """Raised when retained campaign evidence cannot be paired safely."""


class ResultMetricParseError(ValueError):
    """Raised when a raw measurement artifact has an invalid metric schema."""


class ComparisonStatus(str, Enum):
    PASS = "PASS"
    WARNING = "WARNING"
    FAIL = "FAIL"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class PairingIdentity:
    """Stable identity for one version1/version2 measurement pair."""

    feature: str
    config_path: str
    config_hash: str
    partition: str
    mode: str
    board: str
    device: str
    firmware_role: str
    supply_voltage_v: float | None = None


@dataclass(frozen=True, slots=True)
class PlannedJobIdentity:
    """Plan-owned identity values absent from some raw result schemas."""

    partition: str
    firmware_role: str


@dataclass(frozen=True, slots=True)
class VariantResult:
    """One raw result artifact with its resolved differential identity."""

    variant: str
    path: Path
    identity: PairingIdentity
    payload: dict[str, Any]
    sample_count: int | None = None
    sample_statistics: tuple[tuple[str, SampleStatistics], ...] = ()
    sample_metric_issues: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ResultPair:
    """The matching version1 and version2 evidence for one stable identity."""

    identity: PairingIdentity
    version1: VariantResult
    version2: VariantResult


@dataclass(frozen=True, slots=True)
class PairingResult:
    """Complete pairing outcome, including evidence unavailable on one side."""

    pairs: tuple[ResultPair, ...]
    unmatched_version1: tuple[VariantResult, ...]
    unmatched_version2: tuple[VariantResult, ...]


@dataclass(frozen=True, slots=True)
class MeasurementMetrics:
    """Numerical metrics extracted from one raw measurement result artifact."""

    avg_current_ma: float | None
    peak_current_ma: float | None
    rx_current_ma: float | None
    tx_current_ma: float | None
    sleep_current_ma: float | None
    event_energy_nj: float | None
    interval_energy_nj: float | None


@dataclass(frozen=True, slots=True)
class SampleStatistics:
    """Descriptive statistics for one metric across repeated measurements."""

    count: int
    mean: float
    median: float
    standard_deviation: float | None
    minimum: float
    maximum: float


@dataclass(frozen=True, slots=True)
class ComparisonMetricInput:
    """One metric with valid values available from both firmware variants."""

    identity: PairingIdentity
    variable: str
    version1_value: float
    version2_value: float
    version1_statistics: SampleStatistics | None = None
    version2_statistics: SampleStatistics | None = None


@dataclass(frozen=True, slots=True)
class ComparisonDiagnostic:
    """A JSON-ready reason why evidence cannot participate in comparison."""

    code: str
    message: str
    variant: str = ""
    variable: str = ""
    identity: PairingIdentity | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "variant": self.variant,
            "variable": self.variable,
        }
        if self.identity is not None:
            payload["identity"] = {
                "feature": self.identity.feature,
                "config_path": self.identity.config_path,
                "config_hash": self.identity.config_hash,
                "partition": self.identity.partition,
                "mode": self.identity.mode,
                "board": self.identity.board,
                "device": self.identity.device,
                "firmware_role": self.identity.firmware_role,
                "supply_voltage_v": self.identity.supply_voltage_v,
            }
        return payload


@dataclass(frozen=True, slots=True)
class ComparisonInputs:
    """Comparable values plus retained diagnostics for later JSON reporting."""

    metrics: tuple[ComparisonMetricInput, ...]
    diagnostics: tuple[ComparisonDiagnostic, ...]


@dataclass(frozen=True, slots=True)
class PercentageThresholdPolicy:
    """Initial differential status policy for positive metric regressions."""

    warning_percent: float = 1.5
    failure_percent: float = 2.0

    def __post_init__(self) -> None:
        if self.warning_percent < 0:
            raise ValueError("warning percentage threshold cannot be negative")
        if self.failure_percent < self.warning_percent:
            raise ValueError("failure percentage threshold cannot be below warning threshold")


_METRIC_FIELDS = (
    "avg_current_ma",
    "peak_current_ma",
    "rx_current_ma",
    "tx_current_ma",
    "sleep_current_ma",
    "event_energy_nj",
    "interval_energy_nj",
)

_TABLE_METRIC_ORDER = (
    "avg_current_ma",
    "peak_current_ma",
    "rx_current_ma",
    "tx_current_ma",
    "sleep_current_ma",
    "event_energy_nj",
    "interval_energy_nj",
)

_SAMPLED_SUMMARY_METRICS = {
    "sleep_current_ma": ("Interval", "i_mean_ma"),
    "event_energy_nj": ("Event", "e_mean_nj"),
    "interval_energy_nj": ("Interval", "e_mean_nj"),
}

_METRIC_UNITS = {
    "avg_current_ma": "mA",
    "peak_current_ma": "mA",
    "rx_current_ma": "mA",
    "tx_current_ma": "mA",
    "sleep_current_ma": "mA",
    "event_energy_nj": "nJ",
    "interval_energy_nj": "nJ",
}


def extract_measurement_metrics(payload: dict[str, Any]) -> MeasurementMetrics:
    """Extract comparable metrics from the established raw-result schema.

    ``result_metric`` contains average, peak, RX, and TX values.  Sleep
    current is specifically the ``i_mean_ma`` value of the sole
    ``result_summary`` entry whose ``meas_type`` is ``Interval``. Event and
    interval energy use the corresponding ``e_mean_nj`` summary values.
    """

    if not isinstance(payload, dict):
        raise ResultMetricParseError("measurement result must be a JSON object")
    result_metric = payload.get("result_metric")
    if not isinstance(result_metric, dict):
        raise ResultMetricParseError("measurement result has no result_metric object")
    return MeasurementMetrics(
        avg_current_ma=_optional_current(result_metric, "avg_current_ma"),
        peak_current_ma=_optional_current(result_metric, "peak_current_ma"),
        rx_current_ma=_optional_current(result_metric, "rx_current_ma"),
        tx_current_ma=_optional_current(result_metric, "tx_current_ma"),
        sleep_current_ma=_interval_sleep_current(payload),
        event_energy_nj=_summary_metric(payload, "Event", "e_mean_nj"),
        interval_energy_nj=_summary_metric(payload, "Interval", "e_mean_nj"),
    )


def summarize_sample_values(values: Iterable[int | float]) -> SampleStatistics:
    """Summarize finite numeric samples using sample standard deviation.

    Standard deviation is ``None`` for a single value because sample
    dispersion cannot be estimated from one measurement.
    """

    samples = tuple(values)
    if not samples:
        raise ResultMetricParseError("sample metric must contain at least one value")

    numeric_values: list[float] = []
    for index, value in enumerate(samples, start=1):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ResultMetricParseError(f"sample metric value {index} must be numeric")
        try:
            numeric_value = float(value)
        except (OverflowError, ValueError) as exc:
            raise ResultMetricParseError(
                f"sample metric value {index} must be finite"
            ) from exc
        if not math.isfinite(numeric_value):
            raise ResultMetricParseError(f"sample metric value {index} must be finite")
        numeric_values.append(numeric_value)

    return SampleStatistics(
        count=len(numeric_values),
        mean=statistics.fmean(numeric_values),
        median=statistics.median(numeric_values),
        standard_deviation=(
            statistics.stdev(numeric_values) if len(numeric_values) > 1 else None
        ),
        minimum=min(numeric_values),
        maximum=max(numeric_values),
    )


def _sample_statistics_to_dict(summary: SampleStatistics | None) -> dict[str, Any] | None:
    if summary is None:
        return None
    return {
        "count": summary.count,
        "mean": summary.mean,
        "median": summary.median,
        "standard_deviation": summary.standard_deviation,
        "minimum": summary.minimum,
        "maximum": summary.maximum,
    }


def _aggregate_sample_results(
    results: list[VariantResult], sample_count: int
) -> list[VariantResult]:
    """Aggregate all differential metrics for each validated sample identity."""

    grouped: dict[PairingIdentity, list[VariantResult]] = {}
    for result in results:
        grouped.setdefault(result.identity, []).append(result)

    aggregated: list[VariantResult] = []
    for identity, samples in grouped.items():
        if len(samples) != sample_count:
            raise DifferentialPairingError(
                f"{samples[0].variant} sample set has {len(samples)} results for "
                f"identity {identity}; expected {sample_count}"
            )
        ordered_samples = sorted(samples, key=_sample_result_index)
        statistics_by_metric: dict[str, SampleStatistics] = {}
        issues_by_metric: dict[str, str] = {}
        for variable in _METRIC_FIELDS:
            values: list[float] = []
            issues: list[str] = []
            for result in ordered_samples:
                try:
                    omission_reason = _metric_omission_reason(result.payload, variable)
                    if omission_reason is not None:
                        issues.append(omission_reason)
                        continue

                    if variable in _SAMPLED_SUMMARY_METRICS:
                        value = _summary_metric(
                            result.payload, *_SAMPLED_SUMMARY_METRICS[variable]
                        )
                    else:
                        result_metric = result.payload.get("result_metric")
                        if not isinstance(result_metric, dict):
                            issues.append("missing_result_metric")
                            continue
                        value = _optional_number(result_metric, variable)
                    if value is None:
                        issues.append("null_metric")
                    else:
                        values.append(value)
                except ResultMetricParseError as exc:
                    issues.append(str(exc))

            if len(values) == sample_count:
                try:
                    statistics_by_metric[variable] = summarize_sample_values(values)
                    continue
                except ResultMetricParseError as exc:
                    issues.append(str(exc))

            if len(values) == 0 and issues and len(set(issues)) == 1:
                issues_by_metric[variable] = issues[0]
            else:
                issues_by_metric[variable] = "incomplete_sample_metric_set"

        ordered_first = ordered_samples[0]
        aggregated.append(
            replace(
                ordered_first,
                sample_count=sample_count,
                sample_statistics=tuple(statistics_by_metric.items()),
                sample_metric_issues=tuple(issues_by_metric.items()),
            )
        )
    return aggregated


def _sample_result_index(result: VariantResult) -> int:
    test_run = result.payload.get("test_run")
    if not isinstance(test_run, dict):
        raise DifferentialPairingError(f"{result.path} has no test_run object")
    sample_index = test_run.get("sample_index")
    if type(sample_index) is not int or sample_index < 1:
        raise DifferentialPairingError(f"{result.path} has an invalid sample_index")
    return sample_index


def prepare_comparison_inputs(pairing: PairingResult) -> ComparisonInputs:
    """Keep only comparable metrics and retain deterministic omission reasons."""

    diagnostics: list[ComparisonDiagnostic] = []
    for result in pairing.unmatched_version1:
        diagnostics.append(
            ComparisonDiagnostic(
                code="unmatched_version1_result",
                message="no version2 result has the same stable identity",
                variant="version1",
                identity=result.identity,
            )
        )
    for result in pairing.unmatched_version2:
        diagnostics.append(
            ComparisonDiagnostic(
                code="unmatched_version2_result",
                message="no version1 result has the same stable identity",
                variant="version2",
                identity=result.identity,
            )
        )

    metrics: list[ComparisonMetricInput] = []
    for pair in pairing.pairs:
        if pair.version1.sample_count is not None or pair.version2.sample_count is not None:
            version1_statistics = dict(pair.version1.sample_statistics)
            version2_statistics = dict(pair.version2.sample_statistics)
            version1_issues = dict(pair.version1.sample_metric_issues)
            version2_issues = dict(pair.version2.sample_metric_issues)
            for variable in _METRIC_FIELDS:
                first = version1_statistics.get(variable)
                second = version2_statistics.get(variable)
                first_issue = version1_issues.get(variable)
                second_issue = version2_issues.get(variable)
                if (
                    first is None
                    and second is None
                    and first_issue == second_issue == "marked_unavailable"
                ):
                    continue
                if (
                    variable in {"event_energy_nj", "interval_energy_nj"}
                    and first is None
                    and second is None
                    and first_issue == second_issue
                    and first_issue is not None
                    and first_issue.startswith("missing_")
                ):
                    continue
                if first is None:
                    diagnostics.append(
                        _omission_diagnostic(
                            pair.version1,
                            variable,
                            first_issue or "missing_sample_statistics",
                        )
                    )
                if second is None:
                    diagnostics.append(
                        _omission_diagnostic(
                            pair.version2,
                            variable,
                            second_issue or "missing_sample_statistics",
                        )
                    )
                if first is None or second is None:
                    continue
                metrics.append(
                    ComparisonMetricInput(
                        identity=pair.identity,
                        variable=variable,
                        version1_value=first.mean,
                        version2_value=second.mean,
                        version1_statistics=first,
                        version2_statistics=second,
                    )
                )
            continue

        version1_metrics = _extract_or_diagnose(pair.version1, diagnostics)
        version2_metrics = _extract_or_diagnose(pair.version2, diagnostics)
        if version1_metrics is None or version2_metrics is None:
            continue
        for variable in _METRIC_FIELDS:
            version1_reason = _metric_omission_reason(pair.version1.payload, variable)
            version2_reason = _metric_omission_reason(pair.version2.payload, variable)
            if (
                variable in {"event_energy_nj", "interval_energy_nj"}
                and getattr(version1_metrics, variable) is None
                and getattr(version2_metrics, variable) is None
                and version1_reason == version2_reason
                and version1_reason is not None
                and version1_reason.startswith("missing_")
            ):
                continue
            if version1_reason is not None:
                diagnostics.append(_omission_diagnostic(pair.version1, variable, version1_reason))
            if version2_reason is not None:
                diagnostics.append(_omission_diagnostic(pair.version2, variable, version2_reason))
            if version1_reason is not None or version2_reason is not None:
                continue
            version1_value = getattr(version1_metrics, variable)
            version2_value = getattr(version2_metrics, variable)
            if version1_value is None or version2_value is None:
                raise AssertionError("metric omission reason must exist for absent values")
            metrics.append(
                ComparisonMetricInput(
                    identity=pair.identity,
                    variable=variable,
                    version1_value=version1_value,
                    version2_value=version2_value,
                )
            )
    return ComparisonInputs(metrics=tuple(metrics), diagnostics=tuple(diagnostics))


def create_diff_comparison_report(
    pairing: PairingResult,
    inputs: ComparisonInputs,
    *,
    thresholds: PercentageThresholdPolicy = PercentageThresholdPolicy(),
) -> dict[str, Any]:
    """Build the authoritative JSON report from paired measurements and diagnostics.

    ``pairs`` contains matched V1/V2 results for the existing terminal renderer.
    ``records`` is the normalized per-test collection, including one-sided results,
    for downstream reports such as Excel.
    """

    metrics_by_identity: dict[PairingIdentity, list[ComparisonMetricInput]] = {}
    for metric in inputs.metrics:
        metrics_by_identity.setdefault(metric.identity, []).append(metric)

    diagnostics = list(inputs.diagnostics)
    pairs: list[dict[str, Any]] = []
    records_with_identity: list[tuple[PairingIdentity, dict[str, Any]]] = []
    for pair in pairing.pairs:
        entries: list[dict[str, Any]] = []
        record_diagnostics = [
            diagnostic
            for diagnostic in inputs.diagnostics
            if diagnostic.identity == pair.identity
        ]
        for metric in sorted(metrics_by_identity.get(pair.identity, []), key=lambda item: item.variable):
            percent = _percent_delta(metric.version2_value, metric.version1_value)
            status = _comparison_status(percent, thresholds)
            if percent is None:
                diagnostic = ComparisonDiagnostic(
                    code="zero_version1_baseline",
                    message=(
                        f"{metric.variable} percentage is unavailable because the version1 value is zero"
                    ),
                    variable=metric.variable,
                    identity=metric.identity,
                )
                diagnostics.append(diagnostic)
                record_diagnostics.append(diagnostic)
            entries.append(
                {
                    "variable": metric.variable,
                    "version1": metric.version1_value,
                    "version2": metric.version2_value,
                    "delta": metric.version2_value - metric.version1_value,
                    "percent": percent,
                    "status": status.value,
                    "reason": _comparison_reason(percent, status),
                    "thresholds": {
                        "basis": "percent_regression",
                        "warning_percent": thresholds.warning_percent,
                        "failure_percent": thresholds.failure_percent,
                    },
                    **(
                        {
                            "version1_statistics": _sample_statistics_to_dict(
                                metric.version1_statistics
                            ),
                            "version2_statistics": _sample_statistics_to_dict(
                                metric.version2_statistics
                            ),
                        }
                        if metric.version1_statistics is not None
                        and metric.version2_statistics is not None
                        else {}
                    ),
                }
            )
        differential_status, reason = _classify_differential_record(
            entries, record_diagnostics
        )
        record = {
            "identity": _identity_to_dict(pair.identity),
            "version1": _report_variant_input(pair.version1),
            "version2": _report_variant_input(pair.version2),
            "metrics": entries,
            "differential_status": differential_status,
            "reason": reason,
            "diagnostics": [diagnostic.to_dict() for diagnostic in record_diagnostics],
        }
        pairs.append(record)
        records_with_identity.append((pair.identity, record))

    for variant, unmatched_results in (
        ("version1", pairing.unmatched_version1),
        ("version2", pairing.unmatched_version2),
    ):
        for result in unmatched_results:
            record_diagnostics = [
                diagnostic
                for diagnostic in inputs.diagnostics
                if diagnostic.identity == result.identity
            ]
            differential_status, reason = _classify_differential_record(
                [], record_diagnostics
            )
            variants = {
                "version1": _missing_report_variant(),
                "version2": _missing_report_variant(),
            }
            variants[variant] = _report_variant_input(result)
            record = {
                "identity": _identity_to_dict(result.identity),
                "version1": variants["version1"],
                "version2": variants["version2"],
                "metrics": [],
                "differential_status": differential_status,
                "reason": reason,
                "diagnostics": [diagnostic.to_dict() for diagnostic in record_diagnostics],
            }
            records_with_identity.append((result.identity, record))

    records = [
        record
        for _, record in sorted(
            records_with_identity, key=lambda item: _identity_sort_key(item[0])
        )
    ]

    return {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "thresholds": {
            "basis": "percent_regression",
            "warning_percent": thresholds.warning_percent,
            "failure_percent": thresholds.failure_percent,
        },
        "pairs": pairs,
        "records": records,
        "diagnostics": [diagnostic.to_dict() for diagnostic in diagnostics],
    }


def write_diff_comparison_report(report: dict[str, Any], output_path: Path) -> Path:
    """Persist the authoritative comparison report as versioned JSON."""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return output_path


def write_diff_excel_report(report: dict[str, Any], output_path: Path) -> Path:
    """Write all differential results, test parameters, and SDK metadata."""

    records = report.get("records")
    if not isinstance(records, list):
        raise ValueError("diff comparison report must contain a records list")

    identity_fields = (
        "feature",
        "config_path",
        "config_hash",
        "partition",
        "mode",
        "board",
        "device",
        "firmware_role",
        "supply_voltage_v",
    )
    identity_keys: set[tuple[Any, ...]] = set()
    valid_records: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("identity"), dict):
            raise ValueError("diff comparison report contains an invalid normalized record")
        identity = record["identity"]
        identity_key = tuple(identity.get(field) for field in identity_fields)
        if identity_key in identity_keys:
            raise ValueError("diff comparison report contains a duplicate test identity")
        identity_keys.add(identity_key)
        valid_records.append(record)

    valid_records.sort(
        key=lambda record: tuple(
            str(record["identity"].get(field) or "") for field in identity_fields
        )
    )

    def variant_for(record: dict[str, Any], side: str) -> dict[str, Any]:
        variant = record.get(side)
        return variant if isinstance(variant, dict) else {}

    def provenance_for(variant: dict[str, Any]) -> dict[str, Any]:
        provenance = variant.get("provenance")
        return provenance if isinstance(provenance, dict) else {}

    def sdk_identity(variant: dict[str, Any]) -> tuple[str | None, str | None]:
        provenance = provenance_for(variant)
        metadata = provenance.get("sisdk_metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        sdk = provenance.get("sisdk")
        sdk = sdk if isinstance(sdk, dict) else {}
        version = (
            metadata.get("version")
            or provenance.get("dut_sdk_version")
            or provenance.get("sisdk_version")
            or sdk.get("version")
        )
        build = (
            metadata.get("build_number")
            or provenance.get("dut_sdk_artifactory_build")
            or provenance.get("sisdk_artifactory_build")
            or provenance.get("build_number")
        )
        return (
            str(version) if version not in (None, "") else None,
            str(build) if build not in (None, "") else None,
        )

    sdk_identities: dict[str, tuple[tuple[str | None, str | None], ...]] = {}
    for side in ("version1", "version2"):
        identities: set[tuple[str | None, str | None]] = set()
        for record in valid_records:
            identity = sdk_identity(variant_for(record, side))
            if identity != (None, None):
                identities.add(identity)
        if not identities:
            identities.add((None, None))
        sdk_identities[side] = tuple(
            sorted(identities, key=lambda item: (item[0] or "", item[1] or ""))
        )

    def sdk_label(side: str, suffix: str) -> str:
        identities = sdk_identities[side]
        labels = [
            f"SiSDK {version or 'version unavailable'} build {build or 'build unavailable'}"
            for version, build in identities
        ]
        return f"{' / '.join(labels)} ({suffix})"

    baseline_label = sdk_label("version1", "baseline")
    candidate_label = sdk_label("version2", "candidate")
    if baseline_label == candidate_label:
        baseline_label += " first side"
        candidate_label += " second side"

    def metadata_sheet_name(side: str) -> str:
        identities = sdk_identities[side]
        version, build = identities[0]
        extra_builds = f"_plus_{len(identities) - 1}" if len(identities) > 1 else ""
        base = f"SiSDK_{version or 'unknown'}_{build or 'unknown'}{extra_builds}"
        invalid_characters = set("[]:*?/\\")
        base = "".join(
            "_" if character in invalid_characters else character for character in base
        ).strip("' ") or "SiSDK_Metadata"
        candidate = base[:31]
        if candidate not in {"Differential Results", "Test Parameters"}:
            return candidate
        suffix = "_Baseline" if side == "version1" else "_Candidate"
        return f"{base[:31 - len(suffix)]}{suffix}"

    metadata_sheet_names = {
        "version1": metadata_sheet_name("version1"),
        "version2": metadata_sheet_name("version2"),
    }
    if metadata_sheet_names["version1"] == metadata_sheet_names["version2"]:
        suffixes = {"version1": "_Baseline", "version2": "_Candidate"}
        for side, suffix in suffixes.items():
            name = metadata_sheet_names[side]
            metadata_sheet_names[side] = f"{name[:31 - len(suffix)]}{suffix}"

    result_headers = (
        "Feature",
        "Configuration",
        "Config Hash",
        "Partition",
        "Mode",
        "Board",
        "Device",
        "DCDC Mode",
        "Supply Voltage [V]",
        "Metric",
        candidate_label,
        baseline_label,
        f"Δ ({candidate_label} − {baseline_label})",
        "Change [%]",
        "Metric Result",
        "Differential Result",
        f"{baseline_label} Run",
        f"{candidate_label} Run",
        "Reason",
    )
    parameter_headers = (
        "Feature",
        "Configuration",
        "Config Hash",
        "Partition",
        "Mode",
        "Board",
        "Device",
        "DCDC Mode",
        "Supply Voltage [V]",
        f"{baseline_label} Test Configuration",
        f"{candidate_label} Test Configuration",
    )
    metadata_headers = (
        "SiSDK Version",
        "Build",
        "Metadata Status",
        "Lockfile Source",
        "Lockfile SHA-256",
        "Library",
        "Version and Channel",
        "Revision",
        "Timestamp",
    )

    workbook = Workbook()
    results = workbook.active
    results.title = "Differential Results"
    parameters = workbook.create_sheet("Test Parameters")
    metadata_sheets = {
        "version1": workbook.create_sheet(metadata_sheet_names["version1"]),
        "version2": workbook.create_sheet(metadata_sheet_names["version2"]),
    }
    results.append(result_headers)
    parameters.append(parameter_headers)
    for worksheet in metadata_sheets.values():
        worksheet.append(metadata_headers)

    row_keys: set[tuple[tuple[Any, ...], str]] = set()

    def configuration_text(variant: dict[str, Any]) -> str:
        configuration = variant.get("test_configuration")
        if isinstance(configuration, (dict, list)):
            return json.dumps(configuration, sort_keys=True)
        return "configuration unavailable"

    def execution_summary(variant: dict[str, Any], label: str) -> str:
        parts = [
            label,
            str(variant.get("execution_status") or "missing_result"),
        ]
        if variant.get("cms_bench_id"):
            parts.append(f"Bench {variant['cms_bench_id']}")
        if variant.get("measured_at"):
            parts.append(str(variant["measured_at"]))
        return " · ".join(parts)

    def metadata_rows(side: str) -> list[list[Any]]:
        metadata_sets: set[tuple[str, str, str, str, str, tuple[str, ...]]] = set()
        for record in valid_records:
            variant = variant_for(record, side)
            provenance = provenance_for(variant)
            metadata = provenance.get("sisdk_metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            version, build = sdk_identity(variant)
            lockfile = metadata.get("conan_lock")
            lockfile = lockfile if isinstance(lockfile, dict) else {}
            libraries = metadata.get("libraries")
            libraries = libraries if isinstance(libraries, list) else []
            if any(not isinstance(entry, str) for entry in libraries):
                raise ValueError(
                    "diff comparison report contains an invalid SiSDK library entry"
                )
            metadata_sets.add(
                (
                    version or "",
                    build or "",
                    str(metadata.get("status") or "metadata unavailable"),
                    str(lockfile.get("source") or ""),
                    str(lockfile.get("sha256") or ""),
                    tuple(libraries),
                )
            )
        if not metadata_sets:
            metadata_sets.add(("", "", "metadata unavailable", "", "", ()))

        rows: list[list[Any]] = []
        for version, build, status, source, sha256, libraries in sorted(metadata_sets):
            for entry in libraries or (None,):
                library = ""
                package_version = ""
                revision = ""
                timestamp = ""
                if entry:
                    reference, separator, revision_time = entry.partition("#")
                    library, _, package_version = reference.partition("/")
                    revision, _, timestamp = revision_time.partition("%")
                    if not separator:
                        revision = ""
                rows.append(
                    [
                        version,
                        build,
                        status,
                        source,
                        sha256,
                        library,
                        package_version,
                        revision,
                        timestamp,
                    ]
                )
        return rows

    for record in valid_records:
        identity = record["identity"]
        identity_key = tuple(identity.get(field) for field in identity_fields)
        variants = {
            side: variant_for(record, side)
            for side in ("version1", "version2")
        }
        parameters.append(
            [
                identity.get("feature") or "Unknown test",
                identity.get("config_path") or "Configuration unavailable",
                identity.get("config_hash") or "",
                identity.get("partition") or "",
                identity.get("mode") or "",
                identity.get("board") or "",
                identity.get("device") or "",
                str(identity.get("firmware_role") or "").upper(),
                identity.get("supply_voltage_v"),
                configuration_text(variants["version1"]),
                configuration_text(variants["version2"]),
            ]
        )
        comparisons = {
            metric.get("variable"): metric
            for metric in record.get("metrics", [])
            if isinstance(metric, dict)
        }
        for variable in _TABLE_METRIC_ORDER:
            row_key = (identity_key, variable)
            if row_key in row_keys:
                raise ValueError("diff comparison report contains a duplicate test metric")
            row_keys.add(row_key)

            comparison = comparisons.get(variable, {})
            if not isinstance(comparison, dict):
                comparison = {}
            observations: dict[str, dict[str, Any]] = {}
            reasons: list[str] = []
            metric_reason = comparison.get("reason")
            if metric_reason:
                reasons.append(str(metric_reason))
            elif record.get("differential_status") == "INCOMPLETE" and record.get("reason"):
                reasons.append(str(record["reason"]))

            for side, label in (
                ("version1", baseline_label),
                ("version2", candidate_label),
            ):
                variant_metrics = variants[side].get("metrics")
                observation = (
                    variant_metrics.get(variable)
                    if isinstance(variant_metrics, dict)
                    else None
                )
                observations[side] = observation if isinstance(observation, dict) else {}
                if not (
                    observations[side].get("available")
                    and observations[side].get("value") is not None
                ):
                    reason = observations[side].get("availability_reason")
                    reasons.append(f"{label}: {reason or 'metric value unavailable'}")

            baseline_value = (
                observations["version1"].get("value")
                if observations["version1"].get("available")
                and observations["version1"].get("value") is not None
                else "N/A"
            )
            candidate_value = (
                observations["version2"].get("value")
                if observations["version2"].get("available")
                and observations["version2"].get("value") is not None
                else "N/A"
            )
            row = [
                identity.get("feature") or "Unknown test",
                identity.get("config_path") or "Configuration unavailable",
                identity.get("config_hash") or "",
                identity.get("partition") or "",
                identity.get("mode") or "",
                identity.get("board") or "",
                identity.get("device") or "",
                str(identity.get("firmware_role") or "").upper(),
                identity.get("supply_voltage_v"),
                _format_metric_name(variable, include_unit=True),
                candidate_value,
                baseline_value,
                comparison.get("delta")
                if comparison.get("delta") is not None
                else "N/A",
                comparison.get("percent")
                if comparison.get("percent") is not None
                else "N/A",
                comparison.get("status") or "UNAVAILABLE",
                record.get("differential_status") or "INCOMPLETE",
                execution_summary(variants["version1"], baseline_label),
                execution_summary(variants["version2"], candidate_label),
                "; ".join(dict.fromkeys(reasons)),
            ]
            results.append(row)
            result_row = results.max_row
            for side, header in (
                ("version1", f"{baseline_label} Run"),
                ("version2", f"{candidate_label} Run"),
            ):
                cell = results.cell(
                    row=result_row,
                    column=result_headers.index(header) + 1,
                )
                cell.hyperlink = f"#'{metadata_sheet_names[side]}'!A1"
                cell.font = Font(color="0563C1", underline="single")

    for side, worksheet in metadata_sheets.items():
        for row in metadata_rows(side):
            worksheet.append(row)

    thresholds = report.get("thresholds")
    thresholds = thresholds if isinstance(thresholds, dict) else {}
    warning_threshold = thresholds.get("warning_percent", 1.5)
    failure_threshold = thresholds.get("failure_percent", 2.0)
    rules_column = len(parameter_headers) + 2
    rule_rows = [
        (
            "Formula",
            f"Change [%] = 100 × ({candidate_label} − {baseline_label}) / {baseline_label}.",
        ),
        (
            "Warning",
            f"Increase ≥ {warning_threshold}% and below the failure threshold.",
        ),
        (
            "Failure",
            f"Increase ≥ {failure_threshold}%, or absolute change ≥ 10%.",
        ),
        ("Pass", "All other available changes."),
        ("Unavailable", "A zero baseline or missing metric prevents comparison."),
    ]
    parameters.cell(row=1, column=rules_column, value="Comparison Rules")
    parameters.cell(row=2, column=rules_column, value="Rule")
    parameters.cell(row=2, column=rules_column + 1, value="Description")
    for offset, rule in enumerate(rule_rows, start=3):
        parameters.cell(row=offset, column=rules_column, value=rule[0])
        parameters.cell(row=offset, column=rules_column + 1, value=rule[1])

    def style_sheet(
        worksheet: Any,
        headers: tuple[str, ...],
        data_row_count: int,
        table_name: str,
        freeze_panes: str,
        widths: tuple[float, ...],
        *,
        row_height: float,
    ) -> tuple[str | None, str | None]:
        worksheet.sheet_view.showGridLines = False
        worksheet.freeze_panes = freeze_panes
        worksheet.row_dimensions[1].height = 38
        for column, width in enumerate(widths, start=1):
            worksheet.column_dimensions[get_column_letter(column)].width = width
        for cell in worksheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(fill_type="solid", fgColor="243746")
            cell.alignment = Alignment(
                horizontal="center", vertical="center", wrap_text=True
            )
            if isinstance(cell.value, str):
                cell.data_type = "s"
        for row_number in range(2, data_row_count + 2):
            worksheet.row_dimensions[row_number].height = row_height
            for cell in worksheet[row_number]:
                cell.alignment = Alignment(vertical="center", wrap_text=True)
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                cell.fill = PatternFill(
                    fill_type="solid",
                    fgColor="EAF1F8" if row_number % 2 == 0 else "FFFFFF",
                )
                cell.border = Border(bottom=Side(style="thin", color="B4C7E7"))
        if not data_row_count:
            return None, None
        table_ref = (
            f"A1:{get_column_letter(len(headers))}{data_row_count + 1}"
        )
        table = Table(displayName=table_name, ref=table_ref)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
            showColumnStripes=False,
        )
        worksheet.add_table(table)
        return table_name, table_ref

    result_row_count = len(valid_records) * len(_TABLE_METRIC_ORDER)
    result_status_columns = (
        result_headers.index("Metric Result") + 1,
        result_headers.index("Differential Result") + 1,
    )
    result_table = style_sheet(
        results,
        result_headers,
        result_row_count,
        "DifferentialResults",
        "C2",
        (
            18, 42, 20, 18, 16, 18, 18, 16, 18, 22,
            30, 30, 36, 15, 18, 20, 48, 48, 54,
        ),
        row_height=60,
    )
    parameter_table = style_sheet(
        parameters,
        parameter_headers,
        len(valid_records),
        "TestParameters",
        "C2",
        (18, 42, 20, 18, 16, 18, 18, 16, 18, 48, 48),
        row_height=48,
    )
    metadata_tables: dict[str, tuple[str | None, str | None]] = {}
    for side, worksheet in metadata_sheets.items():
        metadata_row_count = worksheet.max_row - 1
        table_name = (
            "BaselineSiSDKMetadata"
            if side == "version1"
            else "CandidateSiSDKMetadata"
        )
        metadata_tables[side] = style_sheet(
            worksheet,
            metadata_headers,
            metadata_row_count,
            table_name,
            "C2",
            (20, 14, 22, 24, 68, 34, 40, 46, 22),
            row_height=32,
        )

    for row_number in range(2, results.max_row + 1):
        for header in (candidate_label, baseline_label):
            results.cell(
                row=row_number,
                column=result_headers.index(header) + 1,
            ).number_format = "0.######;-0.######;0"
        results.cell(
            row=row_number,
            column=result_headers.index(
                f"Δ ({candidate_label} − {baseline_label})"
            ) + 1,
        ).number_format = "+0.######;-0.######;0"
        results.cell(
            row=row_number,
            column=result_headers.index("Change [%]") + 1,
        ).number_format = '+0.00"%";-0.00"%";0.00"%"'

    if result_row_count:
        for column in result_status_columns:
            _apply_status_conditional_formatting(
                results,
                column,
                first_data_row=2,
            )

    rules_title = parameters.cell(row=1, column=rules_column)
    rules_title.font = Font(bold=True, color="FFFFFF")
    rules_title.fill = PatternFill(fill_type="solid", fgColor="243746")
    rules_header = parameters[2]
    for cell in rules_header[rules_column - 1 : rules_column + 1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(fill_type="solid", fgColor="5B7184")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for row_number in range(3, 3 + len(rule_rows)):
        parameters.row_dimensions[row_number].height = 54
        for cell in parameters[row_number][rules_column - 1 : rules_column + 1]:
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if isinstance(cell.value, str):
                cell.data_type = "s"
    parameters.column_dimensions[get_column_letter(rules_column)].width = 20
    parameters.column_dimensions[get_column_letter(rules_column + 1)].width = 88

    expected_sheets: dict[str, dict[str, Any]] = {
        results.title: {
            "headers": result_headers,
            "data_row_count": result_row_count,
            "max_row": results.max_row,
            "max_column": results.max_column,
            "table": result_table,
            "freeze_panes": "C2",
            "status_columns": result_status_columns if result_row_count else (),
            "metric_column": result_headers.index("Metric") + 1,
        },
        parameters.title: {
            "headers": parameter_headers,
            "data_row_count": len(valid_records),
            "max_row": parameters.max_row,
            "max_column": parameters.max_column,
            "table": parameter_table,
            "freeze_panes": "C2",
            "status_columns": (),
            "rules_column": rules_column,
            "rules": tuple(rule_rows),
        },
    }
    for side, worksheet in metadata_sheets.items():
        expected_sheets[worksheet.title] = {
            "headers": metadata_headers,
            "data_row_count": worksheet.max_row - 1,
            "max_row": worksheet.max_row,
            "max_column": worksheet.max_column,
            "table": metadata_tables[side],
            "freeze_panes": "C2",
            "status_columns": (),
        }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    _validate_diff_excel_workbook(output_path, expected_sheets)
    return output_path


def _validate_diff_excel_workbook(
    output_path: Path,
    expected_sheets: dict[str, dict[str, Any]],
) -> None:
    """Check the four-sheet report layout and its saved tables."""

    workbook = load_workbook(output_path, data_only=True)
    try:
        expected_names = list(expected_sheets)
        if workbook.sheetnames != expected_names:
            raise ValueError(
                "saved diff comparison workbook does not contain the four expected worksheets"
            )
        for sheet_name, expected in expected_sheets.items():
            worksheet = workbook[sheet_name]
            headers = expected["headers"]
            if worksheet.max_row != expected["max_row"]:
                raise ValueError(
                    f"saved diff comparison workbook has an unexpected row count in {sheet_name}"
                )
            if worksheet.max_column != expected["max_column"]:
                raise ValueError(
                    f"saved diff comparison workbook has an unexpected column count in {sheet_name}"
                )
            actual_headers = tuple(
                worksheet.cell(row=1, column=column).value
                for column in range(1, len(headers) + 1)
            )
            if actual_headers != headers:
                raise ValueError(
                    f"saved diff comparison workbook headers do not match in {sheet_name}"
                )
            if worksheet.freeze_panes != expected["freeze_panes"]:
                raise ValueError(
                    f"saved diff comparison workbook has unexpected frozen panes in {sheet_name}"
                )
            table_name, table_ref = expected["table"]
            if table_name is None:
                if worksheet.tables:
                    raise ValueError(
                        f"saved diff comparison workbook has an unexpected table in {sheet_name}"
                    )
            elif (
                set(worksheet.tables) != {table_name}
                or worksheet.tables[table_name].ref != table_ref
            ):
                raise ValueError(
                    f"saved diff comparison workbook has an unexpected table range in {sheet_name}"
                )

            status_columns = expected["status_columns"]
            if len(worksheet.conditional_formatting) != len(status_columns):
                raise ValueError(
                    f"saved diff comparison workbook is missing result highlighting in {sheet_name}"
                )
            for column in status_columns:
                column_letter = get_column_letter(column)
                expected_range = (
                    f"{column_letter}2:"
                    f"{column_letter}{expected['data_row_count'] + 1}"
                )
                matching_ranges = [
                    cell_range
                    for cell_range in worksheet.conditional_formatting
                    if str(cell_range.sqref) == expected_range
                ]
                if len(matching_ranges) != 1:
                    raise ValueError(
                        f"saved diff comparison workbook has an unexpected highlight range in {sheet_name}"
                    )
                rules = worksheet.conditional_formatting[matching_ranges[0]]
                if len(rules) != 5:
                    raise ValueError(
                        f"saved diff comparison workbook has incomplete status highlights in {sheet_name}"
                    )

            metric_column = expected.get("metric_column")
            if metric_column is not None and any(
                worksheet.cell(row=row, column=metric_column).value is None
                for row in range(2, expected["data_row_count"] + 2)
            ):
                raise ValueError(
                    "saved diff comparison workbook contains a result row without a metric"
                )

            rules_column = expected.get("rules_column")
            if rules_column is not None:
                if worksheet.cell(row=1, column=rules_column).value != "Comparison Rules":
                    raise ValueError(
                        "saved diff comparison workbook is missing comparison rules"
                    )
                expected_rules = (("Rule", "Description"), *expected["rules"])
                for offset, rule in enumerate(expected_rules, start=2):
                    actual_rule = (
                        worksheet.cell(row=offset, column=rules_column).value,
                        worksheet.cell(row=offset, column=rules_column + 1).value,
                    )
                    if actual_rule != rule:
                        raise ValueError(
                            "saved diff comparison workbook has unexpected comparison rules"
                        )
    finally:
        workbook.close()


def _apply_status_conditional_formatting(
    worksheet: Any,
    column: int,
    *,
    first_data_row: int = 2,
) -> None:
    """Highlight one result column so metric and test outcomes stand out."""

    if worksheet.max_row < 2:
        return
    column_letter = get_column_letter(column)
    cell_range = f"{column_letter}{first_data_row}:{column_letter}{worksheet.max_row}"
    status_colors = {
        "PASS": ("D9EAD3", "008000"),
        "WARNING": ("FFF2CC", "C65911"),
        "FAIL": ("F4CCCC", "FF0000"),
        "INCOMPLETE": ("FCE5CD", "C65911"),
        "UNAVAILABLE": ("FCE4D6", "C65911"),
    }
    for status, (fill_color, font_color) in status_colors.items():
        worksheet.conditional_formatting.add(
            cell_range,
            FormulaRule(
            formula=[f'{column_letter}{first_data_row}="{status}"'],
                stopIfTrue=True,
                fill=PatternFill(fill_type="solid", fgColor=fill_color),
                font=Font(color=font_color),
            ),
        )


def _render_legacy_diff_comparison_table(report: dict[str, Any]) -> str:
    """Render a terminal-friendly differential comparison table from a JSON report."""

    pairs = report.get("pairs")
    if not isinstance(pairs, list):
        raise ValueError("diff comparison report must contain a pairs list")

    tables: list[str] = []
    for pair in pairs:
        if not isinstance(pair, dict):
            raise ValueError("diff comparison report pair must be an object")
        identity = pair.get("identity")
        metrics = pair.get("metrics")
        if not isinstance(identity, dict) or not isinstance(metrics, list):
            raise ValueError("diff comparison report pair has invalid identity or metrics")
        metric_by_name = {
            str(metric.get("variable")): metric
            for metric in metrics
            if isinstance(metric, dict) and str(metric.get("variable", ""))
        }
        rows = [metric_by_name[name] for name in _TABLE_METRIC_ORDER if name in metric_by_name]
        if not rows:
            continue
        include_metric_units = len(_units_for_rows(rows)) > 1
        table_rows = [
            (
                _format_metric_name(
                    str(metric["variable"]), include_unit=include_metric_units
                ),
                _format_number(metric.get("version2")),
                _format_number(metric.get("version1")),
                _format_number(metric.get("delta"), signed=True),
                _format_percent(metric.get("percent")),
                _format_status(str(metric.get("status", "UNAVAILABLE"))),
            )
            for metric in rows
        ]
        tables.extend(
            (
                _table_title(identity),
                _render_terminal_table_with_sisdk(pair, 
                    (_metric_header(rows), "Version 2", "Version 1", "Δ (v2 − v1)", "Change", "Result"),
                    table_rows,
                ),
                "",
            )
        )
    return "\n".join(tables).rstrip() if tables else "No comparable metrics."


def _normalized_differential_summary(records: list[dict[str, Any]]) -> str:
    """Count test-level outcomes from the same records rendered above."""

    counts = {"PASS": 0, "FAIL": 0, "INCOMPLETE": 0}
    for record in records:
        counts[_normalized_record_status(record)] += 1
    return (
        "Differential summary: "
        f"Passed {counts['PASS']} | Failed {counts['FAIL']} | "
        f"Incomplete {counts['INCOMPLETE']}"
    )


def _normalized_record_status(record: dict[str, Any]) -> str:
    """Treat absent or unknown test-level classifications as incomplete."""

    status = record.get("differential_status")
    if isinstance(status, str) and status in {"PASS", "FAIL", "INCOMPLETE"}:
        return status
    return "INCOMPLETE"


def render_diff_comparison_table(report: dict[str, Any]) -> str:
    """Render normalized differential records, including incomplete tests."""

    records = report.get("records")
    if not isinstance(records, list):
        # Preserve support for comparison JSON written before normalized records
        # were added to the report schema.
        return _render_legacy_diff_comparison_table(report)

    tables: list[str] = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("diff comparison report record must be an object")
        identity = record.get("identity")
        metrics = record.get("metrics")
        if not isinstance(identity, dict) or not isinstance(metrics, list):
            raise ValueError("diff comparison report record has invalid identity or metrics")

        comparisons = {
            str(metric.get("variable")): metric
            for metric in metrics
            if isinstance(metric, dict) and str(metric.get("variable", ""))
        }
        variants = {
            name: record.get(name) if isinstance(record.get(name), dict) else {}
            for name in ("version1", "version2")
        }
        table_rows: list[tuple[str, ...]] = []
        for variable in _TABLE_METRIC_ORDER:
            comparison = comparisons.get(variable, {})
            version2_value, version2_reason = _normalized_metric_observation(
                variants["version2"], variable, comparison, "version2", "V2"
            )
            version1_value, version1_reason = _normalized_metric_observation(
                variants["version1"], variable, comparison, "version1", "V1"
            )
            reasons = ([str(comparison["reason"])] if comparison.get("reason") else []) + [
                reason
                for reason in (version1_reason, version2_reason)
                if reason
            ]
            table_rows.append(
                (
                    _format_metric_name(variable, include_unit=True),
                    version2_value,
                    version1_value,
                    _format_number(comparison.get("delta"), signed=True),
                    _format_percent(comparison.get("percent")),
                    _format_status(str(comparison.get("status", "UNAVAILABLE"))),
                    "; ".join(dict.fromkeys(reasons)),
                )
            )

        tables.extend(
            (
                _normalized_table_title(identity),
                _normalized_identity_setup(identity),
                _normalized_variant_run_line(record, "version1"),
                _normalized_variant_run_line(record, "version2"),
                f"Differential result: {_normalized_record_status(record)}",
            )
        )
        if record.get("reason"):
            tables.append(f"Reason: {record['reason']}")
        version2_header = _normalized_sdk_column_label(record, "version2", "Version 2")
        version1_header = _normalized_sdk_column_label(record, "version1", "Version 1")
        headers = (
            "Metric",
            version2_header,
            version1_header,
            "Delta (V2 - V1)",
            "Change",
            "Result",
            "Reason",
        )
        tables.extend(
            (
                _render_terminal_table(
                    headers,
                    table_rows,
                ),
                "",
            )
        )

    summary = _normalized_differential_summary(records)
    if not tables:
        return f"No comparable metrics.\n\n{summary}"
    tables.append(summary)
    return "\n".join(tables).rstrip()


def _normalized_table_title(identity: dict[str, Any]) -> str:
    """Show the logical test identity and its DCDC firmware mode."""

    role = str(identity.get("firmware_role") or "unknown").upper()
    title = (
        f"### {identity.get('feature', 'unknown feature')} | "
        f"{identity.get('config_path', 'unknown config')} | DCDC mode: {role}"
    )
    if identity.get("config_hash"):
        title += f" | Config hash: {identity['config_hash']}"
    return title


def _normalized_identity_setup(identity: dict[str, Any]) -> str:
    """Render board and test setup identity retained in the normalized record."""

    setup_fields = (
        ("Board", identity.get("board")),
        ("Device", identity.get("device")),
        (
            "Supply voltage",
            None
            if identity.get("supply_voltage_v") is None
            else f"{identity['supply_voltage_v']} V",
        ),
        ("Partition", identity.get("partition")),
        ("Run mode", identity.get("mode")),
    )
    details = [f"{label}: {value}" for label, value in setup_fields if value not in (None, "")]
    return "Setup: " + (" | ".join(details) if details else "N/A")


def _normalized_metric_observation(
    variant: dict[str, Any],
    variable: str,
    comparison: dict[str, Any],
    comparison_field: str,
    label: str,
) -> tuple[str, str | None]:
    """Return one side's display value and its availability reason."""

    observations = variant.get("metrics")
    if isinstance(observations, dict) and variable in observations:
        observation = observations[variable]
        if isinstance(observation, dict):
            value = observation.get("value")
            if (
                observation.get("available") is True
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
            ):
                return _format_number(value), None
            reason = observation.get("availability_reason") or "metric_value_unavailable"
            return "N/A", f"{label}: {reason}"
        return "N/A", f"{label}: invalid_metric_observation"

    # Older normalized schemas kept side values only on comparable metrics.
    value = comparison.get(comparison_field)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _format_number(value), None
    return "N/A", None


def _normalized_sdk_column_label(
    record: dict[str, Any], variant_name: str, fallback: str
) -> str:
    variant = record.get(variant_name)
    if not isinstance(variant, dict):
        return fallback
    provenance = variant.get("provenance")
    if not isinstance(provenance, dict):
        return fallback
    sisdk = (
        provenance.get("dut_sdk_version")
        or provenance.get("sisdk_version")
        or provenance.get("sdk_version")
    )
    if not sisdk and isinstance(provenance.get("sisdk"), dict):
        sisdk = provenance["sisdk"].get("version")
    return f"SiSDK {sisdk}" if isinstance(sisdk, str) and sisdk else fallback


def _normalized_variant_run_line(record: dict[str, Any], variant_name: str) -> str:
    """Show each version's SDK provenance, execution status, Bench, and time."""

    variant = record.get(variant_name)
    if not isinstance(variant, dict):
        variant = {}
    provenance = variant.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}

    details = [_normalized_sdk_column_label(record, variant_name, "SiSDK N/A")]
    sdk_build = (
        provenance.get("dut_sdk_artifactory_build")
        or provenance.get("sisdk_artifactory_build")
        or provenance.get("build_number")
    )
    if sdk_build:
        details.append(f"Build {sdk_build}")
    details.append(f"status {variant.get('execution_status') or 'unknown'}")
    if variant.get("cms_bench_id"):
        details.append(f"CMS Bench {variant['cms_bench_id']}")
    if variant.get("measured_at"):
        details.append(f"measured {variant['measured_at']}")
    label = "V1" if variant_name == "version1" else "V2"
    return f"{label} run: " + " | ".join(details)


def _table_title(identity: dict[str, Any]) -> str:
    return "### {feature} — {config_path} — {firmware_role}".format(
        feature=identity.get("feature", "unknown feature"),
        config_path=identity.get("config_path", "unknown config"),
        firmware_role=identity.get("firmware_role", "unknown role"),
    )


def _format_metric_name(variable: str, *, include_unit: bool = False) -> str:
    """Make known metric names concise without changing report keys."""

    name = (
        variable.removesuffix("_current_ma")
        .removesuffix("_energy_nj")
        .replace("_", " ")
    )
    unit = _METRIC_UNITS.get(variable)
    return f"{name} [{unit}]" if include_unit and unit else name


def _units_for_rows(rows: list[dict[str, Any]]) -> set[str]:
    return {
        _METRIC_UNITS[variable]
        for metric in rows
        if (variable := str(metric.get("variable", ""))) in _METRIC_UNITS
    }


def _metric_header(rows: list[dict[str, Any]]) -> str:
    units = _units_for_rows(rows)
    if len(units) == 1:
        return f"Metric [{next(iter(units))}]"
    return "Metric"


def _render_terminal_table_with_sisdk(
    pair: dict[str, Any], headers: tuple[str, ...], rows: list[tuple[str, ...]]
) -> str:
    """Replace generic variant labels with their recorded SiSDK versions."""

    concrete_headers = list(headers)
    concrete_headers[1] = _sisdk_column_label(pair, "version2", concrete_headers[1])
    concrete_headers[2] = _sisdk_column_label(pair, "version1", concrete_headers[2])
    return _render_terminal_table(tuple(concrete_headers), rows)


def _sisdk_column_label(pair: dict[str, Any], variant: str, fallback: str) -> str:
    """Return the concrete SiSDK version recorded for one comparison input."""

    variant_input = pair.get(variant)
    if not isinstance(variant_input, dict):
        return fallback
    provenance = variant_input.get("provenance")
    if not isinstance(provenance, dict):
        return fallback
    sisdk = provenance.get("sisdk_version")
    if not sisdk and isinstance(provenance.get("sisdk"), dict):
        sisdk = provenance["sisdk"].get("version")
    return f"SiSDK {sisdk}" if isinstance(sisdk, str) and sisdk else fallback


def _format_number(value: Any, *, signed: bool = False) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "N/A"
    number = float(value)
    if number == 0:
        return "0"
    rendered = f"{abs(number):.6f}".rstrip("0").rstrip(".")
    if signed:
        return f"{'+' if number > 0 else '-'}{rendered}"
    return f"{'-' if number < 0 else ''}{rendered}"


def _format_percent(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "N/A"
    number = float(value)
    return f"{number:+.2f}%" if number else "0.00%"


def _format_status(status: str) -> str:
    return {
        "PASS": "✓ PASS",
        "WARNING": "! WARN",
        "FAIL": "✗ FAIL",
        "UNAVAILABLE": "UNAVAILABLE",
    }.get(status, status)


def _render_terminal_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    """Return a compact aligned box table suitable for PowerShell and CI logs."""

    widths = [max(len(header), *(len(row[index]) for row in rows)) for index, header in enumerate(headers)]
    border = lambda left, fill, join, right: left + join.join(fill * (width + 2) for width in widths) + right
    render_row = lambda values: "│" + "│".join(
        f" {value:<{width}} " for value, width in zip(values, widths)
    ) + "│"
    return "\n".join(
        (
            border("┌", "─", "┬", "┐"),
            render_row(headers),
            border("├", "─", "┼", "┤"),
            *(render_row(row) for row in rows),
            border("└", "─", "┴", "┘"),
        )
    )


def _percent_delta(version2_value: float, version1_value: float) -> float | None:
    if version1_value == 0:
        return None
    return 100 * (version2_value - version1_value) / version1_value


def _comparison_status(
    percent: float | None, thresholds: PercentageThresholdPolicy
) -> ComparisonStatus:
    if percent is None:
        return ComparisonStatus.UNAVAILABLE
    if abs(percent) >= 10:
        return ComparisonStatus.FAIL
    if percent >= thresholds.failure_percent:
        return ComparisonStatus.FAIL
    if percent >= thresholds.warning_percent:
        return ComparisonStatus.WARNING
    return ComparisonStatus.PASS


def _comparison_reason(percent: float | None, status: ComparisonStatus) -> str | None:
    if percent is None or status is ComparisonStatus.UNAVAILABLE:
        return None
    if abs(percent) >= 10:
        return "Requires investigation. Power consumption range too large."
    if status is ComparisonStatus.PASS:
        return "Performance increased" if percent < 0 else "Within acceptable range"
    if percent >= 5:
        return "Power consumption critically increased"
    return "Power consumption increased"


def _identity_to_dict(identity: PairingIdentity) -> dict[str, Any]:
    return {
        "feature": identity.feature,
        "config_path": identity.config_path,
        "config_hash": identity.config_hash,
        "partition": identity.partition,
        "mode": identity.mode,
        "board": identity.board,
        "device": identity.device,
        "firmware_role": identity.firmware_role,
        "supply_voltage_v": identity.supply_voltage_v,
    }


def _report_variant_input(result: VariantResult) -> dict[str, Any]:
    """Extract a present variant's timing, bench, and firmware report metadata."""

    test_run = result.payload.get("test_run")
    if not isinstance(test_run, dict):
        test_run = {}
    storage = result.payload.get("storage")
    if not isinstance(storage, dict):
        storage = {}
    return {
        "artifact_path": result.path.as_posix(),
        "execution_status": test_run.get("status"),
        "measured_at": test_run.get("measured_at"),
        "cms_bench_id": storage.get("cms_bench_id"),
        "provenance": result.payload.get("firmware", {}),
        "test_configuration": result.payload.get("test_configuration"),
        **(
            {"sample_count": result.sample_count}
            if result.sample_count is not None
            else {}
        ),
        "metrics": _report_variant_metrics(result),
    }


def _report_variant_metrics(result: VariantResult) -> dict[str, dict[str, Any]]:
    """Return each available metric value and an explicit reason when it is absent."""

    payload = result.payload
    if result.sample_count is not None:
        statistics_by_metric = dict(result.sample_statistics)
        issues_by_metric = dict(result.sample_metric_issues)
        observations: dict[str, dict[str, Any]] = {}
        for variable in _METRIC_FIELDS:
            summary = statistics_by_metric.get(variable)
            if summary is not None:
                observations[variable] = {
                    "value": summary.mean,
                    "available": True,
                    "availability_reason": None,
                }
            else:
                availability_reason = issues_by_metric.get(
                    variable, "missing_sample_statistics"
                )
                if availability_reason == "marked_unavailable":
                    availability_reason = _metric_status_reason(
                        result.payload, variable
                    ) or availability_reason
                observations[variable] = {
                    "value": None,
                    "available": False,
                    "availability_reason": availability_reason,
                }
        return observations

    result_metric = payload.get("result_metric") if isinstance(payload, dict) else None
    observations: dict[str, dict[str, Any]] = {}
    summary_metrics = {
        "sleep_current_ma": ("Interval", "i_mean_ma"),
        "event_energy_nj": ("Event", "e_mean_nj"),
        "interval_energy_nj": ("Interval", "e_mean_nj"),
    }

    for variable in _METRIC_FIELDS:
        value: float | None = None
        try:
            if not isinstance(payload, dict):
                reason = "invalid_result_payload"
            elif not isinstance(result_metric, dict):
                reason = "missing_result_metric"
            else:
                reason = _metric_omission_reason(payload, variable)
                if reason is None:
                    if variable in summary_metrics:
                        meas_type, field = summary_metrics[variable]
                        value = _summary_metric(payload, meas_type, field)
                    else:
                        value = _optional_current(result_metric, variable)
                    if value is None:
                        reason = "null_metric"
        except ResultMetricParseError as exc:
            reason = str(exc)

        if reason is None:
            observations[variable] = {
                "value": value,
                "available": True,
                "availability_reason": None,
            }
            continue

        if reason == "marked_unavailable":
            reason = _metric_status_reason(payload, variable) or reason
        observations[variable] = {
            "value": None,
            "available": False,
            "availability_reason": reason,
        }

    return observations


def _missing_report_variant() -> dict[str, Any]:
    """Return missing-result metadata and mark every metric unavailable."""

    return {
        "artifact_path": None,
        "execution_status": "missing_result",
        "measured_at": None,
        "cms_bench_id": None,
        "provenance": {},
        "metrics": {
            variable: {
                "value": None,
                "available": False,
                "availability_reason": "missing_result",
            }
            for variable in _METRIC_FIELDS
        },
    }


def _classify_differential_record(
    metrics: list[dict[str, Any]], diagnostics: list[ComparisonDiagnostic]
) -> tuple[str, str | None]:
    """Return a test-level status and reason from its metric results and diagnostics.

    A failing metric takes precedence; otherwise diagnostics or an empty metric set
    make the record INCOMPLETE. A record with comparable, non-failing metrics is PASS.
    """

    failing_metrics = [
        metric
        for metric in metrics
        if metric.get("status") == ComparisonStatus.FAIL.value
    ]
    if failing_metrics:
        reasons = list(dict.fromkeys(
            str(metric["reason"])
            for metric in failing_metrics
            if metric.get("reason")
        ))
        return "FAIL", "; ".join(reasons) or "Power consumption increased"

    if diagnostics:
        reason_messages = list(
            dict.fromkeys(diagnostic.message for diagnostic in diagnostics)
        )
        return "INCOMPLETE", "; ".join(reason_messages)
    if not metrics:
        return "INCOMPLETE", "No comparable metrics are available."
    reasons = list(dict.fromkeys(
        str(metric["reason"])
        for metric in metrics
        if metric.get("reason")
    ))
    return "PASS", "; ".join(reasons) if reasons else None


def _extract_or_diagnose(
    result: VariantResult, diagnostics: list[ComparisonDiagnostic]
) -> MeasurementMetrics | None:
    try:
        return extract_measurement_metrics(result.payload)
    except ResultMetricParseError as exc:
        diagnostics.append(
            ComparisonDiagnostic(
                code="malformed_result_metric",
                message=str(exc),
                variant=result.variant,
                identity=result.identity,
            )
        )
        return None


def _metric_omission_reason(payload: dict[str, Any], variable: str) -> str | None:
    summary_metric_types = {
        "sleep_current_ma": ("Interval", "i_mean_ma"),
        "event_energy_nj": ("Event", "e_mean_nj"),
        "interval_energy_nj": ("Interval", "e_mean_nj"),
    }
    if variable in summary_metric_types:
        meas_type, field = summary_metric_types[variable]
        summary = _summary_entry(payload, meas_type)
        if summary is None:
            return f"missing_{meas_type.lower()}_summary"
        if field not in summary:
            return "missing_metric"
        return "null_metric" if summary[field] is None else None

    result_metric = payload.get("result_metric")
    if not isinstance(result_metric, dict):
        return "missing_result_metric"
    if variable not in result_metric:
        return "missing_metric"
    metric_status = result_metric.get("metric_status", {})
    if isinstance(metric_status, dict) and "unavailable" in str(metric_status.get(variable, "")).lower():
        return "marked_unavailable"
    if result_metric[variable] is None:
        return "null_metric"
    return None


def _metric_status_reason(payload: dict[str, Any], variable: str) -> str | None:
    result_metric = payload.get("result_metric")
    if not isinstance(result_metric, dict):
        return None
    metric_status = result_metric.get("metric_status")
    if not isinstance(metric_status, dict):
        return None
    status = metric_status.get(variable)
    return status if isinstance(status, str) and status else None


def _omission_diagnostic(
    result: VariantResult, variable: str, reason: str
) -> ComparisonDiagnostic:
    return ComparisonDiagnostic(
        code=reason,
        message=f"{variable} is not available for comparison: {reason}",
        variant=result.variant,
        variable=variable,
        identity=result.identity,
    )


def _interval_sleep_current(payload: dict[str, Any]) -> float | None:
    return _summary_metric(payload, "Interval", "i_mean_ma")


def _summary_metric(payload: dict[str, Any], meas_type: str, field: str) -> float | None:
    summary = _summary_entry(payload, meas_type)
    return _optional_number(summary, field) if summary is not None else None


def _summary_entry(payload: dict[str, Any], meas_type: str) -> dict[str, Any] | None:
    summaries = payload.get("result_summary")
    if summaries is None:
        return None
    if not isinstance(summaries, list):
        raise ResultMetricParseError("measurement result result_summary must be a list")
    matches: list[dict[str, Any]] = []
    for index, summary in enumerate(summaries, start=1):
        if not isinstance(summary, dict):
            raise ResultMetricParseError(f"result_summary entry {index} must be an object")
        if summary.get("meas_type") == meas_type:
            matches.append(summary)
    if not matches:
        return None
    if len(matches) != 1:
        raise ResultMetricParseError(f"result_summary has multiple {meas_type} entries")
    return matches[0]


def _optional_current(payload: dict[str, Any], field: str) -> float | None:
    return _optional_number(payload, field)


def _optional_number(payload: dict[str, Any], field: str) -> float | None:
    value = payload.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResultMetricParseError(f"metric {field!r} must be a number or null")
    return float(value)


def pair_downloaded_differential_results(
    version1_root: Path,
    version2_root: Path,
    paired_plan_path: Path,
) -> PairingResult:
    """Pair version1 and version2 results from retained differential artifacts.

    ``paired_plan_path`` is authoritative for the DUT firmware role.  Raw
    result filenames and their modification times are deliberately ignored.
    """

    plan = _load_paired_plan(paired_plan_path)
    _validate_differential_sample_sets(plan, version1_root, version2_root)
    roles = _load_firmware_roles(paired_plan_path, plan=plan)
    sample_count = plan["samples"] if "samples" in plan else None
    version1_results = _load_variant_results(
        "version1", version1_root, roles, sample_count=sample_count
    )
    version2_results = _load_variant_results(
        "version2", version2_root, roles, sample_count=sample_count
    )
    if "samples" in plan:
        version1_results = _aggregate_sample_results(version1_results, sample_count)
        version2_results = _aggregate_sample_results(version2_results, sample_count)
    _raise_for_duplicate_identities(version1_results, "version1")
    _raise_for_duplicate_identities(version2_results, "version2")

    version1_by_identity = {result.identity: result for result in version1_results}
    version2_by_identity = {result.identity: result for result in version2_results}
    identities = sorted(set(version1_by_identity) | set(version2_by_identity), key=_identity_sort_key)

    pairs: list[ResultPair] = []
    unmatched_version1: list[VariantResult] = []
    unmatched_version2: list[VariantResult] = []
    for identity in identities:
        version1 = version1_by_identity.get(identity)
        version2 = version2_by_identity.get(identity)
        if version1 is not None and version2 is not None:
            pairs.append(ResultPair(identity=identity, version1=version1, version2=version2))
        elif version1 is not None:
            unmatched_version1.append(version1)
        elif version2 is not None:
            unmatched_version2.append(version2)

    return PairingResult(
        pairs=tuple(pairs),
        unmatched_version1=tuple(unmatched_version1),
        unmatched_version2=tuple(unmatched_version2),
    )


def _load_paired_plan(plan_path: Path) -> dict[str, Any]:
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DifferentialPairingError(f"cannot read paired plan: {plan_path}") from exc
    except json.JSONDecodeError as exc:
        raise DifferentialPairingError(f"paired plan is not valid JSON: {plan_path}") from exc
    if not isinstance(plan, dict):
        raise DifferentialPairingError("paired plan must be a JSON object")
    return plan


def _validate_differential_sample_sets(
    plan: dict[str, Any],
    version1_root: Path,
    version2_root: Path,
) -> None:
    """Validate repeated differential samples before the single-result pairing path."""

    if "samples" not in plan:
        return
    sample_count = plan.get("samples")
    if type(sample_count) is not int or sample_count < 1:
        raise DifferentialPairingError("paired plan samples must be a positive integer")
    selector = plan.get("selector")
    if not isinstance(selector, dict) or selector.get("config") != "default":
        raise DifferentialPairingError("sampled differential plans must select the default config")
    variable_filters = plan.get("variable_filters", [])
    if variable_filters != []:
        raise DifferentialPairingError("sampled differential plans cannot use variable filters")

    jobs = plan.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise DifferentialPairingError("sampled paired plan must contain jobs")

    expected: dict[tuple[str, str, str, str, str], dict[int, tuple[str, str, float | None]]] = {}
    metadata_by_identity: dict[tuple[str, str, str, str, str], tuple[str, str, float | None]] = {}
    role_sets: dict[tuple[str, str, str, str], set[str]] = {}
    for index, job in enumerate(jobs, start=1):
        source = f"paired plan job {index}"
        if not isinstance(job, dict):
            raise DifferentialPairingError(f"{source} must be an object")
        identity = _plan_result_key(job, source=source)
        role = identity[4]
        if role not in {"dcdc", "no_dcdc"}:
            raise DifferentialPairingError(f"{source} has unsupported firmware role: {role}")
        sample_index = job.get("sample_index")
        if type(sample_index) is not int or not 1 <= sample_index <= sample_count:
            raise DifferentialPairingError(
                f"{source} sample_index must be between 1 and {sample_count}"
            )
        supply_value = job.get("supply_v")
        if supply_value in (None, ""):
            planned_supply = None
        elif isinstance(supply_value, bool):
            raise DifferentialPairingError(f"{source} supply_v must be numeric")
        else:
            try:
                planned_supply = float(supply_value)
            except (TypeError, ValueError) as exc:
                raise DifferentialPairingError(f"{source} supply_v must be numeric") from exc
            if not math.isfinite(planned_supply):
                raise DifferentialPairingError(f"{source} supply_v must be finite")
        metadata = (
            _text_or_empty(job, "partition", source=source),
            _text_or_empty(job, "board", source=source),
            planned_supply,
        )
        previous_metadata = metadata_by_identity.setdefault(identity, metadata)
        if previous_metadata != metadata:
            raise DifferentialPairingError(
                f"sample jobs disagree on configuration or firmware metadata: {identity}"
            )
        samples_for_identity = expected.setdefault(identity, {})
        if sample_index in samples_for_identity:
            raise DifferentialPairingError(
                f"paired plan repeats sample {sample_index} for identity: {identity}"
            )
        samples_for_identity[sample_index] = metadata
        role_sets.setdefault(identity[:4], set()).add(role)

    wanted_samples = set(range(1, sample_count + 1))
    for identity, samples_for_identity in expected.items():
        observed_samples = set(samples_for_identity)
        if observed_samples != wanted_samples:
            missing = sorted(wanted_samples - observed_samples)
            raise DifferentialPairingError(
                f"paired plan sample set is incomplete for {identity}; missing samples {missing}"
            )
    for config_identity, roles in role_sets.items():
        if roles != {"dcdc", "no_dcdc"}:
            raise DifferentialPairingError(
                f"sampled paired plan must include DCDC and NO_DCDC jobs for {config_identity}"
            )

    observed: dict[str, dict[tuple[str, str, str, str, str], set[int]]] = {
        "version1": {},
        "version2": {},
    }
    sdk_versions: dict[str, set[str]] = {"version1": set(), "version2": set()}
    environments: dict[
        tuple[str, str, str, str, str], tuple[str, str, float | None]
    ] = {}
    for variant, root in (("version1", version1_root), ("version2", version2_root)):
        if not root.is_dir():
            raise DifferentialPairingError(f"{variant} result root does not exist: {root}")
        seen = observed[variant]
        for path in sorted(root.rglob("*.json")):
            payload = _load_result_payload(path)
            if payload is None:
                continue
            result_key = _result_key(payload, source=str(path))
            test_run = _required_object(payload, "test_run", source=str(path))
            dataset = _required_object(payload, "dataset", source=str(path))
            firmware = _required_object(payload, "firmware", source=str(path))
            role = _required_text(firmware, "firmware_role", source=str(path))
            if role not in {"dcdc", "no_dcdc"}:
                raise DifferentialPairingError(f"{path} has an unsupported firmware role: {role}")
            identity = (*result_key, role)
            planned_metadata = metadata_by_identity.get(identity)
            if planned_metadata is None:
                raise DifferentialPairingError(f"sample result does not match a paired-plan job: {path}")
            sample_index = test_run.get("sample_index")
            if type(sample_index) is not int or sample_index not in expected[identity]:
                raise DifferentialPairingError(f"{path} has an unexpected or missing sample_index")
            samples_for_identity = seen.setdefault(identity, set())
            if sample_index in samples_for_identity:
                raise DifferentialPairingError(
                    f"{variant} has duplicate sample {sample_index} for identity: {identity}"
                )
            samples_for_identity.add(sample_index)

            partition, planned_board, planned_supply = planned_metadata
            raw_partition = dataset.get("partition")
            if raw_partition is not None:
                observed_partition = _text_or_empty(dataset, "partition", source=str(path))
                if observed_partition != partition:
                    raise DifferentialPairingError(f"{path} partition does not match its paired-plan job")
            board = _required_text(firmware, "board", source=str(path))
            device = _required_text(firmware, "device", source=str(path))
            if planned_board and board != planned_board:
                raise DifferentialPairingError(f"{path} board does not match its paired-plan job")
            parameters = payload.get("parameters")
            if not isinstance(parameters, dict):
                raise DifferentialPairingError(f"{path} has no object field 'parameters'")
            supply = _optional_supply_voltage(parameters, source=str(path))
            if planned_supply is not None and (
                supply is None or not math.isclose(supply, planned_supply, rel_tol=0.0, abs_tol=1e-9)
            ):
                raise DifferentialPairingError(f"{path} supply voltage does not match its paired-plan job")
            environment = (board, device, supply)
            previous_environment = environments.setdefault(identity, environment)
            if previous_environment != environment:
                raise DifferentialPairingError(
                    f"sample results disagree on board, device, or supply voltage for {identity}"
                )

            result_variant = _required_text(firmware, "variant", source=str(path))
            if result_variant != variant:
                raise DifferentialPairingError(
                    f"{path} firmware variant is {result_variant!r}; expected {variant!r}"
                )
            firmware_sdk = _required_text(firmware, "dut_sdk_version", source=str(path))
            dataset_sdk = _required_text(dataset, "sdk_version", source=str(path))
            if firmware_sdk != dataset_sdk:
                raise DifferentialPairingError(f"{path} SDK version fields disagree")
            sdk_versions[variant].add(firmware_sdk)

        for identity, sample_jobs in expected.items():
            actual_samples = seen.get(identity, set())
            expected_samples = set(sample_jobs)
            if actual_samples != expected_samples:
                missing = sorted(expected_samples - actual_samples)
                raise DifferentialPairingError(
                    f"{variant} sample set is incomplete for {identity}; missing samples {missing}"
                )
        if len(sdk_versions[variant]) != 1:
            raise DifferentialPairingError(
                f"{variant} samples do not resolve to one consistent SDK version"
            )


def _load_firmware_roles(
    plan_path: Path,
    *,
    plan: dict[str, Any] | None = None,
) -> dict[tuple[str, ...], PlannedJobIdentity]:
    plan = plan if plan is not None else _load_paired_plan(plan_path)

    jobs = plan.get("jobs")
    if not isinstance(jobs, list):
        raise DifferentialPairingError("paired plan must contain a jobs list")

    roles: dict[tuple[str, ...], PlannedJobIdentity] = {}
    for index, job in enumerate(jobs, start=1):
        if not isinstance(job, dict):
            raise DifferentialPairingError(f"paired plan job {index} must be an object")
        key = _plan_result_key(job, source=f"paired plan job {index}")
        role = _required_text(job, "firmware_role", source=f"paired plan job {index}")
        if role not in {"dcdc", "no_dcdc"}:
            raise DifferentialPairingError(
                f"paired plan job {index} has unsupported firmware role: {role}"
            )
        if "samples" in plan:
            sample_index = job.get("sample_index")
            if type(sample_index) is not int or sample_index < 1:
                raise DifferentialPairingError(
                    f"paired plan job {index} has an invalid sample_index"
                )
            lookup_key = (*key, sample_index)
        else:
            lookup_key = key
        if lookup_key in roles:
            raise DifferentialPairingError(
                f"paired plan has duplicate raw-result identity: {lookup_key}"
            )
        roles[lookup_key] = PlannedJobIdentity(
            partition=_text_or_empty(job, "partition", source=f"paired plan job {index}"),
            firmware_role=role,
        )
    return roles


def _load_variant_results(
    variant: str,
    root: Path,
    roles: dict[tuple[str, ...], PlannedJobIdentity],
    *,
    sample_count: int | None = None,
) -> list[VariantResult]:
    if not root.is_dir():
        raise DifferentialPairingError(f"{variant} result root does not exist: {root}")

    results: list[VariantResult] = []
    for path in sorted(root.rglob("*.json")):
        payload = _load_result_payload(path)
        if payload is None:
            continue
        result_key = _result_key(payload, source=str(path))
        test_run = _required_object(payload, "test_run", source=str(path))
        sample_index = test_run.get("sample_index") if sample_count is not None else None
        if sample_count is not None and (
            type(sample_index) is not int or not 1 <= sample_index <= sample_count
        ):
            raise DifferentialPairingError(f"{path} has an unexpected or missing sample_index")
        firmware = _required_object(payload, "firmware", source=str(path))
        declared_role = firmware.get("firmware_role")
        if declared_role is not None:
            if declared_role not in {"dcdc", "no_dcdc"}:
                raise DifferentialPairingError(
                    f"{path} has an unsupported firmware role: {declared_role}"
                )
            role = declared_role
        else:
            candidates = [
                key
                for key in roles
                if key[:4] == result_key
                and (sample_count is None or key[-1] == sample_index)
            ]
            candidate_roles = {key[4] for key in candidates}
            if len(candidate_roles) != 1:
                raise DifferentialPairingError(
                    f"{path} is missing firmware role for a multi-role paired plan"
                )
            role = next(iter(candidate_roles))
        planned_key = (
            (*result_key, role, sample_index)
            if sample_count is not None
            else (*result_key, role)
        )
        planned_identity = roles.get(planned_key)
        if planned_identity is None:
            raise DifferentialPairingError(
                f"result does not match a paired-plan job: {path}"
            )
        dataset = _required_object(payload, "dataset", source=str(path))
        raw_partition = dataset.get("partition")
        if raw_partition is not None:
            observed_partition = _text_or_empty(dataset, "partition", source=str(path))
            if observed_partition != planned_identity.partition:
                raise DifferentialPairingError(
                    f"{path} partition does not match its paired-plan job"
                )
        parameters = payload.get("parameters")
        if parameters is not None and not isinstance(parameters, dict):
            raise DifferentialPairingError(
                f"{path} has no object field 'parameters'"
            )
        supply_voltage = _optional_supply_voltage(
            parameters or {}, source=str(path)
        )
        results.append(
            VariantResult(
                variant=variant,
                path=path,
                identity=PairingIdentity(
                    feature=result_key[0],
                    config_path=result_key[1],
                    config_hash=result_key[2],
                    partition=planned_identity.partition,
                    mode=result_key[3],
                    board=_required_text(firmware, "board", source=str(path)),
                    device=_required_text(firmware, "device", source=str(path)),
                    firmware_role=planned_identity.firmware_role,
                    supply_voltage_v=supply_voltage,
                ),
                payload=payload,
            )
        )
    return results


def _load_result_payload(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DifferentialPairingError(f"result artifact is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise DifferentialPairingError(f"result artifact must be a JSON object: {path}")
    # Variant metadata and diagnostic JSON files share the retained roots.
    # Only raw measurement results participate in pairing.
    if not {"test_run", "dataset", "firmware"} <= set(payload):
        return None
    return payload


def _result_key(payload: dict[str, Any], *, source: str) -> tuple[str, str, str, str]:
    test_run = _required_object(payload, "test_run", source=source)
    dataset = _required_object(payload, "dataset", source=source)
    return (
        _required_text(test_run, "test_name", source=source),
        _normalised_path(_required_text(test_run, "config_path", source=source)),
        _required_text(test_run, "config_hash", source=source),
        _required_text(dataset, "mode", source=source),
    )


def _plan_result_key(
    job: dict[str, Any], *, source: str
) -> tuple[str, str, str, str, str]:
    return (
        _required_text(job, "feature", source=source),
        _normalised_path(_required_text(job, "config_path", source=source)),
        _required_text(job, "config_hash", source=source),
        _required_text(job, "mode", source=source),
        _required_text(job, "firmware_role", source=source),
    )


def _required_object(payload: dict[str, Any], field: str, *, source: str) -> dict[str, Any]:
    value = payload.get(field)
    if not isinstance(value, dict):
        raise DifferentialPairingError(f"{source} has no object field {field!r}")
    return value


def _required_text(payload: dict[str, Any], field: str, *, source: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise DifferentialPairingError(f"{source} has no non-empty {field!r} field")
    return value.strip()


def _text_or_empty(payload: dict[str, Any], field: str, *, source: str) -> str:
    """Return an identity field whose empty string is semantically valid."""

    value = payload.get(field)
    if not isinstance(value, str):
        raise DifferentialPairingError(f"{source} has no string {field!r} field")
    return value.strip()


def _optional_supply_voltage(
    parameters: dict[str, Any], *, source: str
) -> float | None:
    value = parameters.get("supply_voltage_v")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DifferentialPairingError(
            f"{source} has no numeric 'parameters.supply_voltage_v' field"
        )
    voltage = float(value)
    if not math.isfinite(voltage):
        raise DifferentialPairingError(
            f"{source} has a non-finite 'parameters.supply_voltage_v' field"
        )
    return voltage


def _normalised_path(value: str) -> str:
    normalised = value.replace("\\", "/")
    marker = "tests/configs/"
    marker_index = normalised.lower().find(marker)
    return normalised[marker_index:] if marker_index >= 0 else normalised


def _raise_for_duplicate_identities(results: list[VariantResult], variant: str) -> None:
    seen: set[PairingIdentity] = set()
    for result in results:
        if result.identity in seen:
            raise DifferentialPairingError(
                f"{variant} has duplicate result identity: {result.identity}"
            )
        seen.add(result.identity)


def _identity_sort_key(identity: PairingIdentity) -> tuple[str, ...]:
    return (
        identity.feature,
        identity.config_path,
        identity.config_hash,
        identity.partition,
        identity.mode,
        identity.board,
        identity.device,
        identity.firmware_role,
        (
            ""
            if identity.supply_voltage_v is None
            else format(identity.supply_voltage_v, ".17g")
        ),
    )
