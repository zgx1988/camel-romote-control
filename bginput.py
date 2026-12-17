"""纯后台窗口消息注入（PostMessage）：完全不移动物理鼠标、不抢占主屏焦点与键盘输入"""
import ctypes
from ctypes import wintypes
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)

WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_KILLFOCUS = 0x0008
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

WA_INACTIVE = 0
WA_ACTIVE = 1
GA_ROOT = 2

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010

CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
CWP_SKIPTRANSPARENT = 0x0004
CWP_FLAGS = CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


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
user32.GetForegroundWindow.argtypes = ()
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetGUIThreadInfo.argtypes = (wintypes.DWORD, ctypes.POINTER(GUITHREADINFO))
user32.GetGUIThreadInfo.restype = wintypes.BOOL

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


def _get_foreground_focus():
    """获取当前本地用户正在使用的前台顶层窗口及其内部焦点子窗口（用于操作后归还焦点）"""
    fg = user32.GetForegroundWindow()
    if not fg:
        return None, None
    tid = user32.GetWindowThreadProcessId(fg, None)
    if not tid:
        return fg, fg
    gti = GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(GUITHREADINFO)
    if user32.GetGUIThreadInfo(tid, ctypes.byref(gti)) and gti.hwndFocus:
        return fg, gti.hwndFocus
    return fg, fg


def _restore_foreground_focus(bg_root, bg_hwnd, fg_root, fg_focus):
    """若本地用户正在主屏其他窗口打字，立即撤回副屏窗口的临时激活/焦点，归还给主屏窗口"""
    if not fg_root or fg_root == bg_root:
        return
    if bg_hwnd and user32.IsWindow(bg_hwnd):
        user32.PostMessageW(bg_hwnd, WM_KILLFOCUS, fg_focus or 0, 0)
    if bg_root and user32.IsWindow(bg_root):
        user32.PostMessageW(bg_root, WM_ACTIVATE, WA_INACTIVE, 0)
    if user32.IsWindow(fg_root):
        user32.PostMessageW(fg_root, WM_ACTIVATE, WA_ACTIVE, 0)
    if fg_focus and user32.IsWindow(fg_focus):
        user32.PostMessageW(fg_focus, WM_SETFOCUS, bg_hwnd or 0, 0)


def window_at(ax: int, ay: int):
    """查找屏幕物理坐标 (ax, ay) 下最深层的可见子窗口句柄及客户区坐标"""
    pt = wintypes.POINT(int(ax), int(ay))
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return None, 0, 0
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
    """维护协同模式下的目标窗口句柄与按键状态，全程不移动物理鼠标、操作后立即归还主屏键盘焦点"""

    def __init__(self):
        self.target_hwnd = None
        self._btn_mask = 0
        self._saved_fg = None

    def move(self, ax: int, ay: int):
        hwnd, cx, cy = window_at(ax, ay)
        if hwnd:
            user32.PostMessageW(hwnd, WM_MOUSEMOVE, self._btn_mask, _makelparam(cx, cy))

    def button(self, ax: int, ay: int, btn: int, down: bool):
        hwnd, cx, cy = window_at(ax, ay)
        if not hwnd:
            return
        self.target_hwnd = hwnd
        root = user32.GetAncestor(hwnd, GA_ROOT)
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
            if self._saved_fg is None:
                self._saved_fg = _get_foreground_focus()
            self._btn_mask |= mask
            user32.PostMessageW(hwnd, msg, self._btn_mask, lp)
        else:
            self._btn_mask &= ~mask
            user32.PostMessageW(hwnd, msg, self._btn_mask, lp)
            if self._saved_fg is not None and self._btn_mask == 0:
                fg_root, fg_focus = self._saved_fg
                self._saved_fg = None
                _restore_foreground_focus(root, hwnd, fg_root, fg_focus)

    def wheel(self, ax: int, ay: int, delta: int, horizontal: bool = False):
        hwnd, _, _ = window_at(ax, ay)
        if not hwnd:
            return
        wp = ((int(delta) & 0xFFFF) << 16) | self._btn_mask
        lp = _makelparam(int(ax), int(ay))
        user32.PostMessageW(hwnd, WM_MOUSEHWHEEL if horizontal else WM_MOUSEWHEEL, wp, lp)

    def key(self, vk: int, down: bool):
        hwnd = self.target_hwnd
        if not hwnd or not user32.IsWindow(hwnd):
            return
        vk = int(vk) & 0xFF
        if not vk:
            return
        fg_root, fg_focus = _get_foreground_focus()
        root = user32.GetAncestor(hwnd, GA_ROOT)
        if fg_root and fg_root != root:
            user32.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)
        user32.PostMessageW(hwnd, WM_KEYDOWN if down else WM_KEYUP, vk, _key_lparam(vk, down))
        if fg_root and fg_root != root:
            _restore_foreground_focus(root, hwnd, fg_root, fg_focus)

    def send_text(self, ax: int, ay: int, text: str, enter: bool = True):
        """向目标坐标处的输入框后台投递文本并回车，等待 Electron/React 提交状态后再归还主屏焦点"""
        if not text:
            return
        hwnd, cx, cy = window_at(ax, ay)
        if not hwnd:
            hwnd = self.target_hwnd
        if not hwnd or not user32.IsWindow(hwnd):
            return
        self.target_hwnd = hwnd
        root = user32.GetAncestor(hwnd, GA_ROOT)
        fg_root, fg_focus = _get_foreground_focus()
        lp = _makelparam(cx, cy)

        # 通知副屏窗口接收输入并点击输入框
        if root and root != fg_root:
            user32.PostMessageW(root, WM_ACTIVATE, WA_ACTIVE, 0)
        user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp)
        user32.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)
        user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)
        # 等待 Electron/Chromium 渲染进程完成焦点切换
        time.sleep(0.06)

        raw = text.encode("utf-16-le")
        for i in range(0, len(raw), 2):
            code = raw[i] | (raw[i + 1] << 8)
            if code == 0x000A:
                user32.PostMessageW(hwnd, WM_CHAR, 0x0D, 1)
            else:
                user32.PostMessageW(hwnd, WM_CHAR, code, 1)

        # 等待 React/ProseMirror 将所有 WM_CHAR 字符同步进编辑器状态，防止失焦回滚清空
        time.sleep(max(0.08, min(0.3, len(text) * 0.004)))

        if enter:
            user32.PostMessageW(hwnd, WM_KEYDOWN, 0x0D, _key_lparam(0x0D, True))
            user32.PostMessageW(hwnd, WM_CHAR, 0x0D, 1)
            user32.PostMessageW(hwnd, WM_KEYUP, 0x0D, _key_lparam(0x0D, False))
            time.sleep(0.12)
        else:
            time.sleep(0.05)

        # 确认提交完毕后再归还主屏焦点
        _restore_foreground_focus(root, hwnd, fg_root, fg_focus)
