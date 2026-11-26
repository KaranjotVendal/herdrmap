from __future__ import annotations

from collections.abc import Callable

from herdrmap.core.models import Attention, ThreadLink
from herdrmap.core.seams import AttentionSource
from herdrmap.data.plannotator import PlannotatorAttentionSource


class NoAttentionSource:
    # Reads nothing: every linked thread's attention is unknown.
    def thread_attention(self, links: list[ThreadLink]) -> dict[str, Attention]:
        return {}


# Every attention source herdrmap can read, by the name `--attention` takes. Adding one is one
# adapter module in data/ plus one entry here.
ATTENTION_SOURCES: dict[str, Callable[[], AttentionSource]] = {
    "plannotator": PlannotatorAttentionSource,
    "none": NoAttentionSource,
}
DEFAULT_ATTENTION_SOURCE = "plannotator"
