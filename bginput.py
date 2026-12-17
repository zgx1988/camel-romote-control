"""纯后台窗口消息注入（PostMessage）：完全不移动物理鼠标、不抢占主屏焦点"""
import ctypes
from ctypes import wintypes
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)

WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WA_ACTIVE = 1
GA_ROOT = 2
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010

CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
CWP_SKIPTRANSPARENT = 0x0004
CWP_FLAGS = CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT

user32.WindowFromPoint.argtypes = (wintypes.POINT,)
user32.WindowFromPoint.restype = wintypes.HWND
user32.ChildWindowFromPointEx.argtypes = (wintypes.HWND, wintypes.POINT, wintypes.UINT)
user32.ChildWindowFromPointEx.restype = wintypes.HWND
user32.ScreenToClient.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
user32.ScreenToClient.restype = wintypes.BOOL
user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.PostMessageW.restype = wintypes.BOOL
user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.IsWindow.argtypes = (wintypes.HWND,)
user32.IsWindow.restype = wintypes.BOOL
user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetAncestor.restype = wintypes.HWND

_EXTENDED = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E,
    0x5B, 0x5C, 0x5D, 0x6F, 0x90, 0xA3, 0xA5,
}


def _makelparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _key_lparam(vk: int, down: bool) -> int:
    scan = user32.MapVirtualKeyW(vk, 0) & 0xFF
    lp = 1 | (scan << 16)
    if vk in _EXTENDED:
        lp |= 1 << 24
    if not down:
        lp |= (1 << 30) | (1 << 31)
    return lp


def window_at(ax: int, ay: int):
    """查找屏幕物理坐标 (ax, ay) 下最深层的可见子窗口句柄及客户区坐标"""
    pt = wintypes.POINT(int(ax), int(ay))
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return None, 0, 0
    # 向下钻取到最深层子窗口（如 Electron/Chrome 的 Chrome_RenderWidgetHostHWND）
    for _ in range(8):
        cpt = wintypes.POINT(int(ax), int(ay))
        if not user32.ScreenToClient(hwnd, ctypes.byref(cpt)):
            break
        child = user32.ChildWindowFromPointEx(hwnd, cpt, CWP_FLAGS)
        if not child or child == hwnd:
            return hwnd, int(cpt.x), int(cpt.y)
        hwnd = child
    cpt = wintypes.POINT(int(ax), int(ay))
    user32.ScreenToClient(hwnd, ctypes.byref(cpt))
    return hwnd, int(cpt.x), int(cpt.y)


class BgInput:
    """维护协同模式下的目标窗口句柄与按键状态，全程不移动物理鼠标、不调用 SetForegroundWindow"""

    def __init__(self):
        self.target_hwnd = None
        self._btn_mask = 0

    def move(self, ax: int, ay: int):
        hwnd, cx, cy = window_at(ax, ay)
        if hwnd:
            user32.PostMessageW(hwnd, WM_MOUSEMOVE, self._btn_mask, _makelparam(cx, cy))

    def button(self, ax: int, ay: int, btn: int, down: bool):
        hwnd, cx, cy = window_at(ax, ay)
        if not hwnd:
            return
        self.target_hwnd = hwnd
        lp = _makelparam(cx, cy)
        user32.PostMessageW(hwnd, WM_MOUSEMOVE, self._btn_mask, lp)

        if btn == 1:
            msg = WM_LBUTTONDOWN if down else WM_LBUTTONUP
            mask = MK_LBUTTON
        elif btn == 3:
            msg = WM_RBUTTONDOWN if down else WM_RBUTTONUP
            mask = MK_RBUTTON
        elif btn == 2:
            msg = WM_MBUTTONDOWN if down else WM_MBUTTONUP
            mask = MK_MBUTTON
        else:
            return

        if down:
            self._btn_mask |= mask
            # 仅通过后台消息通知目标窗口处于激活/焦点状态，不调用 SetForegroundWindow，不抢主屏焦点
            root = user32.GetAncestor(hwnd, GA_ROOT)
            if root:
                user32.PostMessageW(root, WM_ACTIVATE, WA_ACTIVE, 0)
            user32.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)
            user32.PostMessageW(hwnd, msg, self._btn_mask, lp)
        else:
            self._btn_mask &= ~mask
            user32.PostMessageW(hwnd, msg, self._btn_mask, lp)

    def wheel(self, ax: int, ay: int, delta: int, horizontal: bool = False):
        hwnd, _, _ = window_at(ax, ay)
        if not hwnd:
            return
        wp = ((int(delta) & 0xFFFF) << 16) | self._btn_mask
        # WM_MOUSEWHEEL 的 lParam 是屏幕绝对坐标
        lp = _makelparam(int(ax), int(ay))
        user32.PostMessageW(hwnd, WM_MOUSEHWHEEL if horizontal else WM_MOUSEWHEEL, wp, lp)

    def key(self, vk: int, down: bool):
        hwnd = self.target_hwnd
        if not hwnd or not user32.IsWindow(hwnd):
            return
        vk = int(vk) & 0xFF
        if not vk:
            return
        user32.PostMessageW(hwnd, WM_KEYDOWN if down else WM_KEYUP, vk, _key_lparam(vk, down))

    def send_text(self, ax: int, ay: int, text: str, enter: bool = True):
        """向目标坐标处的输入框后台投递文本并回车，全程不碰物理鼠标与主屏焦点"""
        if not text:
            return
        hwnd, cx, cy = window_at(ax, ay)
        if not hwnd:
            hwnd = self.target_hwnd
        if not hwnd or not user32.IsWindow(hwnd):
            return
        self.target_hwnd = hwnd
        lp = _makelparam(cx, cy)
        # 后台点击该输入框 + 投递 WM_ACTIVATE/WM_SETFOCUS（全程不碰物理鼠标与主屏焦点）
        root = user32.GetAncestor(hwnd, GA_ROOT)
        if root:
            user32.PostMessageW(root, WM_ACTIVATE, WA_ACTIVE, 0)
        user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp)
        user32.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)
        user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)
        time.sleep(0.02)
        # 按 UTF-16 码元逐字投递 WM_CHAR（原生支持中文、英文、符号及 Emoji）
        raw = text.encode("utf-16-le")
        for i in range(0, len(raw), 2):
            code = raw[i] | (raw[i + 1] << 8)
            if code == 0x000A:  # \n
                user32.PostMessageW(hwnd, WM_CHAR, 0x0D, 1)
            else:
                user32.PostMessageW(hwnd, WM_CHAR, code, 1)
        if enter:
            time.sleep(0.02)
            user32.PostMessageW(hwnd, WM_KEYDOWN, 0x0D, _key_lparam(0x0D, True))
            user32.PostMessageW(hwnd, WM_KEYUP, 0x0D, _key_lparam(0x0D, False))
