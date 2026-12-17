"""控制端：局域网发现/查找、连接认证、远程画面窗口、声音播放与拖拽文件传输"""
import io
import json
import logging
import os
import select
import socket
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from audio import AudioPlayer
from filetransfer import FileTransferManager, default_save_dir
from keyhook import LowLevelKeyHook
from protocol import (Conn, HOSTNAME, MAGIC, MSG_AUDIO, MSG_FILE, MSG_FRAME, MSG_JSON,
                      TCP_PORT, UDP_PORT, bind_unicast_if, code_tag, connect_lan,
                      format_size, lan_interfaces, local_ipv4s, make_mac,
                      unpack_audio, unpack_file_chunk, unpack_frame)
from windnd import DropHook

log = logging.getLogger("client")


class ConnectError(Exception):
    pass


# ---------------- 局域网广播工具 ----------------
def _make_broadcast_sockets():
    socks = []
    for iface in lan_interfaces():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            bind_unicast_if(s, iface["if_index"])
            s.bind((iface["ip"], 0))
            s.setblocking(False)
            targets = list(dict.fromkeys(["255.255.255.255", iface["bcast"]]))
            socks.append((s, targets))
        except OSError:
            continue
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("127.0.0.1", 0))
        s.setblocking(False)
        socks.append((s, ["127.0.0.1"]))
    except OSError:
        pass
    return socks


def find_peer(code, extra_ips=(), timeout=3.0):
    """广播（+历史单播）查找持有该控制码的电脑，返回 (ip, port, name) 或 None"""
    payload = json.dumps({"magic": MAGIC, "t": "find", "tag": code_tag(code)}).encode("utf-8")
    socks = _make_broadcast_sockets()
    extra = [ip.split(":")[0].strip() for ip in (extra_ips or ()) if ip and ip.strip()]
    try:
        deadline = time.time() + timeout
        next_send = 0.0
        while time.time() < deadline:
            if time.time() >= next_send:
                for s, targets in socks:
                    for t in list(targets) + extra:
                        try:
                            s.sendto(payload, (t, UDP_PORT))
                        except OSError:
                            pass
                next_send = time.time() + 0.7
            if not socks:
                break
            r, _, _ = select.select([s for s, _ in socks], [], [], 0.2)
            for s in r:
                try:
                    data, addr = s.recvfrom(4096)
                    msg = json.loads(data.decode("utf-8"))
                    if msg.get("magic") == MAGIC and msg.get("t") == "here":
                        return addr[0], int(msg.get("port", TCP_PORT)), msg.get("name", addr[0])
                except Exception:
                    continue
        return None
    finally:
        for s, _ in socks:
            s.close()


def discover_peers(exclude_id=None, extra_ips=(), timeout=1.2):
    """扫描局域网内（+历史跨网段 IP）打开了本软件并允许被控的在线设备"""
    payload = json.dumps({"magic": MAGIC, "t": "discover"}).encode("utf-8")
    socks = _make_broadcast_sockets()
    extra = [ip.split(":")[0].strip() for ip in (extra_ips or ()) if ip and ip.strip()]
    found = {}  # key = id or (ip, port)
    try:
        deadline = time.time() + timeout
        next_send = 0.0
        while time.time() < deadline:
            if time.time() >= next_send:
                for s, targets in socks:
                    for t in list(targets) + extra:
                        try:
                            s.sendto(payload, (t, UDP_PORT))
                        except OSError:
                            pass
                next_send = time.time() + 0.55
            if not socks:
                break
            r, _, _ = select.select([s for s, _ in socks], [], [], 0.15)
            for s in r:
                try:
                    data, addr = s.recvfrom(4096)
                    msg = json.loads(data.decode("utf-8"))
                    if msg.get("magic") != MAGIC or msg.get("t") != "peer":
                        continue
                    pid = msg.get("id")
                    if exclude_id and pid == exclude_id:
                        continue
                    ip = addr[0]
                    port = int(msg.get("port", TCP_PORT))
                    name = msg.get("name", ip)
                    key = pid or (ip, port)
                    # 如果同一设备从 127.0.0.1 和真实 LAN IP 都回复了，优先保留非 127.0.0.1
                    if key not in found or found[key]["ip"].startswith("127."):
                        found[key] = {"ip": ip, "port": port, "name": name, "id": pid}
                except Exception:
                    continue
        return sorted(found.values(), key=lambda x: (x["name"].lower(), x["ip"]))
    finally:
        for s, _ in socks:
            s.close()


def client_connect(host, port, code, timeout=6):
    try:
        sock = connect_lan(host, port, timeout=timeout)
    except OSError as e:
        raise ConnectError("无法连接 %s:%s（%s）" % (host, port, e))
    conn = Conn(sock)
    try:
        _, m = conn.recv()
        if m.get("t") == "err":
            raise ConnectError(m.get("msg", "连接被拒绝"))
        if m.get("t") != "challenge":
            raise ConnectError("对方不是本软件或版本不兼容")
        conn.send_json({"t": "auth", "mac": make_mac(code, m["nonce"]), "name": HOSTNAME})
        _, m = conn.recv()
        if m.get("t") != "ok":
            raise ConnectError(m.get("msg", "认证失败"))
        sock.settimeout(None)
        return conn, m
    except ConnectError:
        conn.close()
        raise
    except Exception as e:
        conn.close()
        raise ConnectError("连接失败：%s" % e)


# ---------------- 远程画面窗口 ----------------
QUALITY_PRESETS = {
    "高清(文字清晰)": {"scale": 1.0, "quality": 80, "sub": 0},
    "标准": {"scale": 1.0, "quality": 65, "sub": 2},
    "流畅": {"scale": 0.75, "quality": 55, "sub": 2},
    "极速(低带宽)": {"scale": 0.5, "quality": 45, "sub": 2},
}

_MOD_VK = {"Shift_L": 0xA0, "Shift_R": 0xA1, "Control_L": 0xA2, "Control_R": 0xA3,
           "Alt_L": 0xA4, "Alt_R": 0xA5, "Win_L": 0x5B, "Win_R": 0x5C, "App": 0x5D}


class ViewerWindow:
    def __init__(self, root, conn: Conn, info, host, on_closed=None):
        self.root = root
        self.conn = conn
        self.info = info
        self.host = host
        self.on_closed = on_closed
        self.running = True
        self.close_reason = None

        self.lock = threading.Lock()
        self.frame = None
        self.ready = None
        self.canvas_size = (1280, 720)
        self.geom = None
        self.photo = None
        self.pending_move = None
        self.pressed_keys = set()
        self.pressed_btns = set()
        self.frames = 0
        self.bytes = 0
        self.last_stat = time.time()
        self.fullscreen = False
        self._rescale_job = None
        self._ft_dirty = False
        self._ft_visible = False
        self._coop_visible = False
        self.coop_mode = False
        self.last_norm_pos = (0.5, 0.5)
        self._coop_target_pos = None
        self._drop_hook = None
        self._key_hook = None
        self.grab_keys = True

        # 本机连本机时默认静音防止啸叫，连接远程电脑时默认开启声音
        is_self = host in ("127.0.0.1", "localhost") or host in local_ipv4s()
        self.audio_on = not is_self
        self.audio_player = AudioPlayer()
        self.audio_player.set_muted(not self.audio_on)
        self.audio_player.start()
        if not self.audio_on:
            self._send({"t": "audio", "on": 0})

        self.ft = FileTransferManager(
            conn, save_dir=default_save_dir(),
            on_update=self._mark_ft_dirty
        )

        name = info.get("name", host)
        self.top = tk.Toplevel(root)
        self.top.title("IAT互联 - %s (%s)  [可直接拖拽文件到窗口传输]" % (name, host))
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.top.configure(bg="black")

        self._build_toolbar()
        self.canvas = tk.Canvas(self.top, bg="black", highlightthickness=0, takefocus=1, cursor="arrow")
        self.canvas.pack(fill="both", expand=True)
        self.img_item = self.canvas.create_image(0, 0, anchor="nw")
        self.canvas.create_text(20, 20, anchor="nw", fill="#888",
                                text="正在接收画面...（提示：直接将文件或文件夹拖到此窗口即可传输）",
                                tags="hint")
        self._build_coop_bar()
        self._build_file_panel()

        # 初始窗口大小：按远端分辨率适配本机屏幕 85%
        mons = info.get("monitors") or [{"w": 1920, "h": 1080}]
        rw, rh = mons[0]["w"], mons[0]["h"]
        sw, sh = self.top.winfo_screenwidth(), self.top.winfo_screenheight()
        s = min(sw * 0.85 / rw, (sh * 0.85 - 40) / rh, 1.0)
        self.top.geometry("%dx%d+%d+%d" % (int(rw * s), int(rh * s) + 36,
                                           int((sw - rw * s) / 2), int((sh - rh * s) / 2.5)))
        self._bind_input()

        # 安装 Windows 原生拖拽文件钩子（同时挂接顶层窗口与画布，确保拖到画面任意处均生效）
        try:
            self._drop_hook = DropHook(self.top, self._on_drop_files, extra_widgets=[self.canvas])
        except Exception as e:
            log.warning("拖拽初始化失败: %s", e)

        # 安装底层键盘钩子：远程窗口在前台时独占 Win+E / Alt+Tab 等系统快捷键
        try:
            self._key_hook = LowLevelKeyHook(self.top, self._on_hook_key)
            if not self._key_hook.start():
                self.grab_keys = False
                self._sync_grab_btn()
        except Exception as e:
            log.warning("键盘钩子初始化失败: %s", e)
            self._key_hook = None
            self.grab_keys = False
            self._sync_grab_btn()

        threading.Thread(target=self._recv_loop, daemon=True).start()
        self.top.after(10, self._tick)
        self.canvas.focus_set()

    # ---------- UI ----------
    def _build_toolbar(self):
        bar = tk.Frame(self.top, bg="#2b2b2b")
        bar.pack(fill="x", side="top")
        self.bar = bar
        st = {"bg": "#3c3f41", "fg": "white", "activebackground": "#4e5254", "activeforeground": "white",
              "relief": "flat", "padx": 8, "pady": 2, "takefocus": 0, "bd": 0}

        tk.Label(bar, text="画质", bg="#2b2b2b", fg="#ccc").pack(side="left", padx=(8, 2))
        self.quality_var = tk.StringVar(value="标准")
        cb = ttk.Combobox(bar, textvariable=self.quality_var, values=list(QUALITY_PRESETS),
                          state="readonly", width=13, takefocus=0)
        cb.pack(side="left", padx=2, pady=3)
        cb.bind("<<ComboboxSelected>>", self._on_quality)

        mons = self.info.get("monitors") or []
        if len(mons) > 1:
            tk.Label(bar, text="显示器", bg="#2b2b2b", fg="#ccc").pack(side="left", padx=(10, 2))
            vals = ["%d: %dx%d" % (i + 1, m["w"], m["h"]) for i, m in enumerate(mons)]
            self.mon_var = tk.StringVar(value=vals[0])
            mcb = ttk.Combobox(bar, textvariable=self.mon_var, values=vals, state="readonly",
                               width=14, takefocus=0)
            mcb.pack(side="left", padx=2)
            mcb.bind("<<ComboboxSelected>>", self._on_monitor)

        tk.Button(bar, text="Win键", command=lambda: self._combo([0x5B]), **st).pack(side="left", padx=(10, 2))
        tk.Button(bar, text="Alt+Tab", command=lambda: self._combo([0x12, 0x09]), **st).pack(side="left", padx=2)
        tk.Button(bar, text="任务管理器", command=lambda: self._combo([0x11, 0x10, 0x1B]), **st).pack(side="left", padx=2)
        tk.Button(bar, text="Win+D", command=lambda: self._combo([0x5B, 0x44]), **st).pack(side="left", padx=2)
        tk.Button(bar, text="剪贴板", command=self._send_clip, **st).pack(side="left", padx=2)

        self.audio_btn = tk.Button(
            bar, text="声音: 开" if self.audio_on else "声音: 关",
            command=self._toggle_audio,
            **dict(st, bg="#2e7d32" if self.audio_on else "#555555")
        )
        self.audio_btn.pack(side="left", padx=(8, 2))

        self.grab_btn = tk.Button(
            bar, text="独占快捷键: 开",
            command=self._toggle_grab_keys,
            **dict(st, bg="#2e7d32")
        )
        self.grab_btn.pack(side="left", padx=2)

        self.coop_btn = tk.Button(
            bar, text="协同不抢鼠标: 关",
            command=self._toggle_coop,
            **dict(st, bg="#555555")
        )
        self.coop_btn.pack(side="left", padx=2)

        self.ft_btn = tk.Button(bar, text="传文件", command=self._toggle_file_panel,
                                **dict(st, bg="#2962ff", activebackground="#448aff"))
        self.ft_btn.pack(side="left", padx=2)

        tk.Button(bar, text="断开", command=self.close,
                  **dict(st, bg="#c0392b", activebackground="#e74c3c")).pack(side="right", padx=6)
        tk.Button(bar, text="全屏", command=self.toggle_fullscreen, **st).pack(side="right", padx=2)
        self.stat_var = tk.StringVar(value="")
        tk.Label(bar, textvariable=self.stat_var, bg="#2b2b2b", fg="#8fbc8f").pack(side="right", padx=8)

    def _build_coop_bar(self):
        self.coop_bar = tk.Frame(self.top, bg="#1f3a52")
        tk.Label(self.coop_bar, text="协同发送(不抢焦点):", bg="#1f3a52", fg="#e6f2ff",
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=(8, 4), pady=5)
        self.coop_entry = tk.Entry(self.coop_bar, font=("Microsoft YaHei UI", 10), bg="#2b2d31",
                                   fg="white", insertbackground="white", relief="flat")
        self.coop_entry.pack(side="left", fill="x", expand=True, padx=4, pady=5, ipady=3)
        self.coop_entry.bind("<Return>", lambda e: self._send_coop_msg())
        self.coop_entry.bind("<FocusIn>", self._on_coop_entry_focus_in)
        self.coop_entry.bind("<FocusOut>", self._on_coop_entry_focus_out)

        self.coop_enter_var = tk.BooleanVar(value=True)
        tk.Checkbutton(self.coop_bar, text="自动回车", variable=self.coop_enter_var,
                       bg="#1f3a52", fg="#e6f2ff", selectcolor="#2b2d31",
                       activebackground="#1f3a52", activeforeground="#e6f2ff",
                       takefocus=0, font=("Microsoft YaHei UI", 9)).pack(side="left", padx=4)
        tk.Button(self.coop_bar, text="发送到光标处", command=self._send_coop_msg,
                  bg="#3d8bfd", fg="white", activebackground="#5aa0ff", activeforeground="white",
                  relief="flat", bd=0, padx=10, pady=3, takefocus=0,
                  font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=(2, 8), pady=5)

    def _on_coop_entry_focus_in(self, _=None):
        if self._key_hook:
            self._key_hook.enabled = False

    def _on_coop_entry_focus_out(self, _=None):
        if self._key_hook and self.grab_keys:
            self._key_hook.enabled = True

    def _toggle_coop(self):
        self.coop_mode = not self.coop_mode
        self._send({"t": "coop", "on": 1 if self.coop_mode else 0})
        self.coop_btn.configure(
            text="协同不抢鼠标: 开" if self.coop_mode else "协同不抢鼠标: 关",
            bg="#0288d1" if self.coop_mode else "#555555"
        )
        if self.coop_mode:
            if not self._coop_visible:
                self.coop_bar.pack(fill="x", side="bottom")
                self._coop_visible = True
            self.stat_var.set("已开启纯后台协同：全程不碰对方物理鼠标与主屏焦点")
        else:
            if self._coop_visible:
                self.coop_bar.pack_forget()
                self._coop_visible = False
            self.canvas.focus_set()

    def _send_coop_msg(self):
        text = self.coop_entry.get()
        if not text:
            return
        tx, ty = self._coop_target_pos or self.last_norm_pos
        self.coop_entry.delete(0, "end")
        self._send({
            "t": "c_send",
            "text": text,
            "enter": 1 if self.coop_enter_var.get() else 0,
            "x": tx,
            "y": ty,
        })
        self.stat_var.set("已协同发送文本到目标输入框")

    def _build_file_panel(self):
        self.ft_panel = tk.Frame(self.top, bg="#232528", height=180)
        hdr = tk.Frame(self.ft_panel, bg="#2b2d31")
        hdr.pack(fill="x")
        tk.Label(hdr, text="文件传输列表（直接将本地文件/文件夹拖到窗口上即可发送）",
                 bg="#2b2d31", fg="#e6e6e6", font=("Microsoft YaHei UI", 9)).pack(side="left", padx=8, pady=4)
        bs = {"bg": "#3c3f41", "fg": "white", "relief": "flat", "bd": 0, "padx": 8, "pady": 2,
              "takefocus": 0, "font": ("Microsoft YaHei UI", 8)}
        tk.Button(hdr, text="隐藏", command=self._hide_file_panel, **bs).pack(side="right", padx=6, pady=3)
        tk.Button(hdr, text="取消选中", command=self._cancel_selected_ft, **bs).pack(side="right", padx=2, pady=3)
        tk.Button(hdr, text="选择文件发送", command=self._pick_files,
                  **dict(bs, bg="#3d8bfd")).pack(side="right", padx=2, pady=3)

        self.ft_pbar = ttk.Progressbar(self.ft_panel, mode="determinate", maximum=100)
        self.ft_pbar.pack(fill="x", padx=8, pady=(4, 2))

        cols = ("dir", "name", "size", "prog", "status")
        body = tk.Frame(self.ft_panel, bg="#232528")
        body.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self.ft_tree = ttk.Treeview(body, columns=cols, show="headings", height=5, selectmode="browse")
        self.ft_tree.heading("dir", text="方向")
        self.ft_tree.heading("name", text="文件名")
        self.ft_tree.heading("size", text="大小")
        self.ft_tree.heading("prog", text="进度 / 速度")
        self.ft_tree.heading("status", text="状态")
        self.ft_tree.column("dir", width=55, anchor="center", stretch=False)
        self.ft_tree.column("name", width=320, anchor="w")
        self.ft_tree.column("size", width=90, anchor="e", stretch=False)
        self.ft_tree.column("prog", width=150, anchor="center", stretch=False)
        self.ft_tree.column("status", width=110, anchor="center", stretch=False)
        sb = ttk.Scrollbar(body, orient="vertical", command=self.ft_tree.yview)
        self.ft_tree.configure(yscrollcommand=sb.set)
        self.ft_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def _show_file_panel(self):
        if not self._ft_visible:
            self.ft_panel.pack(fill="x", side="bottom")
            self._ft_visible = True

    def _hide_file_panel(self):
        if self._ft_visible:
            self.ft_panel.pack_forget()
            self._ft_visible = False
        self.canvas.focus_set()

    def _toggle_file_panel(self):
        if self._ft_visible:
            self._hide_file_panel()
        else:
            self._show_file_panel()

    def _pick_files(self):
        paths = filedialog.askopenfilenames(title="选择要发送给对方电脑的文件", parent=self.top)
        if paths:
            self._on_drop_files(list(paths))

    def _on_drop_files(self, paths):
        if not self.running:
            return
        added = self.ft.send_paths(paths)
        if added:
            self._show_file_panel()
            self._refresh_ft_ui()

    def _cancel_selected_ft(self):
        sel = self.ft_tree.selection()
        if not sel:
            return
        iid = sel[0]
        if ":" in iid:
            d, tid = iid.split(":", 1)
            self.ft.cancel(d, int(tid))

    def _mark_ft_dirty(self):
        self._ft_dirty = True

    def _refresh_ft_ui(self):
        items = self.ft.snapshot()
        if items and not self._ft_visible:
            # 收到新传输时自动展开面板
            if any(it["status"] in ("等待中", "传输中") for it in items):
                self._show_file_panel()
        total_active = 0
        done_active = 0
        active_count = 0
        for it in items:
            iid = "%s:%d" % (it["dir"], it["id"])
            direction = "发送 ↑" if it["dir"] == "send" else "接收 ↓"
            sz = it["size"]
            dn = it["done"]
            pct = 100.0 if sz == 0 else min(100.0, dn * 100.0 / sz)
            spd = ("%s/s" % format_size(it["speed"])) if it["status"] == "传输中" and it["speed"] > 0 else ""
            prog = ("%5.1f%%  %s" % (pct, spd)).strip()
            vals = (direction, it["name"], format_size(sz), prog, it["status"])
            if self.ft_tree.exists(iid):
                self.ft_tree.item(iid, values=vals)
            else:
                self.ft_tree.insert("", "end", iid=iid, values=vals)
                self.ft_tree.see(iid)
            if it["status"] in ("等待中", "传输中", "等待确认"):
                active_count += 1
                total_active += sz
                done_active += dn
        if active_count > 0:
            self.ft_pbar["value"] = (done_active * 100.0 / total_active) if total_active > 0 else 100.0
            self.ft_btn.configure(text="传文件(%d)" % active_count)
        else:
            self.ft_pbar["value"] = 100.0 if items else 0.0
            self.ft_btn.configure(text="传文件")

    def _sync_grab_btn(self):
        self.grab_btn.configure(
            text="独占快捷键: 开" if self.grab_keys else "独占快捷键: 关",
            bg="#2e7d32" if self.grab_keys else "#555555"
        )

    def _toggle_grab_keys(self):
        if not self._key_hook or not self._key_hook.active:
            return
        self.grab_keys = not self.grab_keys
        self._key_hook.enabled = self.grab_keys
        if not self.grab_keys:
            self._release_all()
        self._sync_grab_btn()
        self.canvas.focus_set()

    def _on_hook_key(self, vk, down):
        if not self.running:
            return
        if down:
            self.pressed_keys.add(vk)
        else:
            self.pressed_keys.discard(vk)
        self._send({"t": "c_key" if self.coop_mode else "key", "vk": vk, "d": 1 if down else 0})

    def _toggle_audio(self):
        self.audio_on = not self.audio_on
        self.audio_player.set_muted(not self.audio_on)
        self._send({"t": "audio", "on": 1 if self.audio_on else 0})
        self.audio_btn.configure(
            text="声音: 开" if self.audio_on else "声音: 关",
            bg="#2e7d32" if self.audio_on else "#555555"
        )
        self.canvas.focus_set()

    def _on_quality(self, _=None):
        p = QUALITY_PRESETS.get(self.quality_var.get())
        if p:
            self._send(dict(t="set", **p))
        self.canvas.focus_set()

    def _on_monitor(self, _=None):
        idx = int(self.mon_var.get().split(":")[0])
        self._send({"t": "set", "monitor": idx})
        self.canvas.focus_set()

    def _combo(self, vks):
        self._send({"t": "combo", "vks": vks})
        self.canvas.focus_set()

    def _send_clip(self):
        try:
            text = self.top.clipboard_get()
        except tk.TclError:
            text = ""
        if text:
            self._send({"t": "clip", "text": text[:1_000_000]})
            self.stat_var.set("已发送剪贴板，在对方电脑按 Ctrl+V 粘贴")
        self.canvas.focus_set()

    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        self.top.attributes("-fullscreen", self.fullscreen)
        self.canvas.focus_set()

    # ---------- 网络 ----------
    def _send(self, obj):
        if not self.running:
            return
        try:
            self.conn.send_json(obj)
        except Exception as e:
            self._remote_closed("连接已断开：%s" % e)

    def _remote_closed(self, reason):
        if self.running and self.close_reason is None:
            self.close_reason = reason

    def _recv_loop(self):
        try:
            while self.running:
                typ, data = self.conn.recv()
                if typ == MSG_FRAME:
                    self.bytes += len(data)
                    fw, fh, rects = unpack_frame(data)
                    with self.lock:
                        if self.frame is None or self.frame.size != (fw, fh):
                            self.frame = Image.new("RGB", (fw, fh))
                        for x, y, w, h, jpg in rects:
                            self.frame.paste(Image.open(io.BytesIO(jpg)), (x, y))
                        self._prepare_display()
                    self.frames += 1
                    self.conn.send_json({"t": "ack"})
                elif typ == MSG_AUDIO:
                    rate, ch, pcm = unpack_audio(data)
                    self.audio_player.feed(rate, ch, pcm)
                elif typ == MSG_FILE:
                    tid, chunk = unpack_file_chunk(data)
                    self.ft.on_chunk(tid, chunk)
                elif typ == MSG_JSON:
                    if self.ft.on_json(data):
                        continue
                    if data.get("t") in ("bye", "err"):
                        self._remote_closed(data.get("msg") or "对方已断开连接")
                        break
        except Exception as e:
            self._remote_closed("连接已断开：%s" % e)

    def _prepare_display(self):
        if self.frame is None:
            return
        fw, fh = self.frame.size
        cw, ch = self.canvas_size
        s = min(cw / fw, ch / fh)
        dw, dh = max(1, int(fw * s)), max(1, int(fh * s))
        if (dw, dh) == (fw, fh):
            disp = self.frame.copy()
        else:
            disp = self.frame.resize((dw, dh), Image.BILINEAR)
        self.ready = (disp, (cw - dw) // 2, (ch - dh) // 2, dw, dh)

    # ---------- 主线程刷新 ----------
    def _tick(self):
        if not self.running:
            return
        if self.close_reason:
            reason = self.close_reason
            self.close(send_bye=False)
            messagebox.showinfo("远程控制", reason, parent=self.root)
            return
        r = self.ready
        if r is not None:
            self.ready = None
            img, ox, oy, dw, dh = r
            self.photo = ImageTk.PhotoImage(img)
            self.canvas.itemconfigure(self.img_item, image=self.photo)
            self.canvas.coords(self.img_item, ox, oy)
            self.canvas.delete("hint")
            self.geom = (ox, oy, dw, dh)
        if self.pending_move is not None:
            x, y = self.pending_move
            self.pending_move = None
            self.last_norm_pos = (x, y)
            self._send({"t": "c_mm" if self.coop_mode else "mm", "x": x, "y": y})
        if self._drop_hook:
            self._drop_hook.poll()
        if self._ft_dirty:
            self._ft_dirty = False
            self._refresh_ft_ui()
        now = time.time()
        if now - self.last_stat >= 1.0:
            el = now - self.last_stat
            self.stat_var.set("%d fps  %.0f KB/s" % (self.frames / el, self.bytes / el / 1024))
            self.frames = 0
            self.bytes = 0
            self.last_stat = now
        self.top.after(10, self._tick)

    def _on_configure(self, e):
        if e.widget is not self.canvas:
            return
        self.canvas_size = (max(1, e.width), max(1, e.height))
        if self._rescale_job:
            self.top.after_cancel(self._rescale_job)
        self._rescale_job = self.top.after(60, self._rescale)

    def _rescale(self):
        self._rescale_job = None
        with self.lock:
            self._prepare_display()

    # ---------- 输入 ----------
    def _bind_input(self):
        c = self.canvas
        c.bind("<Configure>", self._on_configure)
        c.bind("<Motion>", self._on_motion)
        c.bind("<ButtonPress>", self._on_press)
        c.bind("<ButtonRelease>", self._on_release)
        c.bind("<MouseWheel>", self._on_wheel)
        c.bind("<Shift-MouseWheel>", lambda e: self._on_wheel(e, horizontal=True))
        c.bind("<KeyPress>", self._on_key_down)
        c.bind("<KeyRelease>", self._on_key_up)
        c.bind("<FocusOut>", self._release_all)
        c.bind("<Enter>", lambda e: None if (self.coop_mode and self.top.focus_get() is self.coop_entry) else c.focus_set())

    def _norm(self, ex, ey):
        if not self.geom:
            return None
        ox, oy, dw, dh = self.geom
        nx = (ex - ox) / max(1, dw - 1)
        ny = (ey - oy) / max(1, dh - 1)
        return min(max(nx, 0.0), 1.0), min(max(ny, 0.0), 1.0)

    def _on_motion(self, e):
        p = self._norm(e.x, e.y)
        if p:
            self.pending_move = p

    def _on_press(self, e):
        self.canvas.focus_set()
        p = self._norm(e.x, e.y)
        if not p:
            return "break"
        self.pending_move = None
        self.last_norm_pos = p
        if self.coop_mode:
            self._coop_target_pos = p
        self.pressed_btns.add(e.num)
        self._send({"t": "c_mb" if self.coop_mode else "mb", "b": e.num, "d": 1, "x": p[0], "y": p[1]})
        return "break"

    def _on_release(self, e):
        p = self._norm(e.x, e.y)
        if not p:
            return "break"
        self.pending_move = None
        self.last_norm_pos = p
        if self.coop_mode:
            self._coop_target_pos = p
        self.pressed_btns.discard(e.num)
        self._send({"t": "c_mb" if self.coop_mode else "mb", "b": e.num, "d": 0, "x": p[0], "y": p[1]})
        return "break"

    def _on_wheel(self, e, horizontal=False):
        p = self._norm(e.x, e.y) or self.last_norm_pos
        if self.coop_mode:
            self._send({"t": "c_wh", "d": e.delta, "h": 1 if horizontal else 0, "x": p[0], "y": p[1]})
        else:
            self._send({"t": "wh", "d": e.delta, "h": 1 if horizontal else 0})
        return "break"

    @staticmethod
    def _vk(e):
        return _MOD_VK.get(e.keysym, e.keycode)

    def _on_key_down(self, e):
        if self._key_hook and self._key_hook.active and self._key_hook.enabled:
            return "break"
        vk = self._vk(e)
        if vk:
            self.pressed_keys.add(vk)
            self._send({"t": "c_key" if self.coop_mode else "key", "vk": vk, "d": 1})
        return "break"

    def _on_key_up(self, e):
        if self._key_hook and self._key_hook.active and self._key_hook.enabled:
            return "break"
        vk = self._vk(e)
        if vk:
            self.pressed_keys.discard(vk)
            self._send({"t": "c_key" if self.coop_mode else "key", "vk": vk, "d": 0})
        return "break"

    def _release_all(self, _=None):
        for vk in list(self.pressed_keys):
            self._send({"t": "key", "vk": vk, "d": 0})
        self.pressed_keys.clear()
        for b in list(self.pressed_btns):
            self._send({"t": "mb", "b": b, "d": 0})
        self.pressed_btns.clear()

    # ---------- 关闭 ----------
    def close(self, send_bye=True):
        if not self.running:
            return
        if send_bye:
            self._release_all()
            try:
                self.conn.send_json({"t": "bye"})
            except Exception:
                pass
        self.running = False
        if self._key_hook:
            self._key_hook.stop()
            self._key_hook = None
        if self._drop_hook:
            self._drop_hook.uninstall()
            self._drop_hook = None
        self.audio_player.stop()
        self.ft.stop()
        self.conn.close()
        try:
            self.top.destroy()
        except tk.TclError:
            pass
        if self.on_closed:
            self.on_closed(self)
