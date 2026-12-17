"""3monkey host runtime package (MASTER_SPEC_v2 §3).

One managed process owning capture, change detection, OCR (async),
the persistent scene, semantic events, command execution and policy.
"""
from .config import HostConfig
from .policy import ControlPolicy, SceneView, StaleTargetError, TargetResolver
from .commands import MotorExecutor, MotorBackend

__all__ = [
    "HostConfig",
    "ControlPolicy",
    "SceneView",
    "StaleTargetError",
    "TargetResolver",
    "MotorExecutor",
    "MotorBackend",
]