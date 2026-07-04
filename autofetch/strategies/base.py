"""The strategy contract.

NOTE ON THE INTERFACE (deliberate refinement of the spec):
The spec sketches `fetch(...) -> FetchCandidate | None`. In practice a single
strategy — especially the search tier — surfaces several candidates that the
validation gate must try in order ("take the top 3-5 results ... try the next
candidate"). A single return value can't express that. So `fetch` returns an
ordered `list[FetchCandidate]`, and an empty list is the "nothing here, fall
through" signal (equivalent to the spec's `None`). This keeps the validation
gate centralised in the pipeline rather than smeared across strategies.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from autofetch.models import FetchCandidate


class FetchStrategy(ABC):
    """A tier in the fetch pipeline. Discovers candidates; never validates."""

    #: Stable identifier used in results, attempts, and logs.
    name: str = "base"

    @abstractmethod
    async def fetch(
        self,
        manufacturer: str,
        model: str,
        doc_type: str,
    ) -> list[FetchCandidate]:
        """Return ordered candidate documents (best first).

        Return an empty list to fall through to the next strategy. Implementations
        must not raise for expected conditions (no key, no match, network error) —
        they should log and return `[]` so the pipeline degrades cleanly.
        """
        raise NotImplementedError
