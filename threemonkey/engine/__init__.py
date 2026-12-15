"""Engine: state reducer, event buffer, mock desktop. No network, no OS input."""
from .reducer import ReducerError, RevisionGap, StateReducer, diff_snapshots
from .buffer import EventBuffer
from .mock_desktop import MockDesktop

__all__ = [
    "ReducerError",
    "RevisionGap",
    "StateReducer",
    "diff_snapshots",
    "EventBuffer",
    "MockDesktop",
]