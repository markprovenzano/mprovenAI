"""Pure-stdlib AST architecture gates for function-length and adapter-layer ratchets."""

from __future__ import annotations

from .adapter_layer_dag import (
    DEFAULT_ADAPTER_ROOT,
    DEFAULT_PLC0415_ROOTS,
    adapter_layer_dag_check,
    analyze_adapter_import_graph,
    count_plc0415_lazy_imports,
)
from .function_length_ratchet import (
    DEFAULT_MAX_FUNCTION_LINES,
    DEFAULT_SCAN_ROOTS,
    function_length_ratchet_check,
    measure_function_lengths,
)

__all__ = [
    "DEFAULT_ADAPTER_ROOT",
    "DEFAULT_MAX_FUNCTION_LINES",
    "DEFAULT_PLC0415_ROOTS",
    "DEFAULT_SCAN_ROOTS",
    "adapter_layer_dag_check",
    "analyze_adapter_import_graph",
    "count_plc0415_lazy_imports",
    "function_length_ratchet_check",
    "measure_function_lengths",
]
