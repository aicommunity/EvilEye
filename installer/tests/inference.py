"""Run only on a disposable installed test site, using its own Python."""

from pathlib import Path
import json
import os
import sys


def offline(event, args):
    if (
        event == "socket.connect"
        and isinstance(args[1], tuple)
        and args[1][0] not in ("127.0.0.1", "::1")
    ):
        raise RuntimeError(f"Unexpected network access: {args[1][0]}")


def main():
    root = Path(sys.argv[1]).resolve()
    assert (root / ".evileye-test").is_file()
    info = json.loads((root / "app/active.json").read_text("utf8"))
    site = Path(info["Site"])
    assert site.parent == root and Path(sys.executable) == Path(info["Python"])
    os.chdir(site)
    os.environ.update(
        RF_HOME=str(site / "models"),
        YOLO_CONFIG_DIR=str(root / "yolo"),
        YOLO_OFFLINE="true",
        YOLO_AUTOINSTALL="false",
        NO_ALBUMENTATIONS_UPDATE="1",
        MPLCONFIGDIR=str(root / "mpl"),
    )
    sys.addaudithook(offline)
    import cv2
    import torch
    import numpy as np
    import onnxruntime as ort
    from ultralytics import YOLO

    cuda = info["Profile"] == "cuda"
    expected = "CUDAExecutionProvider" if cuda else "CPUExecutionProvider"
    assert expected in ort.get_available_providers()
    if cuda:
        assert torch.cuda.is_available()
        print(torch.cuda.get_device_name(0))
    session = ort.InferenceSession("models/osnet_ain_x1_0_M.onnx", providers=[expected])
    assert session.get_providers()[0] == expected
    inp = session.get_inputs()[0]
    shape = [d if isinstance(d, int) else 1 for d in inp.shape]
    result = session.run(None, {inp.name: np.zeros(shape, dtype=np.float32)})
    print(expected, result[0].shape)
    assert np.isfinite(result[0]).all()
    for path in sorted(Path("videos").glob("*")):
        v = cv2.VideoCapture(str(path))
        ok, frame = v.read()
        v.release()
        assert ok, path
        print(path.name, frame.shape)
    cfg = json.loads(Path("configs/single_video.json").read_text("utf8"))
    assert not cfg["controller"]["use_database"]
    model = YOLO("models/yolo11n.pt")
    v = cv2.VideoCapture("videos/planes_sample.mp4")
    detections = 0
    for frac in [0, 0.25, 0.5, 0.75]:
        v.set(cv2.CAP_PROP_POS_FRAMES, int(v.get(cv2.CAP_PROP_FRAME_COUNT) * frac))
        ok, frame = v.read()
        assert ok
        output = model(frame, device=0 if cuda else "cpu", verbose=False)[0]
        assert output.boxes.data.is_cuda == cuda
        detections += len(output.boxes)
        print(frac, [output.names[int(i)] for i in output.boxes.cls.tolist()][:8])
    assert detections > 0
    print("OK", info["Profile"], detections)


if __name__ == "__main__":
    main()
