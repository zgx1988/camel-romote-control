"""Windows 底层键盘钩子（WH_KEYBOARD_LL）：远程窗口获焦时拦截 Win+E、Alt+Tab 等系统快捷键，仅发往远程"""
import ctypes
from ctypes import wintypes
import logging
import queue
import threading

log = logging.getLogger("keyhook")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LONG_PTR = ctypes.c_ssize_t
WH_KEYBOARD_LL = 13
HC_ACTION = 0
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
LLKHF_INJECTED = 0x00000010
GA_ROOT = 2

HOOKPROC = ctypes.WINFUNCTYPE(LONG_PTR, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD)
user32.SetWindowsHookExW.restype = wintypes.HHOOK

user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
user32.UnhookWindowsHookEx.restype = wintypes.BOOL

user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.CallNextHookEx.restype = LONG_PTR

user32.GetForegroundWindow.argtypes = ()
user32.GetForegroundWindow.restype = wintypes.HWND

user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetAncestor.restype = wintypes.HWND

user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
user32.GetMessageW.restype = wintypes.BOOL

user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.PostThreadMessageW.restype = wintypes.BOOL

kernel32.GetCurrentThreadId.argtypes = ()
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


class LowLevelKeyHook:
    """当指定顶层窗口处于前台且 enabled=True 时，拦截所有按键（含 Win+E、Alt+Tab 等）并回调 on_key(vk, down)"""

    def __init__(self, target_widget, on_key):
        self.on_key = on_key
        self.enabled = True
        self.active = False
        target_widget.update_idletasks()
        h = target_widget.winfo_id()
        self.target_hwnd = user32.GetAncestor(h, GA_ROOT) or h
        self._q = queue.Queue(maxsize=256)
        self._running = False
        self._hook_tid = None
        self._ready = threading.Event()
        self._hook_proc = None

    def start(self) -> bool:
        if self._running:
            return self.active
        self._running = True
        threading.Thread(target=self._dispatch_loop, daemon=True).start()
        threading.Thread(target=self._hook_loop, daemon=True).start()
        self._ready.wait(timeout=1.5)
        return self.active

    def stop(self):
        self._running = False
        self.enabled = False
        tid = self._hook_tid
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass

    def _dispatch_loop(self):
        while self._running:
            item = self._q.get()
            if item is None:
                break
            try:
                self.on_key(item[0], item[1])
            except Exception:
                pass

    def _hook_loop(self):
        self._hook_tid = kernel32.GetCurrentThreadId()
        hhook = None

        def _proc(nCode, wParam, lParam):
            if nCode == HC_ACTION and self.enabled and self._running:
                if wParam in (WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP):
                    kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    # 忽略本机 SendInput 注入的事件，防止自连死循环
                    if not (kb.flags & LLKHF_INJECTED):
                        fg = user32.GetForegroundWindow()
                        if fg and fg == self.target_hwnd:
                            down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                            try:
                                self._q.put_nowait((int(kb.vkCode), down))
                            except queue.Full:
                                pass
                            return 1  # 吞掉按键，本机系统不再响应 Win+E / Alt+Tab 等
            return user32.CallNextHookEx(hhook, nCode, wParam, lParam)

        self._hook_proc = HOOKPROC(_proc)
        hhook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc, None, 0)
        self.active = bool(hhook)
        if not hhook:
            log.warning("底层键盘钩子安装失败 err=%s", ctypes.get_last_error())
            self._ready.set()
            return
        self._ready.set()
        msg = wintypes.MSG()
        while self._running and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        try:
            user32.UnhookWindowsHookEx(hhook)
        except Exception:
            pass
        self.active = False
