"""Root Hermes Agent entry point for Polaris-coach (GitHub root installable).

Delegates directly to ``plugin/adapters/hermes/__init__.py``.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

_ADAPTER_PATH = Path(__file__).resolve().parent / "plugin" / "adapters" / "hermes" / "__init__.py"
_SPEC = importlib.util.spec_from_file_location("polaris_hermes_thin_adapter", _ADAPTER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_ADAPTER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_ADAPTER)

COMMIT_TOOL_SCHEMA = _ADAPTER.COMMIT_TOOL_SCHEMA
register = _ADAPTER.register
