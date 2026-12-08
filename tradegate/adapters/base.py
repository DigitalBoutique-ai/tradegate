"""The adapter boundary. An adapter turns a ``Ticket`` into a venue order and
returns a ``Receipt``. That is the whole interface.

Real venue adapters (exchange SDKs, signing, API keys) live in the consuming
repos, never here. tradegate holds no credentials and places no orders.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from tradegate.core.tickets import Receipt, Ticket


class Adapter(ABC):
    @abstractmethod
    def place(self, ticket: Ticket) -> Receipt:
        """Execute exactly the order bound into ``ticket`` and return a receipt."""
