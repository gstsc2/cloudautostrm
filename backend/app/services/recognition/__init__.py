"""Pure recognition API. No worker is started and no settings are loaded on import."""
from .contracts import DisplayNumber, GroupMapping, RecognitionContext, RecognitionRequest, RecognitionResult, SlotIdentity
from .kernel import recognize, recognize_batch

__all__ = [
    "DisplayNumber", "GroupMapping", "RecognitionContext", "RecognitionRequest",
    "RecognitionResult", "SlotIdentity", "recognize", "recognize_batch",
]
