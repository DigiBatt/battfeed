"""ChargerLAB POWER-Z KM003C USB-C meter as a battfeed data source (read-only).

Importing this package is cheap: ``pyserial`` and ``pyusb`` are only imported
when a hardware transport connects, so the built-in ``mock`` transport works
on a bare install.
"""

from __future__ import annotations

from .source import Km003cSource

__all__ = ["Km003cSource"]
