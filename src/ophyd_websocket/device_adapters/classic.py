"""
Adapter wrapping classic Ophyd ``Device``/``EpicsSignal`` objects.

This is a straight move of the subscribe/set/read behavior that used to live
directly in ``routers/device_socket.py`` -- the algorithm is unchanged, only
its location, so classic Ophyd devices keep behaving exactly as before.
"""
import asyncio
import logging
from typing import Any, Callable, Optional

import numpy as np
from ophyd import EpicsMotor, EpicsSignal, EpicsSignalRO
from ophyd.pseudopos import PseudoPositioner
from ophyd.status import Status

from .base import DeviceAdapter

logger = logging.getLogger(__name__)

# Used when the caller gives no timeout for a plain-signal put: without one, a put
# whose completion callback never arrives (e.g. the IOC drops off) would hold its
# worker thread forever. Matches pyepics' own default put-wait timeout.
DEFAULT_SIGNAL_PUT_TIMEOUT_S = 30.0


def put_and_wait(signal: EpicsSignal, value: Any, timeout: Optional[float]) -> None:
    """Write ``value`` to an EPICS signal and block until the IOC reports the put
    has completed (CA put-callback), raising on timeout. Call it off the event loop.

    Use this instead of ``signal.set(value).wait(...)``. Unless the signal was
    built with ``put_complete=True``, ``set()`` polls in a background thread until
    the readback *exactly* equals ``value`` (no tolerance by default), and that
    thread has no timeout of its own: ``.wait(timeout)`` only stops waiting on it.
    On a PV that stores the value slightly differently (a float32 record, a value
    clamped by DRVH/DRVL, a rounding record) the thread never ends, and every later
    ``set()`` on that signal raises "Another set() call is still in progress".

    It also avoids ``signal.put(..., wait=True)``, which on timeout only returns a
    failure code that ophyd throws away, so a timed-out put would look successful.
    """
    if timeout is None:
        timeout = DEFAULT_SIGNAL_PUT_TIMEOUT_S
    status = Status(signal, timeout=timeout)
    signal.put(value, use_complete=True, callback=lambda **_: status.set_finished())
    status.wait()


class ClassicOphydAdapter(DeviceAdapter):
    """Adapter for classic ``ophyd.Device`` / ``EpicsSignal`` instances."""

    def __init__(self, device):
        self.device = device

    async def read(self) -> dict:
        return await asyncio.to_thread(self.device.read)

    async def describe(self) -> dict:
        return await asyncio.to_thread(self.device.describe)

    def _resolve_target(self, component: Optional[str]):
        if component is None:
            return self.device
        if not hasattr(self.device, component):
            raise AttributeError(
                f"Component '{component}' not found on device '{self.device.name}'"
            )
        return getattr(self.device, component)

    async def set(
        self,
        value: Any,
        *,
        component: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> None:
        target = self._resolve_target(component)

        if isinstance(target, EpicsSignal):
            # A plain PV: put-callback write; see put_and_wait for why not set().
            # Positioners (EpicsMotor, PseudoPositioner, ...) keep set() below: their
            # set() finishes when the move does instead of comparing the readback.
            logger.debug(
                "set %s -> %r (%s), timeout=%s, readback before=%r",
                target.name, value, type(value).__name__, timeout, target._readback,
            )
            await asyncio.to_thread(put_and_wait, target, value, timeout)
            logger.debug(
                "set %s -> %r complete, readback after=%r",
                target.name, value, target._readback,
            )
        elif isinstance(value, str):
            await asyncio.to_thread(
                target.put, value, wait=True, timeout=timeout, use_complete=True
            )
        else:
            await asyncio.to_thread(lambda: target.set(value).wait(timeout=timeout))

    async def subscribe(self, callback: Callable[[dict], None]) -> Any:
        """Recursively subscribe to every signal under ``self.device``.

        Returns a list of ``(obj, subscription_id)`` handles; pass it back to
        :meth:`unsubscribe` to remove exactly these callbacks.
        """
        device = self.device
        handles = []
        connection_state = {"connected": None}

        def callback_md(**kwargs):
            message = dict(kwargs)
            message["obj"] = kwargs.get("obj").name if kwargs.get("obj") else None
            message["signal"] = message["obj"]

            connected = message.get("connected")
            if connected is None:
                return
            if connected == connection_state["connected"]:
                return
            if connected is False:
                connection_state["connected"] = connected
            callback(message)

        def callback_value(value, timestamp, **kwargs):
            if isinstance(value, np.ndarray) and value.dtype.kind in ("i", "u"):
                try:
                    cleaned = value[value != 0]
                    if len(cleaned) > 0:
                        value = "".join(chr(x) for x in cleaned)
                except (ValueError, OverflowError):
                    pass
            if isinstance(value, tuple):
                value = value[0]
            message = {
                "value": value,
                "timestamp": timestamp,
                "connected": device.connected,
                "read_access": getattr(device, "read_access", None),
                "write_access": getattr(device, "write_access", None),
                "signal": kwargs.get("obj").name if kwargs.get("obj") else None,
            }
            callback(message)

        def callback_setpoint(value, **kwargs):
            callback({"setpoint": value, "sub_type": "meta"})

        def callback_moving(value, **kwargs):
            callback({"moving": bool(value), "sub_type": "meta"})

        def recursively_subscribe(dev):
            if isinstance(dev, (EpicsSignal, EpicsSignalRO)):
                handles.append((dev, dev.subscribe(callback_md, event_type="meta")))
                handles.append((dev, dev.subscribe(callback_value, event_type="value")))
            elif isinstance(dev, EpicsMotor):
                handles.append((dev, dev.subscribe(callback_value, event_type="readback")))
                for signal in dev.walk_signals():
                    handles.append(
                        (signal.item, signal.item.subscribe(callback_md, event_type="meta"))
                    )
                # Distinct fields, not "value" -- where the motor is headed,
                # and whether it's actively moving there. Guarded with
                # getattr: a test double standing in for EpicsMotor need not
                # implement every component EpicsMotor happens to have.
                setpoint = getattr(dev, "user_setpoint", None)
                if setpoint is not None:
                    handles.append(
                        (setpoint, setpoint.subscribe(callback_setpoint, event_type="value"))
                    )
                is_moving = getattr(dev, "motor_is_moving", None)
                if is_moving is not None:
                    handles.append(
                        (is_moving, is_moving.subscribe(callback_moving, event_type="value"))
                    )
            elif isinstance(dev, PseudoPositioner):
                handles.append((dev, dev.subscribe(callback_value, event_type="readback")))
            else:
                for name in dev.component_names:
                    recursively_subscribe(getattr(dev, name))

        recursively_subscribe(device)
        return handles

    async def unsubscribe(self, subscription: Any) -> None:
        for obj, cid in subscription:
            try:
                obj.unsubscribe(cid)
            except Exception:
                logger.debug("Error unsubscribing from classic device", exc_info=True)

    def is_writable(self) -> bool:
        return hasattr(self.device, "set") or hasattr(self.device, "put")
