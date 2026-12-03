import asyncio
import contextlib
import json
import numpy as np
import uvicorn
import logging
from ophyd import EpicsSignalRO, EpicsSignal
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, FastAPI

from ..auth import authenticate_websocket, authorize_ws_write, is_auth_message
from ..device_adapters.classic import put_and_wait

logger = logging.getLogger(__name__)

router = APIRouter()

# How long a closing socket waits for its queued sets to finish before dropping them.
SET_DRAIN_TIMEOUT_S = 10.0

def _serialize_pv_value(value):
    if isinstance(value, np.ndarray):
        if value.ndim == 0:
            return value.item()

        if value.dtype.kind in ["S", "a", "U"]:
            string_value = "".join(str(item) for item in value.tolist())
            return string_value.rstrip("\x00")

        if value.dtype.kind in ["i", "u"]:
            flattened = value.ravel()
            non_zero_values = flattened[flattened != 0]

            is_byte_range = non_zero_values.size > 0 and np.all((non_zero_values >= 0) & (non_zero_values <= 255))
            looks_like_ascii_text = is_byte_range and np.all((non_zero_values >= 9) & (non_zero_values <= 126))

            if looks_like_ascii_text:
                try:
                    return bytes(non_zero_values.astype(np.uint8).tolist()).decode("utf-8").rstrip("\x00")
                except UnicodeDecodeError:
                    pass

        return value.tolist()

    if isinstance(value, np.generic):
        return value.item()

    return value

def _names_from(data, singular_key, plural_key):
    plural = data.get(plural_key)
    if plural is not None:
        return list(plural) if isinstance(plural, (list, tuple)) else [plural]
    single = data.get(singular_key)
    if single is None:
        return []
    return list(single) if isinstance(single, (list, tuple)) else [single]


@router.websocket("/pv-socket")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    logger.info("Client connected to /pv-socket")

    # Before any signal is created: no key, no subscriptions.
    session = await authenticate_websocket(websocket, "read")
    if session is None:
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.get_event_loop()

    def addCallbacks(pv_name, signal):

        def callbackMd(**kwargs):
            message = {key: value for key, value in kwargs.items()}
            message['obj'] = pv_name
            message['pv'] = pv_name
            if loop.is_closed():
                return
            try:
                asyncio.run_coroutine_threadsafe(websocket.send_json(message), loop)
            except (WebSocketDisconnect, RuntimeError):
                logger.debug(f"Connection closed while sending update for PV: {pv_name}")

        def callbackValue(value, timestamp, **kwargs):
            if isinstance(value, np.ndarray) and logger.isEnabledFor(logging.DEBUG):
                array_sum = "unavailable"
                try:
                    summed = np.sum(value)
                    array_sum = summed.item() if isinstance(summed, np.generic) else summed
                except Exception:
                    pass

                logger.debug(
                    "Detected ndarray for PV %s: dtype=%s, length=%s, sum=%s",
                    pv_name,
                    value.dtype,
                    value.size,
                    array_sum,
                )

            value = _serialize_pv_value(value)
            logger.debug(f"PV value update: {pv_name} = {value} (type: {type(value)})")
            message = {
                        "pv": pv_name,
                        "value": value,
                        "timestamp": timestamp,
                        "connected": signal.connected,
                        "read_access": signal.read_access,
                        "write_access": signal.write_access,
                    }
            if loop.is_closed():
                return
            try:
                asyncio.run_coroutine_threadsafe(websocket.send_json(message), loop)
            except (WebSocketDisconnect, RuntimeError):
                logger.debug(f"Connection closed while sending update for PV: {pv_name}")

        cid_meta = signal.subscribe(callbackMd, event_type='meta')
        cid_value = signal.subscribe(callbackValue, event_type='value')
        subscriptions[pv_name] = signal
        # (object, cid) pairs so teardown removes exactly our callbacks. pyepics
        # caches PV channels by name across signals, so unsubscribing beats
        # destroy(), which would tear down a channel a later signal reuses.
        sub_handles[pv_name] = [(signal, cid_meta), (signal, cid_value)]

    async def _try_subscribe_one(pv_name, signal, requireConnection):
        """Attempt to subscribe a single PV signal. Returns error string on failure, None on success."""
        try:
            if requireConnection:
                await loop.run_in_executor(None, signal.get)
            addCallbacks(pv_name, signal)
            logger.debug(f"Successfully subscribed to PV: {pv_name}")
            return None
        except Exception as e:
            logger.debug(
                f"Failed to subscribe to PV '{pv_name}': {e}",
                exc_info=True
            )
            return str(e)

    async def handleSubscribe(data, requireConnection=False, readOnly=False):
        names = _names_from(data, "pv", "pvs")

        if not names:
            await websocket.send_json({"error": "No PV name(s) specified"})
            logger.info("subscribe request rejected: no PV name(s) specified")
            return

        logger.info(
            f"subscribe request: {len(names)} PV(s): {names} "
            f"(requireConnection={requireConnection}, readOnly={readOnly})"
        )

        already = []
        worklist = []  # list of (pv_name, signal)

        for pv_name in names:
            if pv_name in subscriptions:
                logger.debug(f"PV '{pv_name}' already subscribed, skipping")
                already.append(pv_name)
                continue
            signal = EpicsSignalRO(pv_name, name=pv_name) if readOnly else EpicsSignal(pv_name, name=pv_name)
            worklist.append((pv_name, signal))

        # First pass
        failures = []
        subscribed = []
        for pv_name, signal in worklist:
            logger.debug(f"Attempting subscription to PV: {pv_name}")
            err = await _try_subscribe_one(pv_name, signal, requireConnection)
            if err is None:
                subscribed.append(pv_name)
            else:
                failures.append((pv_name, err))

        # Retry pass — rebuild signals for failed PVs to clear any stuck CA state
        if failures:
            logger.debug(
                f"Retrying {len(failures)} failed PV subscription(s) after 1s: "
                f"{[n for n, _ in failures]}"
            )
            await asyncio.sleep(1.0)
            retry_failures = []
            for pv_name, _ in failures:
                logger.debug(f"Rebuilding signal for retry: {pv_name}")
                signal = EpicsSignalRO(pv_name, name=pv_name) if readOnly else EpicsSignal(pv_name, name=pv_name)
                err = await _try_subscribe_one(pv_name, signal, requireConnection)
                if err is None:
                    subscribed.append(pv_name)
                else:
                    retry_failures.append({"pv": pv_name, "error": err})
            failures = retry_failures
        else:
            failures = []

        summary = {
            "action": "subscribe",
            "subscribed": subscribed,
            "already_subscribed": already,
            "failed": failures,
        }
        await websocket.send_json(summary)

        logger.info(
            f"subscribe complete: {len(subscribed)} subscribed, "
            f"{len(already)} already subscribed, {len(failures)} failed"
        )

    def _teardown_pv(pv_name):
        """Remove exactly the callbacks this connection registered on a PV so no
        CA monitor keeps firing into a dead event loop. Returns True if the PV
        was subscribed."""
        handles = sub_handles.pop(pv_name, None)
        subscriptions.pop(pv_name, None)
        if handles is None:
            return False
        for obj, cid in handles:
            try:
                obj.unsubscribe(cid)
            except Exception:
                logger.debug(f"Error tearing down PV subscription: {pv_name}", exc_info=True)
        return True

    async def handleUnsubscribe(data):
        names = _names_from(data, "pv", "pvs")

        if not names:
            await websocket.send_json({"error": "No PV name(s) specified"})
            logger.info("unsubscribe request rejected: no PV name(s) specified")
            return

        logger.info(f"unsubscribe request: {len(names)} PV(s): {names}")

        unsubscribed = []
        not_subscribed = []

        for pv_name in names:
            if _teardown_pv(pv_name):
                unsubscribed.append(pv_name)
                logger.debug(f"Unsubscribed from PV: {pv_name}")
            else:
                not_subscribed.append(pv_name)
                logger.debug(f"PV '{pv_name}' was not subscribed")

        await websocket.send_json({
            "action": "unsubscribe",
            "unsubscribed": unsubscribed,
            "not_subscribed": not_subscribed,
        })
        logger.info(
            f"unsubscribe complete: {len(unsubscribed)} unsubscribed, "
            f"{len(not_subscribed)} not subscribed"
        )

    async def handleRefresh():
        # Blocking CA reads: off the event loop, which every socket shares.
        signals = list(subscriptions.values())
        await asyncio.to_thread(lambda: [signal.get() for signal in signals])
        await websocket.send_json({"message": "Refreshed all PVs"})

    async def handleSet(data):
        pv_name = data.get("pv")
        if not pv_name:
            await websocket.send_json({"error": "No PV specified"})
            return
        if pv_name not in subscriptions:
            await websocket.send_json({"error": f"PV {pv_name} is not subscribed. Subscribe to PV before setting value."})
            return

        if not await authorize_ws_write(websocket, session):
            return

        signal = subscriptions.get(pv_name)
        if signal.write_access == False:
            await websocket.send_json({"error": f"Write access is not enabled for PV {pv_name}. Cannot set value."})
            return

        value = data.get("value")
        try:
            if isinstance(value, str) and value.replace('.', '').replace('-', '').isdigit():
                value = float(value) if '.' in value else int(value)
            elif not isinstance(value, (int, float, str)):
                raise ValueError("Value must be a string or number")
        except ValueError:
            await websocket.send_json({"error": f"Value must be a number. Could not set value of {pv_name} to {value}"})
            return

        timeout = data.get("timeout", 1)
        if not isinstance(timeout, (int, float)):
            await websocket.send_json({"error": f"Timeout must be a number. Could not set value of {pv_name} to {value}"})
            return

        if isinstance(value, (int, float)):
            low_limit = signal.low_limit
            high_limit = signal.high_limit

            if (low_limit is not None and value < low_limit) or (high_limit is not None and value > high_limit):
                if (low_limit != high_limit):
                    await websocket.send_json({"error": f"Value {value} is outside of limits for PV {pv_name}. Low limit: {low_limit}, High limit: {high_limit}"})
                    return

        def _write():
            # CA put-callback write, not `signal.set()`, which can get stuck for good
            # and refuse every later set on this PV; see put_and_wait.
            put_and_wait(signal, value, timeout)

        logger.debug(
            "set %s -> %r (%s), timeout=%s, readback before=%r",
            pv_name, value, type(value).__name__, timeout, signal._readback,
        )
        try:
            # A put waits for completion (up to `timeout`). On the event loop that would
            # freeze every socket in the server for that long, so it runs on a thread.
            await asyncio.to_thread(_write)
        except Exception as error:
            logger.warning("set %s -> %r failed: %r", pv_name, value, error)
            await websocket.send_json({"error": f"Could not set value of {pv_name} to {value}: {str(error)}"})
            return
        logger.debug("set %s -> %r complete, readback after=%r", pv_name, value, signal._readback)

    subscriptions = {}
    sub_handles = {}

    # Sets are queued and run one at a time, in the order they arrived, by `_set_worker`:
    # the receive loop never waits on a put, but a client's writes still land in order
    # (e.g. closing a capture file, changing a detector ROI, reopening it).
    set_queue: asyncio.Queue = asyncio.Queue()

    async def _set_worker():
        while True:
            data = await set_queue.get()
            if data is None:  # sentinel from teardown: everything queued before it is done
                return
            try:
                await handleSet(data)
            except (WebSocketDisconnect, RuntimeError):
                logger.debug(f"Connection closed before set of {data.get('pv')} completed")
            except Exception as e:
                logger.error(f"Unexpected error during set: {str(e)}", exc_info=True)
                with contextlib.suppress(Exception):
                    await websocket.send_json({"error": f"Unexpected error: {str(e)}"})

    set_worker_task = asyncio.create_task(_set_worker())

    try:
        async with session.guard(websocket):
            while True:
                message = await websocket.receive_text()
                try:
                    data = json.loads(message)
                    if is_auth_message(data):
                        await session.handle_auth_message(websocket, data)
                        continue
                    action = data.get("action")
                    logger.info(f"action={action} payload_keys={list(data.keys())}")

                    valid_actions = {"subscribe", "unsubscribe", "refresh", "subscribeSafely", "subscribeReadOnly", "set"}
                    if action not in valid_actions:
                        await websocket.send_json({
                            "error": (
                                f"Received action: {action}, actions must be 'subscribe', 'unsubscribe', 'refresh', "
                                "'subscribeSafely', 'subscribeReadOnly', or 'set'. "
                                "Example msg: {action: 'subscribe', pv: 'IOC:m1'}"
                            )
                        })
                        logger.error(f"Received invalid action: {action}")
                        continue

                    if action == "subscribe":
                        await handleSubscribe(data)
                    elif action == "subscribeSafely":
                        await handleSubscribe(data, requireConnection=True)
                    elif action == "subscribeReadOnly":
                        await handleSubscribe(data, requireConnection=False, readOnly=True)
                    elif action == "unsubscribe":
                        await handleUnsubscribe(data)
                    elif action == "refresh":
                        await handleRefresh()
                    elif action == "set":
                        set_queue.put_nowait(data)

                except json.JSONDecodeError:
                    await websocket.send_json({"error": "Invalid JSON format"})
                    # Never log the raw message: it may carry an API key.
                    logger.error("Received invalid JSON (%d chars)", len(message))
                except Exception as e:
                    await websocket.send_json({"error": f"Unexpected error: {str(e)}"})
                    logger.error(f"Unexpected error: {str(e)}", exc_info=True)
    except Exception as e:
        logger.error(f"Error in websocket loop: {str(e)}", exc_info=True)
    finally:
        # Let sets the client already sent finish (a client may send a set and close at
        # once), but don't hang on a stuck one; then tear the subscriptions down.
        set_queue.put_nowait(None)
        try:
            await asyncio.wait_for(set_worker_task, SET_DRAIN_TIMEOUT_S)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            set_worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await set_worker_task
        # Drop every subscription this connection created so no CA monitor
        # outlives the socket and fires a callback into a dead event loop.
        for pv_name in list(subscriptions):
            _teardown_pv(pv_name)
        logger.info("WebSocket connection to /pv-socket closed.")
