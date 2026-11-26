from __future__ import annotations

from collections.abc import Callable

from herdrmap.core.seams import TerminalHost
from herdrmap.data.hc import HcTerminalHost

# Every terminal host herdrmap can read, by the name `--host` takes. Adding a host is one
# adapter module in data/ plus one entry here.
HOSTS: dict[str, Callable[[], TerminalHost]] = {
    "hc": HcTerminalHost,
}
DEFAULT_HOST = "hc"
