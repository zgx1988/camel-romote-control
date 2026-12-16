"""Windows 原生文件拖拽支持（挂接顶层窗口及子画布 HWND，兼容 PyInstaller 单文件）"""
import ctypes
from ctypes import wintypes
import queue

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

LONG_PTR = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LONG_PTR, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

GWLP_WNDPROC = -4
WM_DROPFILES = 0x0233
WM_COPYDATA = 0x004A
WM_COPYGLOBALDATA = 0x0049
WM_DESTROY = 0x0002
GA_ROOT = 2
MSGFLT_ALLOW = 1

user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
user32.GetAncestor.restype = wintypes.HWND

try:
    _SetWindowLongPtr = user32.SetWindowLongPtrW
except AttributeError:
    _SetWindowLongPtr = user32.SetWindowLongW
_SetWindowLongPtr.argtypes = (wintypes.HWND, ctypes.c_int, LONG_PTR)
_SetWindowLongPtr.restype = LONG_PTR

user32.CallWindowProcW.argtypes = (LONG_PTR, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.CallWindowProcW.restype = LONG_PTR

shell32.DragAcceptFiles.argtypes = (wintypes.HWND, wintypes.BOOL)
shell32.DragAcceptFiles.restype = None

shell32.DragQueryFileW.argtypes = (wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT)
shell32.DragQueryFileW.restype = wintypes.UINT

shell32.DragFinish.argtypes = (wintypes.HANDLE,)
shell32.DragFinish.restype = None

try:
    user32.ChangeWindowMessageFilterEx.argtypes = (
        wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p
    )
    user32.ChangeWindowMessageFilterEx.restype = wintypes.BOOL
except Exception:
    pass


class DropHook:
    """将 Windows 文件拖拽挂接到 Tk 窗口及其画布子窗口，拖到画面任意位置都能触发 callback(paths)"""

    def __init__(self, widget, callback=None, extra_widgets=()):
        self.widget = widget
        self.callback = callback
        self._queue = queue.Queue()
        self._hooks = {}  # hwnd -> (old_proc, new_proc_ref)
        self._install([widget] + list(extra_widgets))

    def poll(self):
        """在 Tk 主线程定时器中调用，安全取出拖入的文件列表并触发回调"""
        while True:
            try:
                paths = self._queue.get_nowait()
            except queue.Empty:
                break
            if self.callback and paths:
                self.callback(paths)

    @property
    def hwnd(self):
        return next(iter(self._hooks), None)

    def _allow_uipi(self, hwnd):
        for msg in (WM_DROPFILES, WM_COPYDATA, WM_COPYGLOBALDATA):
            try:
                user32.ChangeWindowMessageFilterEx(hwnd, msg, MSGFLT_ALLOW, None)
            except Exception:
                pass

    def _install(self, widgets):
        self.widget.update()
        hwnds = []
        for w in widgets:
            try:
                h = w.winfo_id()
                if h and h not in hwnds:
                    hwnds.append(h)
                root_h = user32.GetAncestor(h, GA_ROOT)
                if root_h and root_h not in hwnds:
                    hwnds.append(root_h)
            except Exception:
                continue

        for hwnd in hwnds:
            self._hook_hwnd(hwnd)

    def _hook_hwnd(self, hwnd):
        if hwnd in self._hooks:
            return
        self._allow_uipi(hwnd)
        shell32.DragAcceptFiles(hwnd, True)

        def _wndproc(h, msg, wp, lp):
            if msg == WM_DROPFILES:
                hdrop = wintypes.HANDLE(wp)
                paths = []
                try:
                    count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                    for i in range(count):
                        ln = shell32.DragQueryFileW(hdrop, i, None, 0)
                        buf = ctypes.create_unicode_buffer(ln + 1)
                        shell32.DragQueryFileW(hdrop, i, buf, ln + 1)
                        if buf.value:
                            paths.append(buf.value)
                finally:
                    shell32.DragFinish(hdrop)
                if paths:
                    # 绝不在 WNDPROC 内直接调用 widget.after，避免与 Tk mainloop 的 GIL 状态冲突
                    self._queue.put(paths)
                return 0
            rec = self._hooks.get(h)
            old_proc = rec[0] if rec else 0
            if msg == WM_DESTROY:
                self._unhook_hwnd(h)
            if old_proc:
                return user32.CallWindowProcW(old_proc, h, msg, wp, lp)
            return 0

        new_proc = WNDPROC(_wndproc)
        old_proc = _SetWindowLongPtr(hwnd, GWLP_WNDPROC, ctypes.cast(new_proc, ctypes.c_void_p).value)
        self._hooks[hwnd] = (old_proc, new_proc)

    def _unhook_hwnd(self, hwnd):
        rec = self._hooks.pop(hwnd, None)
        if not rec:
            return
        old_proc, _ = rec
        try:
            _SetWindowLongPtr(hwnd, GWLP_WNDPROC, old_proc)
            shell32.DragAcceptFiles(hwnd, False)
        except Exception:
            pass

    def uninstall(self):
        for hwnd in list(self._hooks.keys()):
            self._unhook_hwnd(hwnd)
