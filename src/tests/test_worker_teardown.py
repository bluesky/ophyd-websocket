"""
A stopped frame worker must stop reacting to its PVs.

Uses real ophyd ``Signal`` objects rather than the fakes, because the bug this guards
against was an API mismatch: ophyd's ``clear_sub()`` takes the callback and silently
ignores a subscription id, so a worker that "unsubscribed" with ``clear_sub(cid)`` kept
re-reading and re-encoding the detector file on every new frame for the life of the
server.
"""
import asyncio

from ophyd import Signal

from ophyd_websocket.routers import camera_shared_socket, file_image_worker


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0.02)


async def test_a_stopped_file_worker_ignores_later_frames():
    signals = {}

    def factory(pv, name=None, **kwargs):
        signals[pv] = Signal(name=name or pv, value="/data/image_000001.h5")
        return signals[pv]

    loads = []

    def loader(file_path, use_log_normalization, force=False):
        loads.append(file_path)
        return b"jpeg"

    worker = file_image_worker.SharedFileImageWorker(
        worker_key="test",
        file_path_pv="DET:HDF1:FullFileName_RBV",
        trigger_pvs=["DET:HDF1:NumCaptured_RBV"],
        loader=loader,
        signal_factory=factory,
        loop=asyncio.get_running_loop(),
    )
    ok, error = await worker.start()
    assert ok, error
    await _settle()
    loads.clear()

    signals["DET:HDF1:NumCaptured_RBV"].put(1)
    await _settle()
    assert loads == ["/data/image_000001.h5"]

    await worker.stop()
    loads.clear()
    signals["DET:HDF1:NumCaptured_RBV"].put(2)
    signals["DET:HDF1:FullFileName_RBV"].put("/data/image_000002.h5")
    await _settle()
    assert loads == []


async def test_a_stopped_camera_worker_ignores_later_frames():
    worker = camera_shared_socket.SharedCameraWorker.__new__(camera_shared_socket.SharedCameraWorker)
    # Only the teardown path is exercised: a worker holding real ophyd subscriptions.
    worker.array_signal = Signal(name="array", value=0)
    worker.setting_signals = {"sizeX": Signal(name="sizeX", value=0)}
    frames = []
    worker.array_sub_id = worker.array_signal.subscribe(lambda **kw: frames.append(kw), run=False)
    worker.setting_sub_ids = {
        "sizeX": worker.setting_signals["sizeX"].subscribe(lambda **kw: frames.append(kw), run=False)
    }
    worker.processing_task = None
    worker.stopped = False
    worker.condition = asyncio.Condition()

    await worker.stop()
    worker.array_signal.put(1)
    worker.setting_signals["sizeX"].put(1)
    assert frames == []
