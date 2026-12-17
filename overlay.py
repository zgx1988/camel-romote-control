"""纯 Win32 透明穿透虚拟光标悬浮窗（协同模式下在被控端显示，不抢物理鼠标）"""
import ctypes
from ctypes import wintypes
import threading

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LONG_PTR = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LONG_PTR, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080
LWA_COLORKEY = 0x00000001

WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_NCHITTEST = 0x0084
WM_APP_UPDATE = 0x8001
WM_APP_STOP = 0x8002
HTTRANSPARENT = -1

COLOR_KEY = 0x00FF00FF  # 品红透明色
SIZE = 28


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


user32.RegisterClassExW.argtypes = (ctypes.POINTER(WNDCLASSEXW),)
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = (
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
)
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.restype = LONG_PTR
user32.SetLayeredWindowAttributes.argtypes = (wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD)
user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = (
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
)
user32.SetWindowPos.restype = wintypes.BOOL
user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.PostMessageW.restype = wintypes.BOOL
user32.DestroyWindow.argtypes = (wintypes.HWND,)
user32.DestroyWindow.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = (ctypes.c_int,)
user32.BeginPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
user32.EndPaint.restype = wintypes.BOOL
user32.FillRect.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH)
user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)

gdi32.CreateSolidBrush.argtypes = (wintypes.COLORREF,)
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.CreatePen.argtypes = (ctypes.c_int, ctypes.c_int, wintypes.COLORREF)
gdi32.CreatePen.restype = wintypes.HPEN
gdi32.SelectObject.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
gdi32.Polygon.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.POINT), ctypes.c_int)
gdi32.Polygon.restype = wintypes.BOOL

kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

_ARROW = (
    (1, 1), (1, 21), (6, 16), (10, 25), (13, 24), (9, 15), (16, 15),
)


class VirtualCursor:
    """被控端屏幕上的虚拟光标（蓝色箭头，完全鼠标穿透，不抢焦点）"""

    def __init__(self):
        self._hwnd = None
        self._pos = (0, 0)
        self._visible = False
        self._running = False
        self._ready = threading.Event()
        self._proc = None

    def start(self):
        if self._running:
            return
        self._running = True
        threading.Thread(target=self._run, daemon=True).start()
        self._ready.wait(timeout=1.5)

    def move(self, x: int, y: int):
        if not self._running:
            self.start()
        self._pos = (int(x), int(y))
        self._visible = True
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_APP_UPDATE, 0, 0)

    def hide(self):
        self._visible = False
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_APP_UPDATE, 0, 0)

    def stop(self):
        self._running = False
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_APP_STOP, 0, 0)

    def _run(self):
        hinst = kernel32.GetModuleHandleW(None)
        bg_brush = gdi32.CreateSolidBrush(COLOR_KEY)
        fill_brush = gdi32.CreateSolidBrush(0x00FF7B1A)  # BGR: 亮蓝色
        pen = gdi32.CreatePen(0, 2, 0x00FFFFFF)          # 白色描边
        pts = (wintypes.POINT * len(_ARROW))(*[wintypes.POINT(px, py) for px, py in _ARROW])

        def _wndproc(h, msg, wp, lp):
            if msg == WM_NCHITTEST:
                return HTTRANSPARENT
            if msg == WM_ERASEBKGND:
                return 1
            if msg == WM_PAINT:
                ps = PAINTSTRUCT()
                hdc = user32.BeginPaint(h, ctypes.byref(ps))
                rc = wintypes.RECT(0, 0, SIZE, SIZE)
                user32.FillRect(hdc, ctypes.byref(rc), bg_brush)
                old_p = gdi32.SelectObject(hdc, pen)
                old_b = gdi32.SelectObject(hdc, fill_brush)
                gdi32.Polygon(hdc, pts, len(_ARROW))
                gdi32.SelectObject(hdc, old_b)
                gdi32.SelectObject(hdc, old_p)
                user32.EndPaint(h, ctypes.byref(ps))
                return 0
            if msg == WM_APP_UPDATE:
                x, y = self._pos
                flags = SWP_NOSIZE | SWP_NOACTIVATE | (SWP_SHOWWINDOW if self._visible else SWP_HIDEWINDOW)
                user32.SetWindowPos(h, HWND_TOPMOST, x, y, 0, 0, flags)
                return 0
            if msg == WM_APP_STOP:
                user32.DestroyWindow(h)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(h, msg, wp, lp)

        self._proc = WNDPROC(_wndproc)
        cls_name = "LanRemoteVCursor_%d" % threading.get_ident()
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.hbrBackground = bg_brush
        wc.lpszClassName = cls_name
        user32.RegisterClassExW(ctypes.byref(wc))

        ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        hwnd = user32.CreateWindowExW(ex, cls_name, "", WS_POPUP, 0, 0, SIZE, SIZE, None, None, hinst, None)
        self._hwnd = hwnd
        if hwnd:
            user32.SetLayeredWindowAttributes(hwnd, COLOR_KEY, 255, LWA_COLORKEY)
        self._ready.set()

        if hwnd:
            msg = wintypes.MSG()
            while self._running and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

        self._hwnd = None
        gdi32.DeleteObject(bg_brush)
        gdi32.DeleteObject(fill_brush)
        gdi32.DeleteObject(pen)
