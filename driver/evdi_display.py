"""ctypes bindings for libevdi (1.14.x ABI) plus a small virtual-display wrapper."""
import ctypes as C
import glob, os, re, select, threading

def _load():
    """Prefer the locally built 1.15.0 library (matches our kernel module)."""
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in sorted(glob.glob(os.path.join(
            here, "..", "evdi-src", "evdi-*", "library", "libevdi.so.1.*")),
            reverse=True):
        try:
            return C.CDLL(cand)
        except OSError:
            pass
    return C.CDLL("libevdi.so.1")


_lib = _load()

DRM_MODE_DPMS_ON = 0


class EvdiRect(C.Structure):
    _fields_ = [("x1", C.c_int), ("y1", C.c_int), ("x2", C.c_int), ("y2", C.c_int)]


class EvdiMode(C.Structure):
    _fields_ = [("width", C.c_int), ("height", C.c_int), ("refresh_rate", C.c_int),
                ("bits_per_pixel", C.c_int), ("pixel_format", C.c_uint)]


class EvdiBuffer(C.Structure):
    _fields_ = [("id", C.c_int), ("buffer", C.c_void_p), ("width", C.c_int),
                ("height", C.c_int), ("stride", C.c_int),
                ("rects", C.POINTER(EvdiRect)), ("rect_count", C.c_int)]


class EvdiCursorSet(C.Structure):
    _fields_ = [("hot_x", C.c_int32), ("hot_y", C.c_int32),
                ("width", C.c_uint32), ("height", C.c_uint32),
                ("enabled", C.c_uint8), ("buffer_length", C.c_uint32),
                ("buffer", C.POINTER(C.c_uint32)), ("pixel_format", C.c_uint32),
                ("stride", C.c_uint32)]


class EvdiCursorMove(C.Structure):
    _fields_ = [("x", C.c_int32), ("y", C.c_int32)]


class EvdiDdcciData(C.Structure):
    _fields_ = [("address", C.c_uint16), ("flags", C.c_uint16),
                ("buffer_length", C.c_uint32), ("buffer", C.POINTER(C.c_uint8))]


CB = C.CFUNCTYPE
DPMS_CB = CB(None, C.c_int, C.c_void_p)
MODE_CB = CB(None, EvdiMode, C.c_void_p)
UPDATE_CB = CB(None, C.c_int, C.c_void_p)
CRTC_CB = CB(None, C.c_int, C.c_void_p)
CURSOR_SET_CB = CB(None, EvdiCursorSet, C.c_void_p)
CURSOR_MOVE_CB = CB(None, EvdiCursorMove, C.c_void_p)
DDCCI_CB = CB(None, EvdiDdcciData, C.c_void_p)


class EvdiEventContext(C.Structure):
    _fields_ = [("dpms_handler", DPMS_CB), ("mode_changed_handler", MODE_CB),
                ("update_ready_handler", UPDATE_CB), ("crtc_state_handler", CRTC_CB),
                ("cursor_set_handler", CURSOR_SET_CB),
                ("cursor_move_handler", CURSOR_MOVE_CB),
                ("ddcci_data_handler", DDCCI_CB), ("user_data", C.c_void_p)]


_lib.evdi_add_device.restype = C.c_int
_lib.evdi_check_device.argtypes = [C.c_int]
_lib.evdi_check_device.restype = C.c_int
_lib.evdi_open.argtypes = [C.c_int]
_lib.evdi_open.restype = C.c_void_p
_lib.evdi_close.argtypes = [C.c_void_p]
_lib.evdi_connect.argtypes = [C.c_void_p, C.POINTER(C.c_ubyte), C.c_uint, C.c_uint32]
_lib.evdi_disconnect.argtypes = [C.c_void_p]
_lib.evdi_register_buffer.argtypes = [C.c_void_p, EvdiBuffer]
_lib.evdi_unregister_buffer.argtypes = [C.c_void_p, C.c_int]
_lib.evdi_request_update.argtypes = [C.c_void_p, C.c_int]
_lib.evdi_request_update.restype = C.c_bool
_lib.evdi_grab_pixels.argtypes = [C.c_void_p, C.POINTER(EvdiRect), C.POINTER(C.c_int)]
_lib.evdi_handle_events.argtypes = [C.c_void_p, C.POINTER(EvdiEventContext)]
_lib.evdi_get_event_ready.argtypes = [C.c_void_p]
_lib.evdi_get_event_ready.restype = C.c_int

AVAILABLE, UNRECOGNIZED, NOT_PRESENT = 0, 1, 2
MAX_RECTS = 16


class VirtualDisplay:
    """One evdi virtual monitor. Blocks until the desktop assigns it a mode."""

    def __init__(self, edid: bytes, sku_area_limit=(3840 * 2160), node=None):
        self.node, self.handle = self._open_device(node)

        self.mode = None
        self.buffer = None
        self._buf_id = 1
        self._ready = threading.Event()
        self._update_done = threading.Event()

        def on_mode(m, _ud):
            self.mode = (m.width, m.height, m.bits_per_pixel, m.refresh_rate)
            self._ready.set()

        def on_update(_b, _ud):
            self._update_done.set()

        self._cb_mode = MODE_CB(on_mode)
        self._cb_update = UPDATE_CB(on_update)
        self.ctx = EvdiEventContext()
        self.ctx.mode_changed_handler = self._cb_mode
        self.ctx.update_ready_handler = self._cb_update

        buf = (C.c_ubyte * len(edid)).from_buffer_copy(edid)
        _lib.evdi_connect(self.handle, buf, len(edid), sku_area_limit)
        self.fd = _lib.evdi_get_event_ready(self.handle)

    @staticmethod
    def _evdi_cards():
        """DRM card indices backing evdi platform devices, in evdi.N order.

        evdi_check_device() indexes /dev/dri/cardN, which is NOT the evdi
        device number: evdi.0 may be card0 while evdi.1 is card3, with the
        real GPUs occupying the numbers in between.
        """
        cards = []
        for d in sorted(glob.glob("/sys/devices/platform/evdi.*"),
                        key=lambda p: int(p.rsplit(".", 1)[1])):
            for c in glob.glob(d + "/drm/card*"):
                m = re.fullmatch(r"card(\d+)", os.path.basename(c))
                if m:
                    cards.append(int(m.group(1)))
        return cards

    @staticmethod
    def _looks_idle(card):
        """Heuristic preference only. A connector left 'connected' by a
        SIGKILLed client is stale, so this can never be the sole test."""
        for st in glob.glob(f"/sys/class/drm/card{card}-*/status"):
            try:
                if open(st).read().strip() == "connected":
                    return False
            except OSError:
                pass
        return True

    @staticmethod
    def _open_device(preferred=None):
        """Actually open an evdi device; that is the only reliable liveness
        test, since connector status can be stale."""
        cards = VirtualDisplay._evdi_cards()
        order = []
        if preferred is not None and preferred < len(cards):
            order.append(cards[preferred])
        order += [c for c in cards if c not in order and VirtualDisplay._looks_idle(c)]
        order += [c for c in cards if c not in order]
        for card in order:
            if _lib.evdi_check_device(card) != AVAILABLE:
                continue
            h = _lib.evdi_open(card)
            if h:
                return card, h
        if _lib.evdi_add_device() >= 0:
            for card in VirtualDisplay._evdi_cards():
                if _lib.evdi_check_device(card) != AVAILABLE:
                    continue
                h = _lib.evdi_open(card)
                if h:
                    return card, h
        raise RuntimeError("no free evdi device (is the module loaded?)")

    def pump(self, timeout=0.1):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if r:
            _lib.evdi_handle_events(self.handle, C.byref(self.ctx))

    def wait_for_mode(self, timeout=20.0):
        import time
        end = time.time() + timeout
        while time.time() < end:
            self.pump(0.1)
            if self._ready.is_set():
                return self.mode
        return None

    def allocate(self):
        w, h, _bpp, _hz = self.mode
        stride = w * 4
        self._raw = C.create_string_buffer(stride * h)
        self._rects = (EvdiRect * MAX_RECTS)()
        b = EvdiBuffer(id=self._buf_id, buffer=C.cast(self._raw, C.c_void_p),
                       width=w, height=h, stride=stride,
                       rects=self._rects, rect_count=MAX_RECTS)
        self.buffer = b
        _lib.evdi_register_buffer(self.handle, b)
        return w, h

    def frame_view(self):
        """Zero-copy view of the current framebuffer (BGRA).

        evdi_grab_pixels writes in place, so the buffer always holds the most
        recent frame. Copying it out was costing ~8 MB per frame per panel.
        """
        return memoryview(self._raw)[:self.mode[0] * self.mode[1] * 4]

    def grab(self, timeout=0.25):
        """Refresh the framebuffer in place. True if new pixels arrived."""
        self._update_done.clear()
        ready = _lib.evdi_request_update(self.handle, self._buf_id)
        if not ready:
            import time
            end = time.time() + timeout
            while not self._update_done.is_set() and time.time() < end:
                self.pump(0.02)
            if not self._update_done.is_set():
                return False
        n = C.c_int(MAX_RECTS)
        _lib.evdi_grab_pixels(self.handle, self._rects, C.byref(n))
        return True

    def close(self):
        try:
            if self.buffer is not None:
                _lib.evdi_unregister_buffer(self.handle, self._buf_id)
            _lib.evdi_disconnect(self.handle)
            _lib.evdi_close(self.handle)
        except Exception:
            pass
