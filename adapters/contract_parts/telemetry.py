"""Telemetry and roadblock callbacks composed from a ``TelemetryExporter``."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .types import SecretResolver, TelemetryExporter, TelemetryExportResult


def build_telemetry_callback(
    exporter: TelemetryExporter,
    *,
    secret_resolver: SecretResolver | None = None,
    on_export: Callable[[TelemetryExportResult], None] | None = None,
) -> Callable[[Mapping[str, Any]], None]:
    """Wrap a ``TelemetryExporter`` into a ``TelemetryCallback`` for ``run_step``."""

    def _callback(record: Mapping[str, Any]) -> None:
        result = exporter.export_trajectory(record, secret_resolver=secret_resolver)
        if on_export is not None:
            on_export(result)

    return _callback


def build_roadblock_callback(
    exporter: TelemetryExporter,
    *,
    secret_resolver: SecretResolver | None = None,
    on_export: Callable[[TelemetryExportResult], None] | None = None,
) -> Callable[[Mapping[str, Any]], None]:
    """Wrap a ``TelemetryExporter`` into a ``RoadblockCallback`` for ``run_step``."""

    def _callback(record: Mapping[str, Any]) -> None:
        result = exporter.export_roadblock(record, secret_resolver=secret_resolver)
        if on_export is not None:
            on_export(result)

    return _callback
