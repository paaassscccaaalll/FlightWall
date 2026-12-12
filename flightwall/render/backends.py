"""Output backends: the real LED matrix (hzeller rgbmatrix) or an emulator.

Matrix hardware options are applied only at start-up: a change makes the
renderer exit with its restart code (see HardwareBackend.reconfigure).

Both take one Pillow RGB frame per call to show() and export a PNG preview via
flightwall.ipc.write_frame_png for the web UI (emulator every 0.1 s, hardware
every 1 s). Brightness is always capped at config.BRIGHTNESS_HARD_MAX.
"""

from __future__ import annotations

import io
import logging
import time
from pathlib import Path

from PIL import Image

from .. import ipc
from ..config import BRIGHTNESS_HARD_MAX, Matrix
from .draw import apply_dim

log = logging.getLogger(__name__)

# Matrix fields that do not need a re-init when they change.
_LIVE_FIELDS = {"fps", "backend", "rotate_180"}


class RestartRequired(RuntimeError):
    """The renderer must exit (systemd restarts it) for a change to take effect."""


def rgbmatrix_available() -> bool:
    try:
        import rgbmatrix  # noqa: F401
        return True
    except Exception:
        return False


def _hw_key(m: Matrix) -> dict:
    return {k: v for k, v in m.model_dump().items() if k not in _LIVE_FIELDS}


class Backend:
    name = "base"
    preview_interval = 1.0

    def __init__(self, matrix_cfg: Matrix, preview: bool = True):
        self.cfg = matrix_cfg
        self.preview = preview
        self.brightness = 50
        self._last_preview = 0.0
        self._preview_failed_logged = False

    @property
    def size(self) -> tuple[int, int]:
        return (self.cfg.cols * self.cfg.chain_length, self.cfg.rows * self.cfg.parallel)

    def set_brightness(self, value: int) -> None:
        self.brightness = max(0, min(BRIGHTNESS_HARD_MAX, int(value)))

    def reconfigure(self, matrix_cfg: Matrix) -> None:
        self.cfg = matrix_cfg

    def show(self, img: Image.Image) -> None:
        raise NotImplementedError

    def clear(self) -> None:
        pass

    def close(self) -> None:
        self.clear()

    # preview -------------------------------------------------------------
    def _preview_image(self, img: Image.Image) -> Image.Image:
        return img

    def maybe_export(self, img: Image.Image, now: float | None = None) -> bool:
        if not self.preview:
            return False
        now = time.monotonic() if now is None else now
        if now - self._last_preview < self.preview_interval:
            return False
        self._last_preview = now
        try:
            buf = io.BytesIO()
            self._preview_image(img).save(buf, format="PNG", optimize=False, compress_level=1)
            ipc.write_frame_png(buf.getvalue())
            return True
        except OSError as e:  # e.g. file locked by a reader on Windows: skip this frame
            if not self._preview_failed_logged:
                log.warning("frame preview export failed (%s); will keep trying", e)
                self._preview_failed_logged = True
            return False


def preview_dim_factor(brightness: int) -> float:
    """Rough perceived-brightness mapping for the emulator preview (70 % -> 1.0)."""
    if brightness <= 0:
        return 0.0
    return min(1.0, (brightness / float(BRIGHTNESS_HARD_MAX)) ** 0.6)


class EmulatorBackend(Backend):
    """No hardware: frames only go to the preview PNG (and `last_frame`)."""

    name = "emulator"
    preview_interval = 0.1

    def __init__(self, matrix_cfg: Matrix, preview: bool = True):
        super().__init__(matrix_cfg, preview)
        self.last_frame: Image.Image | None = None

    def _preview_image(self, img: Image.Image) -> Image.Image:
        return apply_dim(img, preview_dim_factor(self.brightness))

    def show(self, img: Image.Image) -> None:
        self.last_frame = img
        self.maybe_export(img)

    def clear(self) -> None:
        blank = Image.new("RGB", self.size)
        self.last_frame = blank
        self._last_preview = 0.0
        self.maybe_export(blank)


MATRIX_BUILD_MARK = Path("/opt/flightwall/.matrix-built")  # written by deploy/install.sh


def pillow_fast_path_ok(mark: Path = MATRIX_BUILD_MARK) -> bool:
    """SetImage(unsafe=True) reads Pillow's internal image struct, whose layout
    changes between Pillow releases. Use it only if the matrix library was built
    against the Pillow version running now ("<commit> pillow-<version>")."""
    import PIL
    try:
        built = mark.read_text(encoding="utf-8").split()
    except OSError:
        return False
    return f"pillow-{PIL.__version__}" in built


class HardwareBackend(Backend):
    """hzeller rpi-rgb-led-matrix: SetImage on an offscreen canvas + SwapOnVSync."""

    name = "hardware"
    preview_interval = 1.0

    def __init__(self, matrix_cfg: Matrix, preview: bool = True, brightness: int = 50):
        super().__init__(matrix_cfg, preview)
        self.brightness = max(1, min(BRIGHTNESS_HARD_MAX, brightness))
        self.matrix = None
        self.canvas = None
        self.fast_set_image = pillow_fast_path_ok()
        if not self.fast_set_image:
            log.warning("matrix library not built for Pillow in use: using the slower safe SetImage path")
        self._open()

    def _options(self):
        from rgbmatrix import RGBMatrixOptions  # type: ignore[import-not-found]
        m = self.cfg
        o = RGBMatrixOptions()
        o.rows = m.rows
        o.cols = m.cols
        o.chain_length = m.chain_length
        o.parallel = m.parallel
        o.hardware_mapping = m.hardware_mapping
        o.gpio_slowdown = m.gpio_slowdown
        o.pwm_bits = m.pwm_bits
        o.pwm_lsb_nanoseconds = m.pwm_lsb_nanoseconds
        o.limit_refresh_rate_hz = m.limit_refresh_rate_hz
        if m.panel_type:
            o.panel_type = m.panel_type
        o.multiplexing = m.multiplexing
        o.row_address_type = m.row_address_type
        o.scan_mode = m.scan_mode
        o.show_refresh_rate = 1 if m.show_refresh_rate else 0
        for name, value in (("led_rgb_sequence", m.led_rgb_sequence), ("pwm_dither_bits", m.pwm_dither_bits),
                            ("disable_hardware_pulsing", bool(m.disable_hardware_pulsing))):
            if hasattr(o, name):  # older bindings may lack some of these
                setattr(o, name, value)
        o.brightness = max(1, min(BRIGHTNESS_HARD_MAX, self.brightness))
        if hasattr(o, "drop_privileges"):
            o.drop_privileges = False   # renderer keeps root: simple file access (see ARCHITECTURE)
        return o

    def _open(self) -> None:
        from rgbmatrix import RGBMatrix  # type: ignore[import-not-found]
        self.matrix = RGBMatrix(options=self._options())
        self.canvas = self.matrix.CreateFrameCanvas()
        self._apply_brightness()
        log.info("matrix ready: %dx%d, mapping=%s, slowdown=%d", self.matrix.width, self.matrix.height,
                 self.cfg.hardware_mapping, self.cfg.gpio_slowdown)

    def _apply_brightness(self) -> None:
        b = max(1, min(BRIGHTNESS_HARD_MAX, self.brightness))
        for target in (self.matrix, self.canvas):
            try:
                if target is not None:
                    target.brightness = b
            except Exception:  # older bindings: canvas has no brightness property
                pass

    def set_brightness(self, value: int) -> None:
        old = self.brightness
        super().set_brightness(value)
        if self.brightness != old and self.brightness > 0:
            self._apply_brightness()

    def reconfigure(self, matrix_cfg: Matrix) -> None:
        """Hardware options changed? Upstream keeps GPIO/timing state in process-wide
        statics (InitGPIO etc.), so an in-process re-init is unsafe: raise
        RestartRequired and let the caller exit so systemd restarts us with the
        new options. Live fields (fps) just update."""
        if _hw_key(matrix_cfg) == _hw_key(self.cfg):
            self.cfg = matrix_cfg
            return
        raise RestartRequired("matrix hardware options changed")

    def show(self, img: Image.Image) -> None:
        if self.matrix is None:
            return
        if self.brightness <= 0:
            self.canvas.Clear()
        else:
            if img.mode != "RGB":
                img = img.convert("RGB")
            out = img.transpose(Image.ROTATE_180) if self.cfg.rotate_180 else img
            self.canvas.SetImage(out, 0, 0, unsafe=self.fast_set_image)
        self.canvas = self.matrix.SwapOnVSync(self.canvas)
        self.maybe_export(img if self.brightness > 0 else Image.new("RGB", img.size))

    def clear(self) -> None:
        try:
            if self.matrix is not None:
                self.matrix.Clear()
        except Exception:
            pass

    def close(self) -> None:
        self.clear()
        m = self.matrix
        self.matrix = self.canvas = None
        del m


def create_backend(matrix_cfg: Matrix, force: str | None = None, preview: bool = True,
                   brightness: int = 50) -> Backend:
    """force/backends: "hardware", "emulator" or "auto" (hardware if rgbmatrix imports)."""
    kind = force or matrix_cfg.backend
    if kind == "auto":
        kind = "hardware" if rgbmatrix_available() else "emulator"
    if kind == "hardware":
        return HardwareBackend(matrix_cfg, preview, brightness)
    be = EmulatorBackend(matrix_cfg, preview)
    be.set_brightness(brightness)
    return be
