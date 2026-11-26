from __future__ import annotations

from collections.abc import Callable

from herdmap.core.seams import TerminalHost
from herdmap.data.hc import HcTerminalHost

# Every terminal host herdmap can read, by the name `--host` takes. Adding a host is one
# adapter module in data/ plus one entry here.
HOSTS: dict[str, Callable[[], TerminalHost]] = {
    "hc": HcTerminalHost,
}
DEFAULT_HOST = "hc"
