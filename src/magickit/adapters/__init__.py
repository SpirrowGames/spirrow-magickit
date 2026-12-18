"""Adapters for external services."""

from magickit.adapters.base import BaseAdapter
from magickit.adapters.cognilens import CognilensAdapter
from magickit.adapters.lexora import LexoraAdapter
from magickit.adapters.mcp_base import MCPBaseAdapter
from magickit.adapters.phanthand import PhanthandAdapter
from magickit.adapters.prismind_factory import prismind_adapter

__all__ = [
    "BaseAdapter",
    "MCPBaseAdapter",
    "CognilensAdapter",
    "LexoraAdapter",
    "PhanthandAdapter",
    "prismind_adapter",
]
