# meikipop/screenshot/screenmanager.py
import logging
import threading
import time

from PIL import Image

from meikipop.config.config import config, IS_WAYLAND
from meikipop.gui.region_selector import RegionSelector

if IS_WAYLAND:
    from . import wayland_mss_shim

    mss = wayland_mss_shim.MSSModuleShim()
else:
    import mss

logger = logging.getLogger(__name__)  # Get the logger


# todo doesnt work when monitors change
class ScreenManager(threading.Thread):
    def __init__(self, shared_state, input_loop):
        super().__init__(daemon=True, name="ScreenManager")
        self.shared_state = shared_state
        self.monitor = None
        self.last_ocr_put_time = 0.0
        # Last screenshot with the popup masked out, plus the monitor geometry
        # it was captured from. Used to paint over the popup in new captures so
        # the popup can stay visible (hiding it made it flicker).
        self.last_image = None
        self.last_capture_geom = None
        self.last_mouse_pos = None
        self.input_loop = input_loop
        if config.scan_region == "region":
            if not self.set_scan_region():
                logger.info("Region selection cancelled; using the full monitor layout.")
                self.set_scan_screen(0)
        else:
            try:
                screen_idx = int(config.scan_region)
                self.set_scan_screen(screen_idx)
            except (ValueError, IndexError):
                logger.warning(f"Invalid screen '{config.scan_region}' in config, defaulting to screen 0.")
                self.set_scan_screen(0)

    def run(self):
        logger.debug("Screenshot thread started.")
        while self.shared_state.running:
            try:
                if config.auto_scan_mode and not config.is_enabled:
                    logger.debug(f"paused while auto mode")
                    self._sleep_and_handle_loop_exit(1)
                    continue
                self.shared_state.screenshot_trigger_event.wait()
                self.shared_state.screenshot_trigger_event.clear()
                if not self.shared_state.running: break
                logger.debug("Screenshot: Triggered!")

                # prevent multiple ocr runs during auto_scan_interval_seconds
                seconds_since_last_ocr = time.perf_counter() - self.last_ocr_put_time
                if config.auto_scan_mode and seconds_since_last_ocr < config.auto_scan_interval_seconds:
                    logger.debug(
                        f"...{seconds_since_last_ocr:.2f}s since last ocr, sleeping for another {config.auto_scan_interval_seconds - seconds_since_last_ocr:.2f}s")
                    self._sleep_and_handle_loop_exit(config.auto_scan_interval_seconds - seconds_since_last_ocr)
                    continue

                # prevent ocr runs without mouse movements for auto-on-mouse-move mode
                if config.auto_scan_mode and config.auto_scan_on_mouse_move and self.last_mouse_pos == self.input_loop.get_mouse_pos():
                    continue
                self.last_mouse_pos = self.input_loop.get_mouse_pos()

                # The popup must not be baked into the screenshot, otherwise OCR
                # sees the popup and loses the text behind it. Hiding the popup
                # on every mouse move made it flicker, so instead mask its
                # rectangle with pixels from the last popup-free frame. Only
                # fall back to hiding it when there is no frame to mask with.
                popup_rect = self.shared_state.popup_rect
                can_mask = self._can_mask_popup(popup_rect)
                start_time = time.perf_counter()
                if can_mask:
                    logger.debug("capture: masking popup rect %s", popup_rect)
                    with self.shared_state.screen_lock:
                        screenshot = self.take_screenshot()
                else:
                    self.shared_state.popup_hidden_for_capture.clear()
                    self.shared_state.capture_requested.set()
                    try:
                        hide_start = time.perf_counter()
                        hidden = self.shared_state.popup_hidden_for_capture.wait(timeout=0.3)
                        logger.debug("capture: popup hidden=%s after %.0fms", hidden,
                                     (time.perf_counter() - hide_start) * 1000)
                        logger.debug("screenmanager acquiring lock...")
                        with self.shared_state.screen_lock:
                            logger.debug("...successfully acquired lock by screenmanager")
                            start_time = time.perf_counter()
                            screenshot = self.take_screenshot()
                        logger.debug("...successfully released lock by screenmanager")
                    finally:
                        self.shared_state.capture_requested.clear()
                processing_duration = time.perf_counter() - start_time
                logger.debug(f"Screenshot {screenshot.size} complete in {processing_duration:.2f}s")

                img = Image.frombytes("RGB", screenshot.size, screenshot.bgra, "raw", "BGRX")
                capture_geom = self.get_scan_geometry()
                if can_mask:
                    img = self._mask_popup(img, popup_rect, capture_geom)

                if (self.last_image is not None
                        and self.last_image.size == img.size
                        and self.last_image.tobytes() == img.tobytes()):
                    logger.debug(f"Screen content didnt change... skipping ocr")
                    self.last_image = img
                    self.last_capture_geom = capture_geom
                    self._sleep_and_handle_loop_exit(0.1)
                    continue

                self.last_image = img.copy()
                self.last_capture_geom = capture_geom
                self.last_mouse_pos = self.input_loop.get_mouse_pos()
                self.shared_state.ocr_queue.put(img)
                self.last_ocr_put_time = time.perf_counter()
            except:
                logger.exception("An unexpected error occurred in the screenshot loop. Continuing...")
                self._sleep_and_handle_loop_exit(1)
        logger.debug("Screenshot thread stopped.")

    def take_screenshot(self):
        with mss.mss() as sct:
            sct_img = sct.grab(self.monitor)
            return sct_img

    def _can_mask_popup(self, popup_rect):
        """True when the popup can be painted over with a previous frame."""
        if not popup_rect or self.last_image is None or self.last_capture_geom is None:
            return False
        left, top, width, height = self.last_capture_geom
        # The captured monitor can change when the cursor moves to another
        # display; only mask when the previous frame matches that monitor.
        return (self.last_image.size == (width, height)
                and (left, top, width, height) == tuple(self.get_scan_geometry()))

    def _mask_popup(self, img, popup_rect, capture_geom):
        """Paint the previous popup-free frame over the popup rectangle."""
        if not popup_rect or self.last_image is None:
            return img
        left, top, width, height = capture_geom
        if (img.size != (width, height) or self.last_image.size != img.size
                or capture_geom != self.last_capture_geom):
            return img
        x, y, popup_width, popup_height = popup_rect
        pad = 4
        x0 = max(0, x - left - pad)
        y0 = max(0, y - top - pad)
        x1 = min(width, x - left + popup_width + pad)
        y1 = min(height, y - top + popup_height + pad)
        if x1 <= x0 or y1 <= y0:
            return img
        img.paste(self.last_image.crop((x0, y0, x1, y1)), (x0, y0))
        return img

    def set_scan_region(self):
        scan_rect = RegionSelector.get_region()
        if scan_rect:
            logger.info(f"Set scan area to region {scan_rect}")
            self.monitor = {"top": scan_rect.y(), "left": scan_rect.x(), "width": scan_rect.width(),
                            "height": scan_rect.height()}
            return True
        else:
            logger.info("Region selection cancelled.")
            return False

    def set_scan_screen(self, screen_index):
        logger.info(f"Set scan area to screen {screen_index}")
        with mss.mss() as sct:
            if screen_index < len(sct.monitors):
                logger.info(f"Set scan area to screen {screen_index}")
                self.monitor = sct.monitors[screen_index]
            else:
                logger.error(f"Cannot set scan screen: index {screen_index} is out of bounds.")

    def get_scan_geometry(self):
        if not self.monitor:
            return 0, 0, 0, 0
        return self.monitor["left"], self.monitor["top"], self.monitor["width"], self.monitor["height"]

    def force_screenshot_trigger(self):
        self.last_image = None
        self.last_capture_geom = None
        self.last_mouse_pos = None

    def _sleep_and_handle_loop_exit(self, interval):
        if config.auto_scan_mode:
            time.sleep(interval)
            self.shared_state.screenshot_trigger_event.set()
        else:
            self.shared_state.hit_scan_queue.trigger()

    @staticmethod
    def get_screens():
        with mss.mss() as sct:
            return sct.monitors