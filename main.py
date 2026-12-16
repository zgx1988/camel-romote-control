"""局域网远程控制 - 主程序
双方打开软件，输入对方控制码即可直接控制对方电脑（被控方自动授权）。
支持局域网在线设备列表、拖拽文件传输、远程声音传输。
"""
import ctypes
import json
import logging
import os
import queue
import secrets
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

APP_NAME = "局域网远程控制"
CONF_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "LanRemote")
CONF_FILE = os.path.join(CONF_DIR, "config.json")
os.makedirs(CONF_DIR, exist_ok=True)

logging.basicConfig(filename=os.path.join(CONF_DIR, "lanremote.log"), level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s", encoding="utf-8")

# 高 DPI 感知：保证截图坐标与鼠标坐标都是物理像素
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

from client import ConnectError, ViewerWindow, client_connect, discover_peers, find_peer  # noqa: E402
from filetransfer import default_save_dir  # noqa: E402
from protocol import TCP_PORT, local_ipv4s  # noqa: E402
from server import RemoteServer  # noqa: E402


def load_conf():
    try:
        with open(CONF_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_conf(conf):
    with open(CONF_FILE, "w", encoding="utf-8") as f:
        json.dump(conf, f, ensure_ascii=False, indent=2)


def new_code():
    return "%06d" % (secrets.randbelow(900000) + 100000)


def fmt_code(code):
    return " ".join(code[i:i + 3] for i in range(0, len(code), 3))


class App:
    BG = "#1e1f22"
    CARD = "#2b2d31"
    FG = "#e6e6e6"
    SUB = "#9aa0a6"
    ACCENT = "#3d8bfd"

    def __init__(self):
        self.conf = load_conf()
        if not self.conf.get("code"):
            self.conf["code"] = new_code()
        self.conf.setdefault("allow", True)
        self.conf.setdefault("history", [])
        save_conf(self.conf)
        self.code = self.conf["code"]
        self.allow = bool(self.conf["allow"])

        self.events = queue.Queue()
        self.viewers = []
        self.controlled_sessions = []
        self.banner = None
        self.connecting = False
        self.scanning = False
        self.peers = []
        self._quitting = False

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.configure(bg=self.BG)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self._init_style()
        self._build_ui()

        self.server = RemoteServer(lambda: self.code, lambda: self.allow,
                                   lambda k, d: self.events.put((k, d)))
        try:
            self.server.start()
            udp_hint = "" if self.server.udp_ok else " (广播不可用)"
            self.port_var.set("服务端口 %d%s  |  本机 IP: %s" % (
                self.server.port, udp_hint, ", ".join(local_ipv4s()) or "未知"))
        except OSError as e:
            messagebox.showerror(APP_NAME, "启动服务失败：%s" % e)
        self.root.after(100, self._poll)
        self.root.after(300, self._auto_scan_loop)

    def _init_style(self):
        st = ttk.Style(self.root)
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure("Treeview", background=self.CARD, fieldbackground=self.CARD,
                     foreground=self.FG, rowheight=24, borderwidth=0,
                     font=("Microsoft YaHei UI", 9))
        st.configure("Treeview.Heading", background="#35373c", foreground="#ffffff",
                     relief="flat", font=("Microsoft YaHei UI", 9, "bold"))
        st.map("Treeview", background=[("selected", "#3d8bfd")], foreground=[("selected", "white")])

    # ---------------- UI ----------------
    def _build_ui(self):
        r = self.root
        pad = {"padx": 18}

        tk.Label(r, text="本机控制码", bg=self.BG, fg=self.SUB, font=("Microsoft YaHei UI", 10)
                 ).pack(anchor="w", pady=(14, 0), **pad)
        card = tk.Frame(r, bg=self.CARD)
        card.pack(fill="x", pady=6, **pad)
        self.code_var = tk.StringVar(value=fmt_code(self.code))
        tk.Label(card, textvariable=self.code_var, bg=self.CARD, fg="#ffffff",
                 font=("Consolas", 30, "bold")).pack(side="left", padx=14, pady=8)
        btns = tk.Frame(card, bg=self.CARD)
        btns.pack(side="right", padx=10)
        bs = {"bg": "#3c3f41", "fg": self.FG, "relief": "flat", "activebackground": "#4e5254",
              "activeforeground": "white", "padx": 8, "bd": 0, "font": ("Microsoft YaHei UI", 9)}
        tk.Button(btns, text="随机更换", command=self.refresh_code, **bs).pack(fill="x", pady=2)
        tk.Button(btns, text="自定义", command=self.custom_code, **bs).pack(fill="x", pady=2)
        tk.Button(btns, text="复制", command=self.copy_code, **bs).pack(fill="x", pady=2)

        self.allow_var = tk.BooleanVar(value=self.allow)
        tk.Checkbutton(r, text="允许被远程控制（对方输入本机控制码即可自动连接）", variable=self.allow_var,
                       command=self._on_allow, bg=self.BG, fg=self.FG, selectcolor=self.CARD,
                       activebackground=self.BG, activeforeground=self.FG,
                       font=("Microsoft YaHei UI", 9)).pack(anchor="w", **pad)
        self.port_var = tk.StringVar(value="")
        tk.Label(r, textvariable=self.port_var, bg=self.BG, fg=self.SUB,
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w", **pad)

        tk.Frame(r, bg="#3a3a3a", height=1).pack(fill="x", pady=10, **pad)

        tk.Label(r, text="控制远程电脑", bg=self.BG, fg=self.SUB, font=("Microsoft YaHei UI", 10)
                 ).pack(anchor="w", **pad)
        row = tk.Frame(r, bg=self.BG)
        row.pack(fill="x", pady=6, **pad)
        self.peer_code = tk.Entry(row, font=("Consolas", 20), width=12, bg=self.CARD, fg="white",
                                  insertbackground="white", relief="flat", justify="center")
        self.peer_code.pack(side="left", ipady=6)
        self.peer_code.insert(0, self.conf.get("last_code", ""))
        self.peer_code.bind("<Return>", lambda e: self.connect())
        self.connect_btn = tk.Button(row, text="连 接", command=self.connect, bg=self.ACCENT, fg="white",
                                     activebackground="#5aa0ff", activeforeground="white", relief="flat",
                                     font=("Microsoft YaHei UI", 12, "bold"), padx=18, bd=0)
        self.connect_btn.pack(side="left", padx=(10, 0), fill="y")

        row2 = tk.Frame(r, bg=self.BG)
        row2.pack(fill="x", **pad)
        tk.Label(row2, text="对方 IP（可选，点击下方在线设备自动填入）:", bg=self.BG, fg=self.SUB,
                 font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.peer_ip = tk.Entry(row2, width=18, bg=self.CARD, fg="white", insertbackground="white",
                                relief="flat")
        self.peer_ip.pack(side="left", padx=6)
        self.peer_ip.insert(0, self.conf.get("last_ip", ""))

        # ---------------- 局域网在线设备列表 ----------------
        tk.Frame(r, bg="#3a3a3a", height=1).pack(fill="x", pady=10, **pad)
        hdr = tk.Frame(r, bg=self.BG)
        hdr.pack(fill="x", **pad)
        self.dev_title = tk.StringVar(value="在线设备 / 历史记录（单击填入，双击直连）")
        tk.Label(hdr, textvariable=self.dev_title, bg=self.BG, fg=self.SUB,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.scan_btn = tk.Button(hdr, text="刷新", command=self.scan_peers, **bs)
        self.scan_btn.pack(side="right")

        box = tk.Frame(r, bg=self.CARD)
        box.pack(fill="x", pady=(6, 0), **pad)
        self.dev_tree = ttk.Treeview(box, columns=("name", "ip", "code", "state"), show="headings",
                                     height=4, selectmode="browse")
        self.dev_tree.heading("name", text="设备名称")
        self.dev_tree.heading("ip", text="IP 地址")
        self.dev_tree.heading("code", text="控制码")
        self.dev_tree.heading("state", text="状态")
        self.dev_tree.column("name", width=135, anchor="w")
        self.dev_tree.column("ip", width=130, anchor="center")
        self.dev_tree.column("code", width=75, anchor="center")
        self.dev_tree.column("state", width=48, anchor="center")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.dev_tree.yview)
        self.dev_tree.configure(yscrollcommand=sb.set)
        self.dev_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.dev_tree.bind("<<TreeviewSelect>>", self._on_select_peer)
        self.dev_tree.bind("<Double-1>", self._on_double_click_peer)
        self._update_peers_ui([])

        self.status_var = tk.StringVar(value="就绪（连接后可直接将文件拖入远程画面传输）")
        self.status_lbl = tk.Label(r, textvariable=self.status_var, bg=self.BG, fg=self.SUB,
                                   font=("Microsoft YaHei UI", 9), wraplength=420, justify="left")
        self.status_lbl.pack(anchor="w", pady=(10, 14), **pad)
        self.peer_code.focus_set()

    def set_status(self, text, color=None):
        self.status_var.set(text)
        self.status_lbl.configure(fg=color or self.SUB)

    # ---------------- 局域网在线设备扫描 ----------------
    def _auto_scan_loop(self):
        self.scan_peers(silent=True)
        self.root.after(6000, self._auto_scan_loop)

    def scan_peers(self, silent=False):
        if self.scanning:
            return
        self.scanning = True
        if not silent:
            self.scan_btn.configure(state="disabled", text="扫描中...")
        exclude_id = getattr(self.server, "instance_id", None)
        threading.Thread(target=self._scan_worker, args=(exclude_id,), daemon=True).start()

    def _known_ips(self):
        ips = [h.get("ip", "") for h in self.conf.get("history", []) if h.get("ip")]
        last_ip = self.conf.get("last_ip", "")
        if last_ip:
            ips.append(last_ip.split(":")[0])
        return list(dict.fromkeys(ips))

    def _save_history(self, name, ip, port, code):
        hist = [h for h in self.conf.get("history", []) if h.get("ip") != ip]
        hist.insert(0, {"name": name or ip, "ip": ip, "port": int(port), "code": code})
        self.conf["history"] = hist[:12]
        self.conf["last_ip"] = ip if int(port) == TCP_PORT else ("%s:%d" % (ip, int(port)))
        self.conf["last_code"] = code
        save_conf(self.conf)

    def _scan_worker(self, exclude_id):
        try:
            peers = discover_peers(exclude_id=exclude_id, extra_ips=self._known_ips(), timeout=1.2)
            self.events.put(("peers", peers))
        except Exception:
            self.events.put(("peers", []))

    def _update_peers_ui(self, peers):
        self.scanning = False
        self.scan_btn.configure(state="normal", text="刷新")
        self.peers = peers
        hist_map = {h["ip"]: h for h in self.conf.get("history", []) if h.get("ip")}
        rows = []
        seen_ips = set()
        for p in peers:
            ip = p["ip"]
            seen_ips.add(ip)
            h = hist_map.get(ip, {})
            rows.append({
                "name": p["name"],
                "ip": ip,
                "port": int(p["port"]),
                "code": h.get("code", ""),
                "state": "在线",
            })
        for h in self.conf.get("history", []):
            ip = h.get("ip")
            if ip and ip not in seen_ips:
                seen_ips.add(ip)
                rows.append({
                    "name": h.get("name", ip),
                    "ip": ip,
                    "port": int(h.get("port", TCP_PORT)),
                    "code": h.get("code", ""),
                    "state": "历史",
                })
        self._dev_rows = rows
        self.dev_title.set("在线设备(%d) / 历史记录（单击填入，双击直连）" % len(peers))
        sel_ip = None
        sel = self.dev_tree.selection()
        if sel:
            vals = self.dev_tree.item(sel[0], "values")
            if vals:
                sel_ip = vals[1]
        for iid in self.dev_tree.get_children():
            self.dev_tree.delete(iid)
        for idx, row in enumerate(rows):
            ip_disp = row["ip"] if row["port"] == TCP_PORT else ("%s:%d" % (row["ip"], row["port"]))
            iid = str(idx)
            self.dev_tree.insert("", "end", iid=iid,
                                 values=(row["name"], ip_disp, row["code"] or "-", row["state"]))
            if sel_ip and ip_disp == sel_ip:
                self.dev_tree.selection_set(iid)

    def _on_select_peer(self, _=None):
        sel = self.dev_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if not (0 <= idx < len(self._dev_rows)):
            return
        row = self._dev_rows[idx]
        target = row["ip"] if row["port"] == TCP_PORT else ("%s:%d" % (row["ip"], row["port"]))
        self.peer_ip.delete(0, "end")
        self.peer_ip.insert(0, target)
        if row["code"]:
            self.peer_code.delete(0, "end")
            self.peer_code.insert(0, row["code"])
            self.set_status("已填入 %s (%s) 及控制码，点连接或双击即可直连" % (row["name"], target), "#8fbc8f")
        else:
            self.set_status("已选择 %s (%s)，请输入对方控制码后点击连接" % (row["name"], target), "#8fbc8f")
            self.peer_code.focus_set()

    def _on_double_click_peer(self, _=None):
        self._on_select_peer()
        if self.peer_code.get().strip():
            self.connect()

    # ---------------- 控制码 ----------------
    def _apply_code(self, code):
        self.code = code
        self.conf["code"] = code
        save_conf(self.conf)
        self.code_var.set(fmt_code(code))

    def refresh_code(self):
        self._apply_code(new_code())

    def custom_code(self):
        s = simpledialog.askstring(APP_NAME, "输入新的控制码（4-12 位数字或字母）:", parent=self.root)
        if s is None:
            return
        s = s.strip().replace(" ", "")
        if not (4 <= len(s) <= 12 and s.isalnum()):
            messagebox.showwarning(APP_NAME, "控制码须为 4-12 位数字或字母")
            return
        self._apply_code(s)

    def copy_code(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.code)
        self.set_status("控制码已复制")

    def _on_allow(self):
        self.allow = bool(self.allow_var.get())
        self.conf["allow"] = self.allow
        save_conf(self.conf)
        if not self.allow:
            self.server.disconnect_all()

    # ---------------- 发起控制 ----------------
    def connect(self):
        if self.connecting:
            return
        code = self.peer_code.get().strip().replace(" ", "")
        if not code:
            self.set_status("请输入对方的控制码", "#f39c12")
            return
        ip = self.peer_ip.get().strip()
        # 记住本次输入的控制码和 IP，下次启动自动填好
        self.conf["last_code"] = code
        if ip:
            self.conf["last_ip"] = ip
        save_conf(self.conf)
        self.connecting = True
        self.connect_btn.configure(state="disabled")
        threading.Thread(target=self._connect_worker, args=(code, ip), daemon=True).start()

    def _connect_worker(self, code, ip):
        post = lambda *a: self.events.put(a)  # noqa: E731
        try:
            if ip:
                host, port = ip, TCP_PORT
                if ":" in ip:
                    host, p = ip.rsplit(":", 1)
                    port = int(p)
                post("status", "正在连接 %s:%d ..." % (host, port))
            else:
                post("status", "正在局域网中查找控制码 %s ..." % code)
                found = find_peer(code, extra_ips=self._known_ips())
                if not found:
                    post("fail", "局域网内未找到该控制码的电脑。\n请确认：对方软件已打开并允许被控制；"
                                 "双方在同一网段；防火墙已放行本软件。也可以点击在线设备或填写对方 IP 直接连接。")
                    return
                host, port, name = found
                post("status", "找到 %s (%s)，正在连接..." % (name, host))
            conn, info = client_connect(host, port, code)
            post("open", (conn, info, host, port, code))
        except ConnectError as e:
            post("fail", str(e))
        except Exception as e:
            logging.exception("连接失败")
            post("fail", "连接失败：%s" % e)

    # ---------------- 事件循环 ----------------
    def _poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind, data = ev[0], ev[1] if len(ev) > 1 else None
                if kind == "status":
                    self.set_status(data)
                elif kind == "fail":
                    self._connect_done()
                    self.set_status(data, "#e74c3c")
                elif kind == "peers":
                    self._update_peers_ui(data)
                elif kind == "open":
                    self._connect_done()
                    conn, info, host, port, code = data
                    self._save_history(info.get("name", host), host, port, code)
                    self._update_peers_ui(self.peers)
                    self.set_status("已连接 %s (%s)" % (info.get("name", host), host), "#2ecc71")
                    self.viewers.append(ViewerWindow(self.root, conn, info, host, self._viewer_closed))
                    # 连接后隐藏主窗口，任务栏仅保留远程控制窗口一个图标
                    self.root.withdraw()
                elif kind == "connected":
                    self.controlled_sessions.append(data)
                    self._update_banner()
                elif kind == "disconnected":
                    if data in self.controlled_sessions:
                        self.controlled_sessions.remove(data)
                    self._update_banner()
                elif kind == "file_update":
                    self._update_banner()
                elif kind == "clipboard":
                    self.root.clipboard_clear()
                    self.root.clipboard_append(data)
                    self.root.update()
        except queue.Empty:
            pass
        self.root.after(50, self._poll)

    def _connect_done(self):
        self.connecting = False
        self.connect_btn.configure(state="normal")

    def _viewer_closed(self, v):
        if v in self.viewers:
            self.viewers.remove(v)
        self.set_status("远程会话已结束")
        if not self.viewers and not self._quitting:
            self.root.deiconify()
            self.root.lift()
            self.peer_code.focus_set()

    # ---------------- 被控提示条 ----------------
    def _open_recv_dir(self):
        d = default_save_dir()
        try:
            os.startfile(d)
        except OSError:
            pass

    def _update_banner(self):
        if not self.controlled_sessions:
            if self.banner:
                self.banner.destroy()
                self.banner = None
            return
        names = "、".join("%s(%s)" % (s.peer_name, s.ip) for s in self.controlled_sessions)
        recv_cnt = sum(len(s.ft.snapshot()) for s in self.controlled_sessions)
        if not self.banner:
            b = tk.Toplevel(self.root)
            b.overrideredirect(True)
            b.attributes("-topmost", True)
            b.configure(bg="#c0392b")
            self.banner_var = tk.StringVar()
            tk.Label(b, textvariable=self.banner_var, bg="#c0392b", fg="white",
                     font=("Microsoft YaHei UI", 10, "bold")).pack(side="left", padx=10, pady=4)
            self.banner_file_btn = tk.Button(
                b, text="接收文件", command=self._open_recv_dir, bg="#f39c12", fg="white",
                relief="flat", bd=0, padx=8
            )
            self.banner_file_btn.pack(side="left", padx=(0, 6), pady=4)
            tk.Button(b, text="断开", command=self.server.disconnect_all, bg="white", fg="#c0392b",
                      relief="flat", bd=0, padx=10).pack(side="left", padx=(0, 6), pady=4)
            self.banner = b
        self.banner_var.set("● 本机正在被 %s 远程控制" % names)
        self.banner_file_btn.configure(text=("接收文件(%d)" % recv_cnt) if recv_cnt else "接收文件")
        self.banner.update_idletasks()
        w = self.banner.winfo_reqwidth()
        sw = self.banner.winfo_screenwidth()
        self.banner.geometry("+%d+0" % ((sw - w) // 2))

    def quit(self):
        self._quitting = True
        for v in list(self.viewers):
            v.close()
        self.server.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    App().run()


if __name__ == "__main__":
    main()
