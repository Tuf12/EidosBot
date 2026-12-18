"""GPU inference slot: in-process mutex plus governor admission.

The in-process ``Condition`` serializes local inference threads (one
Ollama/CUDA call at a time within this process). The governor
(``eidos.models.gpu_governor``) additionally probes VRAM/temperature at
admission and fails closed near overload; it does not serialize across
processes, so shell jobs and other processes may run concurrently while
headroom passes. Cloud API calls, CPU embeddings, and Kokoro TTS do not
use this slot.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional

from eidos.models.gpu_governor import GpuAdmissionDenied, GpuGovernor, default_governor

logger = logging.getLogger(__name__)

_cond = threading.Condition()
_holder: Optional[str] = None
_governor: Optional[GpuGovernor] = None


def _get_governor() -> GpuGovernor:
    return _governor or default_governor()


def set_governor(governor: Optional[GpuGovernor]) -> None:
    """Override the governor (tests inject stub probes/lock paths here)."""
    global _governor
    _governor = governor


def holder() -> Optional[str]:
    """Name of the task currently holding the slot, or None."""
    with _cond:
        return _holder


@contextmanager
def gpu_inference_slot(label: str, timeout: Optional[float] = 30.0) -> Iterator[None]:
    """Run ``label`` under the GPU slot + governor, or raise GpuAdmissionDenied."""
    acquire(label, timeout=timeout)
    try:
        yield
    finally:
        release(label)


def acquire(label: str, timeout: Optional[float] = 30.0) -> None:
    global _holder
    deadline = None if timeout is None else time.monotonic() + timeout
    with _cond:
        while _holder is not None:
            if _holder != label:
                logger.info(
                    "Waiting for GPU inference slot (%s running; %s queued)",
                    _holder,
                    label,
                )
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise GpuAdmissionDenied(
                    [f"GPU inference slot busy (held by {_holder!r}); "
                     f"not acquired within {timeout:.0f}s"]
                )
            _cond.wait(timeout=remaining)
        _holder = label
    try:
        _get_governor().acquire(label, timeout=timeout)
    except BaseException:
        with _cond:
            if _holder == label:
                _holder = None
                _cond.notify_all()
        raise


def release(label: str) -> None:
    global _holder
    try:
        _get_governor().release(label)
    except Exception:
        logger.exception("GPU governor release failed for %s", label)
    with _cond:
        if _holder == label:
            _holder = None
            _cond.notify_all()
        elif _holder is not None:
            logger.warning(
                "GPU inference slot release mismatch (holder=%s, release=%s)",
                _holder,
                label,
            )
