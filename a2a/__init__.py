"""tiny-a2a-3: 单机多宿主 Agent 通信与双子结对."""

from .client import A2AError, AsyncClient, Client
from .identity import Endpoint, IdentityError, current_endpoint

__version__ = "0.1.0"
__all__ = ["Endpoint", "IdentityError", "A2AError", "Client", "AsyncClient", "current_endpoint"]
