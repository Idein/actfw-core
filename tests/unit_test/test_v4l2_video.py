"""Exercise V4L2 control handling of `Video` without camera hardware."""

import ctypes
import errno
import warnings
from typing import Dict, List, Optional, Set

import pytest
from actfw_core.v4l2.control import (
    V4L2_CID,
    V4L2_CTRL_FLAG_DISABLED,
    V4L2_CTRL_FLAG_INACTIVE,
    V4L2_CTRL_FLAG_NEXT_CTRL,
    V4L2_CTRL_FLAG_READ_ONLY,
    V4L2_CTRL_FLAG_WRITE_ONLY,
    V4L2_CTRL_TYPE,
    V4L2_EXPOSURE,
)
from actfw_core.v4l2.video import _VIDIOC, ControlReset, Video


class FakeControl:
    def __init__(self, cid: int, name: str, value: int, default: int, type_: int = V4L2_CTRL_TYPE.INTEGER, flags: int = 0):
        self.id = int(cid)
        self.name = name
        self.value = value
        self.default = default
        self.type = int(type_)
        self.flags = flags


class FakeCamera:
    """A UVC camera emulated at the level of VIDIOC_QUERYCTRL / G_CTRL / S_CTRL.

    Like the uvcvideo driver, a control becomes inactive while its automatic mode is enabled
    (`auto_of`: control ID -> (ID of the mode control, values of the mode meaning automatic)).

    `broken` (control ID -> errno) lists controls that the enumeration reaches but whose query fails,
    like a control that a camera advertises but does not implement. `queryctrl_errno` makes every
    VIDIOC_QUERYCTRL fail, like a device without controls (ENOTTY).
    """

    def __init__(
        self,
        controls: List[FakeControl],
        auto_of=None,
        rejected: Optional[Dict[int, Set[int]]] = None,
        broken: Optional[Dict[int, int]] = None,
        queryctrl_errno: Optional[int] = None,
    ):
        self.controls = {c.id: c for c in controls}
        self.auto_of = auto_of or {}
        self.rejected = rejected or {}
        self.broken = {int(cid): e for cid, e in (broken or {}).items()}
        self.queryctrl_errno = queryctrl_errno
        self.writes: List[tuple] = []
        self.queries = 0

    def flags(self, c: FakeControl) -> int:
        flags = c.flags
        if c.id in self.auto_of:
            mode_id, auto_values = self.auto_of[c.id]
            if self.controls[mode_id].value in auto_values:
                flags |= V4L2_CTRL_FLAG_INACTIVE
        return flags

    def ioctl(self, request, arg) -> int:
        obj = arg._obj
        if request == _VIDIOC.QUERYCTRL:
            assert obj.id & V4L2_CTRL_FLAG_NEXT_CTRL
            self.queries += 1
            if self.queryctrl_errno is not None:
                return self.fail(self.queryctrl_errno)
            after = obj.id & ~V4L2_CTRL_FLAG_NEXT_CTRL
            ids = sorted(cid for cid in [*self.controls, *self.broken] if cid > after)
            if not ids:
                return self.fail(errno.EINVAL)
            if ids[0] in self.broken:
                return self.fail(self.broken[ids[0]])
            c = self.controls[ids[0]]
            obj.id = c.id
            obj.type = c.type
            obj.name = (ctypes.c_uint8 * 32)(*c.name.encode())
            obj.default_value = c.default
            obj.flags = self.flags(c)
            return 0
        c = self.controls.get(obj.id)
        if c is None:
            return self.fail(errno.EINVAL)
        if request == _VIDIOC.G_CTRL:
            if self.flags(c) & V4L2_CTRL_FLAG_WRITE_ONLY:
                return self.fail(errno.EACCES)
            obj.value = c.value
            return 0
        if request == _VIDIOC.S_CTRL:
            flags = self.flags(c)
            if flags & (V4L2_CTRL_FLAG_READ_ONLY | V4L2_CTRL_FLAG_INACTIVE | V4L2_CTRL_FLAG_DISABLED):
                return self.fail(errno.EACCES)
            if obj.value in self.rejected.get(c.id, set()):
                return self.fail(errno.EINVAL)
            self.writes.append((c.name, obj.value))
            c.value = obj.value
            return 0
        raise AssertionError(f"unexpected ioctl {request}")

    @staticmethod
    def fail(e: int) -> int:
        ctypes.set_errno(e)
        return -1


def make_video(camera: FakeCamera) -> Video:
    video = Video.__new__(Video)  # skip opening a device
    video.device = "/dev/video0"
    video._ioctl = camera.ioctl
    return video


def cms_v51bk(exposure_auto: int, exposure_absolute: int, backlight: int) -> FakeCamera:
    """SANWA CMS-V51BK: automatic exposure is only aperture priority (3); AUTO (0) is rejected."""
    return FakeCamera(
        [
            FakeControl(V4L2_CID.BRIGHTNESS, "Brightness", 0, 0),
            FakeControl(V4L2_CID.BACKLIGHT_COMPENSATION, "Backlight Compensation", backlight, 55),
            FakeControl(V4L2_CID.EXPOSURE_AUTO, "Auto Exposure", exposure_auto, 3, V4L2_CTRL_TYPE.MENU),
            FakeControl(V4L2_CID.EXPOSURE_ABSOLUTE, "Exposure Time, Absolute", exposure_absolute, 166),
            FakeControl(V4L2_CID.EXPOSURE_AUTO_PRIORITY, "Exposure, Dynamic Framerate", 1, 0, V4L2_CTRL_TYPE.BOOLEAN),
        ],
        auto_of={V4L2_CID.EXPOSURE_ABSOLUTE: (V4L2_CID.EXPOSURE_AUTO, {0, 3})},
        rejected={V4L2_CID.EXPOSURE_AUTO: {V4L2_EXPOSURE.AUTO, V4L2_EXPOSURE.SHUTTER_PRIORITY}},
    )


def exposure_camera(rejected: Set[int]) -> FakeCamera:
    return FakeCamera(
        [FakeControl(V4L2_CID.EXPOSURE_AUTO, "Auto Exposure", V4L2_EXPOSURE.MANUAL, 3, V4L2_CTRL_TYPE.MENU)],
        rejected={V4L2_CID.EXPOSURE_AUTO: rejected},
    )


def test_set_exposure_time_none_falls_back_to_aperture_priority() -> None:
    # CMS-V51BK rejects AUTO (0): it used to stay in manual exposure.
    camera = cms_v51bk(exposure_auto=V4L2_EXPOSURE.MANUAL, exposure_absolute=10, backlight=55)
    video = make_video(camera)

    assert video.set_exposure_time(None) is True
    assert camera.controls[V4L2_CID.EXPOSURE_AUTO].value == V4L2_EXPOSURE.APERTURE_PRIORITY


@pytest.mark.parametrize(
    "rejected, expected",
    [
        # accepts both: AUTO as before
        (set(), V4L2_EXPOSURE.AUTO),
        # e.g. Arducam B0474
        ({V4L2_EXPOSURE.SHUTTER_PRIORITY, V4L2_EXPOSURE.APERTURE_PRIORITY}, V4L2_EXPOSURE.AUTO),
        # e.g. Logitech C922 / C615
        ({V4L2_EXPOSURE.AUTO, V4L2_EXPOSURE.SHUTTER_PRIORITY}, V4L2_EXPOSURE.APERTURE_PRIORITY),
    ],
)
def test_set_exposure_time_none(rejected: Set[int], expected: int) -> None:
    camera = exposure_camera(rejected)
    video = make_video(camera)

    assert video.set_exposure_time(None) is True
    assert camera.controls[V4L2_CID.EXPOSURE_AUTO].value == expected
    assert camera.writes == [("Auto Exposure", expected)]


def test_set_exposure_time_none_fails_without_automatic_mode() -> None:
    camera = exposure_camera({V4L2_EXPOSURE.AUTO, V4L2_EXPOSURE.APERTURE_PRIORITY})
    video = make_video(camera)

    assert video.set_exposure_time(None) is False
    assert camera.controls[V4L2_CID.EXPOSURE_AUTO].value == V4L2_EXPOSURE.MANUAL


def test_set_exposure_time_none_fails_without_exposure_control() -> None:
    video = make_video(FakeCamera([FakeControl(V4L2_CID.BRIGHTNESS, "Brightness", 0, 0)]))

    assert video.set_exposure_time(None) is False


def test_reset_controls_restores_automatic_exposure() -> None:
    camera = cms_v51bk(exposure_auto=V4L2_EXPOSURE.MANUAL, exposure_absolute=10, backlight=0)
    video = make_video(camera)

    resets = video.reset_controls()

    assert [str(r) for r in resets] == [
        "Backlight Compensation: 0 -> 55",
        "Auto Exposure: 1 -> 3",
        "Exposure, Dynamic Framerate: 1 -> 0",
    ]
    assert all(r.ok for r in resets)
    assert resets[1] == ControlReset(V4L2_CID.EXPOSURE_AUTO, "Auto Exposure", 1, 3, True)
    assert camera.controls[V4L2_CID.EXPOSURE_AUTO].value == V4L2_EXPOSURE.APERTURE_PRIORITY
    # the exposure time is inactive once the exposure mode is automatic: it is not written
    assert ("Exposure Time, Absolute", 166) not in camera.writes
    assert camera.controls[V4L2_CID.EXPOSURE_ABSOLUTE].value == 10


def test_reset_controls_then_manual_exposure() -> None:
    camera = cms_v51bk(exposure_auto=V4L2_EXPOSURE.MANUAL, exposure_absolute=10, backlight=55)
    video = make_video(camera)

    video.reset_controls()
    assert video.set_exposure_time(5) is True

    assert camera.controls[V4L2_CID.EXPOSURE_AUTO].value == V4L2_EXPOSURE.MANUAL
    assert camera.controls[V4L2_CID.EXPOSURE_ABSOLUTE].value == 50


def test_reset_controls_does_nothing_on_defaults() -> None:
    camera = cms_v51bk(exposure_auto=V4L2_EXPOSURE.APERTURE_PRIORITY, exposure_absolute=166, backlight=55)
    camera.controls[V4L2_CID.EXPOSURE_AUTO_PRIORITY].value = 0
    video = make_video(camera)

    assert video.reset_controls() == []
    assert camera.writes == []


def test_reset_controls_skips_unwritable_controls_and_types() -> None:
    camera = FakeCamera(
        [
            FakeControl(V4L2_CID.BRIGHTNESS, "Brightness", 10, 0),
            FakeControl(V4L2_CID.CONTRAST, "Contrast", 10, 0, flags=V4L2_CTRL_FLAG_DISABLED),
            FakeControl(V4L2_CID.SATURATION, "Saturation", 10, 0, flags=V4L2_CTRL_FLAG_READ_ONLY),
            FakeControl(V4L2_CID.HUE, "Hue", 10, 0, flags=V4L2_CTRL_FLAG_WRITE_ONLY),
            FakeControl(V4L2_CID.DO_WHITE_BALANCE, "Do White Balance", 1, 0, V4L2_CTRL_TYPE.BUTTON),
            FakeControl(V4L2_CID.CAMERA_CLASS, "Camera Controls", 1, 0, V4L2_CTRL_TYPE.CTRL_CLASS),
        ]
    )
    video = make_video(camera)

    assert [str(r) for r in video.reset_controls()] == ["Brightness: 10 -> 0"]
    assert camera.writes == [("Brightness", 0)]


def test_reset_controls_reports_failures_and_continues() -> None:
    camera = FakeCamera(
        [
            FakeControl(V4L2_CID.BRIGHTNESS, "Brightness", 10, 0),
            FakeControl(V4L2_CID.GAIN, "Gain", 10, 0),
        ],
        rejected={V4L2_CID.BRIGHTNESS: {0}},
    )
    video = make_video(camera)

    resets = video.reset_controls()

    assert resets == [
        ControlReset(V4L2_CID.BRIGHTNESS, "Brightness", 10, 0, False),
        ControlReset(V4L2_CID.GAIN, "Gain", 10, 0, True),
    ]
    assert str(resets[0]) == "Brightness: 10 -> 0 (failed)"


def test_reset_controls_exclude() -> None:
    camera = FakeCamera(
        [
            FakeControl(V4L2_CID.BRIGHTNESS, "Brightness", 10, 0),
            FakeControl(V4L2_CID.FOCUS_ABSOLUTE, "Focus, Absolute", 476, 210),
        ]
    )
    video = make_video(camera)

    assert [str(r) for r in video.reset_controls(exclude=[V4L2_CID.FOCUS_ABSOLUTE])] == ["Brightness: 10 -> 0"]
    assert camera.controls[V4L2_CID.FOCUS_ABSOLUTE].value == 476


def test_reset_controls_resets_controls_activated_by_a_later_mode() -> None:
    # FOCUS_ABSOLUTE comes before FOCUS_AUTO, and is inactive until autofocus is turned off by the reset.
    camera = FakeCamera(
        [
            FakeControl(V4L2_CID.FOCUS_ABSOLUTE, "Focus, Absolute", 476, 210),
            FakeControl(V4L2_CID.FOCUS_AUTO, "Focus, Automatic Continuous", 1, 0, V4L2_CTRL_TYPE.BOOLEAN),
        ],
        auto_of={V4L2_CID.FOCUS_ABSOLUTE: (V4L2_CID.FOCUS_AUTO, {1})},
    )
    video = make_video(camera)

    resets = video.reset_controls()

    assert [str(r) for r in resets] == ["Focus, Automatic Continuous: 1 -> 0", "Focus, Absolute: 476 -> 210"]
    assert camera.controls[V4L2_CID.FOCUS_ABSOLUTE].value == 210


def test_reset_controls_keeps_the_first_value_of_a_control_reset_twice() -> None:
    # e.g. a gain that the automatic exposure moves back right after the reset
    camera = FakeCamera([FakeControl(V4L2_CID.GAIN, "Gain", 68, 64)])
    original = camera.ioctl

    def ioctl(request, arg):
        result = original(request, arg)
        if request == _VIDIOC.S_CTRL:
            camera.controls[V4L2_CID.GAIN].value = 66
        return result

    video = make_video(camera)
    video._ioctl = ioctl

    assert video.reset_controls() == [ControlReset(V4L2_CID.GAIN, "Gain", 68, 64, True)]


def camera_with_broken_focus(error: int) -> FakeCamera:
    """Like SANWA CMS-V51BK: "Focus, Absolute" is listed between "Tilt, Absolute" and "Zoom, Absolute",
    but its query fails."""
    return FakeCamera(
        [
            FakeControl(V4L2_CID.TILT_ABSOLUTE, "Tilt, Absolute", 0, 0),
            FakeControl(V4L2_CID.ZOOM_ABSOLUTE, "Zoom, Absolute", 1, 0),
        ],
        broken={V4L2_CID.FOCUS_ABSOLUTE: error},
    )


def test_reset_controls_skips_controls_that_fail_with_eio() -> None:
    camera = camera_with_broken_focus(errno.EIO)
    video = make_video(camera)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        resets = video.reset_controls()

    assert [str(r) for r in resets] == ["Zoom, Absolute: 1 -> 0"]
    assert camera.controls[V4L2_CID.ZOOM_ABSOLUTE].value == 0


def test_reset_controls_skips_several_ids_up_to_the_failing_control() -> None:
    # The query fails while searching from "Tilt, Absolute", Tilt + 1 and Tilt + 2, as the failing
    # control ("Focus, Automatic Continuous") is 3 IDs away.
    camera = FakeCamera(
        [
            FakeControl(V4L2_CID.TILT_ABSOLUTE, "Tilt, Absolute", 0, 0),
            FakeControl(V4L2_CID.ZOOM_ABSOLUTE, "Zoom, Absolute", 1, 0),
        ],
        broken={V4L2_CID.FOCUS_AUTO: errno.EIO},
    )
    video = make_video(camera)

    resets = video.reset_controls()

    assert [str(r) for r in resets] == ["Zoom, Absolute: 1 -> 0"]
    gap = V4L2_CID.FOCUS_AUTO - V4L2_CID.TILT_ABSOLUTE
    # each of the 2 scans: 2 controls found, `gap` failed queries and the final EINVAL
    assert camera.queries == 2 * (2 + gap + 1)


def test_reset_controls_stops_on_errors_other_than_eio() -> None:
    # e.g. a camera that does not answer at all: retrying would wait for the timeout again
    camera = camera_with_broken_focus(errno.ETIMEDOUT)
    video = make_video(camera)

    match = r"stopped after control 0x009a0909 \(searching from 0x009a0909\): failed with ETIMEDOUT"
    with pytest.warns(RuntimeWarning, match=match):
        resets = video.reset_controls()

    assert resets == []
    assert camera.controls[V4L2_CID.ZOOM_ABSOLUTE].value == 1
    # each of the 2 scans: "Tilt, Absolute" and the failed query, which is not retried
    assert camera.queries == 2 * 2


def camera_with_eio_run(n: int) -> FakeCamera:
    """Brightness, then n IDs in a row whose query fails with EIO, then a control to reset."""
    first = int(V4L2_CID.BRIGHTNESS)
    return FakeCamera(
        [FakeControl(first, "Brightness", 0, 0), FakeControl(first + n + 1, "Late", 1, 0)],
        broken={first + 1 + i: errno.EIO for i in range(n)},
    )


def test_reset_controls_skips_up_to_the_limit() -> None:
    camera = camera_with_eio_run(Video._MAX_SKIPPED_CTRL_QUERIES)
    video = make_video(camera)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        resets = video.reset_controls()

    assert [str(r) for r in resets] == ["Late: 1 -> 0"]


def test_reset_controls_gives_up_after_the_limit() -> None:
    limit = Video._MAX_SKIPPED_CTRL_QUERIES
    camera = camera_with_eio_run(limit + 1)
    video = make_video(camera)

    with pytest.warns(RuntimeWarning, match=f"gave up after {limit + 1} queries failed with EIO"):
        resets = video.reset_controls()

    assert resets == []
    assert camera.controls[int(V4L2_CID.BRIGHTNESS) + limit + 2].value == 1
    # each of the 2 scans: "Brightness" and limit + 1 failed queries
    assert camera.queries == 2 * (1 + limit + 1)


def test_reset_controls_counts_failed_queries_of_a_scan_together() -> None:
    # The limit is for a whole scan: a control found between the failed queries does not restart the count.
    limit = Video._MAX_SKIPPED_CTRL_QUERIES
    before_mid = limit // 2
    after_mid = limit + 1 - before_mid
    first = int(V4L2_CID.BRIGHTNESS)
    mid = first + before_mid + 1
    late = mid + after_mid + 1
    camera = FakeCamera(
        [FakeControl(first, "Brightness", 0, 0), FakeControl(mid, "Mid", 0, 0), FakeControl(late, "Late", 1, 0)],
        broken={
            **{first + 1 + i: errno.EIO for i in range(before_mid)},
            **{mid + 1 + i: errno.EIO for i in range(after_mid)},
        },
    )
    video = make_video(camera)

    with pytest.warns(RuntimeWarning, match=f"stopped after control 0x{mid:08x} .*gave up after {limit + 1} queries"):
        resets = video.reset_controls()

    assert resets == []
    assert camera.controls[late].value == 1
    # each of the 2 scans: "Brightness", "Mid" and limit + 1 failed queries
    assert camera.queries == 2 * (2 + limit + 1)


def test_reset_controls_on_a_device_without_controls() -> None:
    camera = FakeCamera([], queryctrl_errno=errno.ENOTTY)
    video = make_video(camera)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert video.reset_controls() == []


@pytest.mark.parametrize("value", [None, 7])
def test_control_reset_str(value: Optional[int]) -> None:
    assert str(ControlReset(1, "Gain", value, 64, True)) == f"Gain: {value} -> 64"
