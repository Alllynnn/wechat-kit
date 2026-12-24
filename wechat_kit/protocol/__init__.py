"""Cross-platform WeChat protocol bridges (Official iLink + iPad Pad adapters)."""

from .base import ProtocolBackend, ProtocolBridgeServer
from .ilink import ILinkProtocolBackend
from .inbox_store import InboxStore
from .pad import PadProtocolBackend

__all__ = [
    "InboxStore",
    "ProtocolBackend",
    "ProtocolBridgeServer",
    "ILinkProtocolBackend",
    "PadProtocolBackend",
]
