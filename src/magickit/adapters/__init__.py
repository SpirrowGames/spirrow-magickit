"""Adapters for external services."""

from magickit.adapters.base import BaseAdapter
from magickit.adapters.cognilens import CognilensAdapter
from magickit.adapters.lexora import LexoraAdapter
from magickit.adapters.mcp_base import MCPBaseAdapter
from magickit.adapters.phanthand import PhanthandAdapter
# Deprecated public export, kept so ``from magickit.adapters import
# PrismindAdapter`` keeps working for code outside this package. Inside
# ``src/`` adapters are built only by ``prismind_adapter``
# (tests/unit/test_prismind_factory_guard.py).
from magickit.adapters.prismind import PrismindAdapter
from magickit.adapters.prismind_factory import prismind_adapter

__all__ = [
    "BaseAdapter",
    "MCPBaseAdapter",
    "CognilensAdapter",
    "LexoraAdapter",
    "PhanthandAdapter",
    "PrismindAdapter",
    "prismind_adapter",
]
