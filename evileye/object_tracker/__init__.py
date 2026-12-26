"""Tracking result types can be used without loading the inference backend."""

from .object_tracking_base import ObjectTrackingBase
from .tracking_results import TrackingResult, TrackingResultList

__all__ = ["ObjectTrackingBase", "ObjectTrackingBotsort", "TrackingResult", "TrackingResultList"]


def __getattr__(name):
    if name != "ObjectTrackingBotsort":
        raise AttributeError(name)
    from .object_tracking_botsort import ObjectTrackingBotsort

    globals()[name] = ObjectTrackingBotsort
    return ObjectTrackingBotsort
