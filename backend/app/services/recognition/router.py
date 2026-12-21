"""B1 boundary. The production caller keeps its exact legacy return object."""
from __future__ import annotations

from typing import TypeVar

from .contracts import RecognitionContext, RecognitionRequest
from .shadow import ShadowDispatcher

T = TypeVar("T")


def shadow_passthrough(dispatcher: ShadowDispatcher, entry: str, request: RecognitionRequest,
                       context: RecognitionContext, legacy: T) -> T:
    """Only plain dict snapshots are eligible. Never inspect ORM or adapter objects."""
    if type(legacy) is dict:
        dispatcher.submit(entry, request, context, legacy)
    return legacy
