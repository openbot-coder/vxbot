"""事件后端：InProcessBackend（默认）与 NATSBackend（可选依赖）。"""

from __future__ import annotations

from .inprocess import InProcessBackend

__all__ = ["InProcessBackend"]
