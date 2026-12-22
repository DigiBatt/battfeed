"""Built-in data sources.

Importing this package is cheap: optional dependencies (``wmi``, ``bleak``,
``pyusb``, ``pyserial``) are only imported when a source is instantiated or
connects, and the ``adb``
executable is only invoked when the Android source polls.
"""

from .android import AndroidBatterySource
from .csvtail import CsvTailSource
from .dji import DjiFlightLogSource
from .km003c import Km003cSource
from .mc3000 import Mc3000Source
from .simulator import SimulatedCellSource
from .wmi_battery import WmiBatterySource

__all__ = [
    "AndroidBatterySource",
    "CsvTailSource",
    "DjiFlightLogSource",
    "Km003cSource",
    "Mc3000Source",
    "SimulatedCellSource",
    "WmiBatterySource",
]
