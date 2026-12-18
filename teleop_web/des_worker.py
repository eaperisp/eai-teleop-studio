"""Isolated KeyGoTech micArrSDK 1.1.119 worker. One JSON record per preview frame."""
from __future__ import annotations

import base64
import ctypes as ct
import json
import math
import os
from pathlib import Path
import signal
import sys
import time

# Only this short-lived worker needs the optional H2 SDK 1.1.119 path fix.
# The parent service, hands and other cameras keep their normal libraries.
if __name__ == "__main__" and os.environ.get("DES_SDK_ROOT"):
    compat = Path(os.environ["DES_SDK_ROOT"], "libmicArrSDK", "x86_64-linux-gnu",
                  "libh2_des119_product.so")
    preload = os.environ.get("LD_PRELOAD", "").split()
    if (sys.platform == "linux" and os.uname().machine == "x86_64" and compat.is_file()
            and not any(c.isspace() or c == ":" for c in str(compat)) and str(compat) not in preload):
        env = dict(os.environ, LD_PRELOAD=" ".join([str(compat), *preload]))
        os.execve(sys.executable, [sys.executable, *sys.argv], env)

import cv2
import numpy as np

I, F, P = ct.c_int, ct.c_float, ct.c_void_p
FP, IP = ct.POINTER(F), ct.POINTER(I)
ROWS, COLS = 240, 320


class Module(ct.Structure):
    _fields_ = [
        ("sn", ct.c_char_p), ("custDevID", ct.c_char_p), ("verFirmware", ct.c_char_p),
        ("fs", I), ("fps", I), ("angleH", F), ("angleV", F), ("shiftH", F), ("shiftV", F),
        ("refMicIndex", I), ("splCorrection", F), ("micSensorRange", F), ("micNum", I),
        ("rotateAngle", I), ("moduleName", ct.c_char_p), ("distance", F),
        ("laserShiftH", I), ("laserShiftV", I),
    ]


class Display(ct.Structure):
    # Read-only prefix of micArrDataToDisplay. The SDK owns all pointers.
    _fields_ = [
        ("frameNo", I), ("moduleState", I), ("moduleErrCode", I), ("micStatusNum", I),
        ("micStatus", IP), ("soundLen", I), ("sound0", FP), ("sound1", FP),
        ("sound2Len", I), ("sound2", FP), ("soundAudioLen", I), ("soundAudio", FP),
        ("soundAudioMax", F), ("spl", FP), ("acousticImageSplLen", I),
        ("acousticImageSpl", FP), ("acousticImageMax", F), ("acousticImageMin", F),
        ("fftLen", I), ("fft", FP), ("fftAmpMax", F), ("fftAmpMin", F),
        ("fftFreqStart", F), ("fftFreqDelta", F), ("prpdLen", I), ("prpdX", FP),
        ("prpdY", FP), ("prpdScaleMax", F), ("prpdScaleMin", F), ("dischargeTypeNum", I),
        ("dischargeType", IP), ("dischargeSeverity", IP), ("dischargeConfidence", FP),
        ("stftLen", I), ("stft", FP), ("stftAmpMax", F), ("stftAmpMin", F),
        ("stftFreqStart", F), ("stftFreqDelta", F), ("stftFreqNum", I),
        ("stftTimeDelta", F), ("stftFrameNum", I), ("sourceCoordLen", I),
        ("sourceCoordX", FP), ("sourceCoordY", FP), ("holographySourceCoordX", F),
        ("holographySourceCoordY", F), ("holographySpl", F), ("sourceDistance", F),
        ("rmsLen", I), ("rms0", FP), ("rms1", FP), ("spls", FP), ("realtime", ct.c_bool),
        ("leakRate", FP), ("leakLevel", FP), ("leakCost", FP), ("holographyLeakRate", F),
        ("holographyLeakLevel", F), ("holographyLeakCost", F), ("signLen", I), ("sign", P),
        ("soundRawInfoLen", I), ("soundRawInfo", P), ("ref", IP), ("leakRoiRate", F),
        ("leakRoiLevel", F), ("leakRoiCost", F), ("leakRoiSourceCoordX", F),
        ("leakRoiSourceCoordY", F), ("leakRoiSpl", F), ("leakRoiEnable", ct.c_bool),
        ("camImage", P), ("camImageLen", I), ("camImageWidth", ct.c_uint),
        ("camImageHeight", ct.c_uint),
    ]


def finite(v):
    return round(v, 5) if math.isfinite(v) else None


def read_frame(d):
    """Finish all copying before releasing the SDK frame."""
    if d.moduleState or d.moduleErrCode:
        raise RuntimeError(f"模块状态 {d.moduleState}，错误码 {d.moduleErrCode}。请检查激活状态与频带。")
    info = dict(frame=d.frameNo, captured=time.time(), discharges=[], prpd=[], samples=0)
    photo = None
    if d.camImage and 0 < d.camImageLen <= 12_000_000:
        photo = cv2.imdecode(np.frombuffer(ct.string_at(d.camImage, d.camImageLen), np.uint8), cv2.IMREAD_COLOR)
        if photo is not None and photo.shape[1] > 640:
            photo = cv2.resize(photo, (640, round(640 * photo.shape[0] / photo.shape[1])), interpolation=cv2.INTER_AREA)
    info["camera"] = photo is not None
    if d.acousticImageSpl and d.acousticImageSplLen == ROWS * COLS:
        grid = np.ctypeslib.as_array(d.acousticImageSpl, shape=(ROWS, COLS))
        if np.isfinite(grid).any():
            _, peak, _, (x, y) = cv2.minMaxLoc(grid, mask=np.isfinite(grid).astype(np.uint8))
            info.update(peak=finite(peak), source=[x, y], grid=[COLS, ROWS])
            floor = finite(d.acousticImageMin)
            if floor is None or not peak - 100 < floor < peak:
                floor = peak - 6
            info["floor"] = finite(floor)
            level = np.clip(np.nan_to_num((grid - floor) / (peak - floor)), 0, 1)
            field = cv2.resize(level, (640, 480) if photo is None else (photo.shape[1], photo.shape[0]))
            colors = cv2.applyColorMap((field * 255).astype(np.uint8), cv2.COLORMAP_TURBO)
            if photo is None:
                photo = colors
            else:
                alpha = np.sqrt(field[:, :, None]) * .78
                photo = (photo * (1 - alpha) + colors * alpha).astype(np.uint8)
    if photo is not None:
        ok, encoded = cv2.imencode(".jpg", photo, [cv2.IMWRITE_JPEG_QUALITY, 76])
        if ok:
            info["jpeg"] = base64.b64encode(encoded).decode("ascii")
    if d.prpdX and d.prpdY and 0 < d.prpdLen <= 2_000_000:
        x = np.ctypeslib.as_array(d.prpdX, shape=(d.prpdLen,))
        y = np.ctypeslib.as_array(d.prpdY, shape=(d.prpdLen,))
        good = np.isfinite(x) & np.isfinite(y)
        info["samples"] = int(good.sum())
        if info["samples"]:
            # Keep the largest pulse in each time bucket, not just every Nth sample.
            x, y = x[good], y[good]
            step = math.ceil(len(y) / 720)
            idx = np.abs(np.pad(y, (0, -len(y) % step))).reshape(-1, step).argmax(axis=1)
            idx += np.arange(len(idx)) * step
            info["prpd"] = np.column_stack((x[idx], y[idx])).astype(float).round(8).tolist()
    if d.dischargeType and 0 < d.dischargeTypeNum <= 32:
        for i in range(d.dischargeTypeNum):
            info["discharges"].append({
                "type": d.dischargeType[i],
                "severity": d.dischargeSeverity[i] if d.dischargeSeverity else None,
                "confidence": finite(d.dischargeConfidence[i]) if d.dischargeConfidence else None,
            })
    return info


def check(call, *args):
    rc = call(*args)
    if rc == -105:
        raise RuntimeError("声纹硬件读取失败（-105）。请检查 USB 连接，重新接入后点击开始采集。")
    if rc:
        raise RuntimeError(f"{call.__name__} 返回 {rc}")


def check_acm_access(count, root=Path("/sys/class/tty")):
    """Distinguish Linux USB presence from the SDK scan and serial permissions."""
    for tty in root.glob("ttyACM[0-9]*"):
        parent = tty / "device" / ".."
        try:
            if (parent / "product").read_text().strip() != "Acoustic imager":
                continue
        except OSError:
            continue
        dev = Path("/dev") / tty.name
        if not os.access(dev, os.R_OK | os.W_OK):
            raise RuntimeError(f"系统已发现声纹模块，但无权读写 {dev}。请检查 DES 串口权限。")
        if count == 0:
            raise RuntimeError(f"系统已发现 {dev}，SDK 枚举为 0。请检查 SDK 版本和 USB 产品路径兼容配置。")


def run(settings, emit, stopping):
    cv2.setNumThreads(1)
    sdk = ct.CDLL("libmicArrSDK.so")
    version = ct.create_string_buffer(128)
    check(sdk.micArrReadSDKVer, version, len(version))
    count = sdk.micArrDeviceNum()
    identity = dict(sdk=version.value.decode(errors="replace"), devices=count)
    if count < 0:
        emit(dict(sdk=identity["sdk"]))
        raise RuntimeError(f"USB 枚举失败，SDK 返回 {count}，请检查驱动与访问权限。")
    emit(identity)
    check_acm_access(count)
    if count == 0:
        raise RuntimeError("未检测到声纹模块。请检查模块供电、USB 数据线及访问权限，然后重新采集。")
    if count > 1:
        raise RuntimeError(f"检测到 {count} 台模块，当前仅支持接入一台 DES-F140。")
    handle = ct.c_ulonglong()
    check(sdk.micArrNewTask, ct.byref(handle))
    started = False
    try:
        model = Path(os.environ["DES_SDK_ROOT"], "micArrSDKDemo", "pdmodel").read_bytes()
        check(sdk.micArrLoadPrpdModel, handle, model, len(model))
        check(sdk.micArrWriteDataSource, handle, 0)
        check(sdk.micArrWriteAcousticImageSize, handle, ROWS, COLS)
        check(sdk.micArrWritePowerLineFreq, handle, F(settings["mains"]))
        check(sdk.micArrWritePRPDStatDuration, handle, F(.4))
        check(sdk.micArrWriteImagingAlg, handle, 1)
        check(sdk.micArrWriteImagingMode, handle, 3, 3)
        check(sdk.micArrStart, handle)
        started = True
        module = ct.POINTER(Module)()
        check(sdk.micArrReadModuleSettings, handle, ct.byref(module))
        try:
            m = module.contents
            identity.update(channels=m.micNum, rate=m.fs, fps=m.fps,
                            firmware=(m.verFirmware or b"").decode(errors="replace"),
                            module=(m.moduleName or b"").decode(errors="replace"))
        finally:
            sdk.micArrReleaseModuleSettings(module)
        emit(identity)
        if identity["channels"] != 140:
            raise RuntimeError(f"实际麦克风数为 {identity['channels']}，请核对 DES-F140 型号。")
        check(sdk.micArrWriteApplicationMode, handle, 0)
        high, low = F(settings["high"] * 1000), F(settings["low"] * 1000)
        check(sdk.micArrWriteFreqRange, handle, ct.byref(high), ct.byref(low), 1)
        check(sdk.micArrWriteDynamicRange, handle, F(settings["range"]))
        next_frame = 0
        while not stopping():
            d = ct.POINTER(Display)()
            check(sdk.micArrReadDataToDisplayTimeout, handle, ct.byref(d), 2000)
            try:
                if time.monotonic() < next_frame:
                    continue
                info = read_frame(d.contents)
                next_frame = time.monotonic() + .16
            finally:
                sdk.micArrReleaseDataToDisplay(d)
            emit({**identity, **info})
    finally:
        if started:
            sdk.micArrStop(handle)
        sdk.micArrCloseTask(handle)


if __name__ == "__main__":
    # Keep vendor C printf output out of the line-oriented IPC channel.
    pipe = os.fdopen(os.dup(1), "w", encoding="utf8")
    os.dup2(2, 1)
    stop = False

    def request_stop(*_):
        global stop
        stop = True

    def send(data):
        print(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")), file=pipe, flush=True)

    signal.signal(signal.SIGTERM, request_stop)
    try:
        run(json.loads(sys.argv[1]), send, lambda: stop)
    except Exception as exc:
        send({"error": str(exc)})
        sys.exit(1)
