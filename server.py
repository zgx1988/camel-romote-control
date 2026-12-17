"""被控端：局域网发现应答 + TCP 认证 + 屏幕推流 + 音频推流 + 文件传输 + 输入注入"""
import io
import json
import logging
import os
import secrets
import socket
import threading
import time

import numpy as np
from PIL import Image

import winput
from audio import AudioSender
from filetransfer import FileTransferManager, default_save_dir
from overlay import VirtualCursor
from protocol import (Conn, HOSTNAME, MAGIC, MSG_AUDIO, MSG_FILE, MSG_FRAME, MSG_JSON,
                      TCP_PORT, UDP_PORT, bind_unicast_if, code_tag, lan_interfaces,
                      make_mac, pack_audio, pack_frame, unpack_file_chunk)

log = logging.getLogger("server")

MAX_FPS = 30
BAND = 64


def diff_rects(prev: np.ndarray, cur: np.ndarray, band=BAND):
    """找出变化区域，按水平条带返回若干矩形 (x0, y0, x1, y1)"""
    diff = np.any(prev != cur, axis=2)
    rows = diff.any(axis=1)
    if not rows.any():
        return []
    h, w = diff.shape
    rects = []
    for y0 in range(0, h, band):
        y1 = min(h, y0 + band)
        rb = rows[y0:y1]
        if not rb.any():
            continue
        xs = np.flatnonzero(diff[y0:y1].any(axis=0))
        ys = np.flatnonzero(rb)
        rects.append([int(xs[0]), y0 + int(ys[0]), int(xs[-1]) + 1, y0 + int(ys[-1]) + 1])
    merged = []
    for r in rects:
        if merged:
            m = merged[-1]
            if r[1] - m[3] < band:
                u = [min(m[0], r[0]), m[1], max(m[2], r[2]), r[3]]
                area_u = (u[2] - u[0]) * (u[3] - u[1])
                area_s = (m[2] - m[0]) * (m[3] - m[1]) + (r[2] - r[0]) * (r[3] - r[1])
                if area_u <= area_s * 1.4 + 4096:
                    merged[-1] = u
                    continue
        merged.append(r)
    return merged


class Session:
    def __init__(self, server, conn: Conn, ip, peer_name):
        self.server = server
        self.conn = conn
        self.ip = ip
        self.peer_name = peer_name or ip
        self.running = True
        self.sem = threading.Semaphore(2)
        self.monitor = 1
        self.quality = 65
        self.subsampling = 2
        self.scale = 1.0
        self.force_full = True
        self.mon_rect = (0, 0, 1920, 1080)
        self.vcursor = VirtualCursor()
        self._coop_saved = None
        self._coop_pos = None
        self.audio = AudioSender(self._send_audio)
        self.ft = FileTransferManager(
            conn, save_dir=default_save_dir(),
            on_update=lambda: self.server.emit("file_update", self)
        )

    def _send_audio(self, rate: int, ch: int, pcm: bytes):
        if self.running:
            self.conn.send(MSG_AUDIO, pack_audio(rate, ch, pcm))

    # ---------- 生命周期 ----------
    def run(self):
        threading.Thread(target=self._capture_loop, daemon=True).start()
        self.audio.start()
        try:
            while self.running:
                typ, msg = self.conn.recv()
                if typ == MSG_JSON:
                    self._on_msg(msg)
                elif typ == MSG_FILE:
                    tid, chunk = unpack_file_chunk(msg)
                    self.ft.on_chunk(tid, chunk)
        except Exception as e:
            if self.running:
                log.info("会话结束 %s: %s", self.ip, e)
        finally:
            self.stop()

    def stop(self):
        if not self.running:
            return
        self.running = False
        self.vcursor.stop()
        self.audio.stop()
        self.ft.stop()
        try:
            self.conn.send_json({"t": "bye"})
        except Exception:
            pass
        self.conn.close()

    # ---------- 控制消息 ----------
    def _abs(self, nx, ny):
        l, t, w, h = self.mon_rect
        nx = min(max(float(nx), 0.0), 1.0)
        ny = min(max(float(ny), 0.0), 1.0)
        return l + nx * (w - 1), t + ny * (h - 1)

    def _on_msg(self, m):
        if self.ft.on_json(m):
            return
        t = m.get("t")
        if t == "ack":
            self.sem.release()
        elif t == "mm":
            winput.move_abs(*self._abs(m["x"], m["y"]))
        elif t == "mb":
            if "x" in m:
                winput.move_abs(*self._abs(m["x"], m["y"]))
            winput.mouse_button(int(m["b"]), bool(m["d"]))
        elif t == "wh":
            winput.wheel(int(m["d"]), bool(m.get("h")))
        elif t == "key":
            winput.key(int(m["vk"]), bool(m["d"]))
        elif t == "combo":
            winput.key_combo([int(v) for v in m["vks"]])
        elif t == "audio":
            self.audio.set_enabled(bool(m.get("on", True)))
        elif t == "set":
            if "quality" in m:
                self.quality = min(max(int(m["quality"]), 10), 95)
            if "scale" in m:
                self.scale = min(max(float(m["scale"]), 0.25), 1.0)
            if "sub" in m:
                self.subsampling = 0 if int(m["sub"]) == 0 else 2
            if "monitor" in m:
                self.monitor = int(m["monitor"])
            self.force_full = True
        elif t == "full":
            self.force_full = True
        elif t == "clip":
            self.server.emit("clipboard", str(m.get("text", "")))
        elif t == "coop":
            if not m.get("on"):
                self.vcursor.hide()
                self._coop_saved = None
        elif t == "c_mm":
            ax, ay = self._abs(m["x"], m["y"])
            self._coop_pos = (ax, ay)
            self.vcursor.move(int(round(ax)), int(round(ay)))
        elif t == "c_mb":
            ax, ay = self._abs(m["x"], m["y"]) if "x" in m else (self._coop_pos or self._abs(0.5, 0.5))
            self._coop_pos = (ax, ay)
            self.vcursor.move(int(round(ax)), int(round(ay)))
            btn, down = int(m["b"]), bool(m["d"])
            if down:
                if self._coop_saved is None:
                    self._coop_saved = (winput.get_cursor_pos(), winput.get_foreground())
                winput.move_abs(ax, ay)
                winput.mouse_button(btn, True)
            else:
                winput.move_abs(ax, ay)
                winput.mouse_button(btn, False)
                if self._coop_saved is not None:
                    pos, fg = self._coop_saved
                    self._coop_saved = None
                    if pos:
                        winput.move_abs(*pos)
                    if fg:
                        winput.set_foreground(fg)
        elif t == "c_wh":
            pos = winput.get_cursor_pos()
            ax, ay = self._abs(m["x"], m["y"]) if "x" in m else (self._coop_pos or self._abs(0.5, 0.5))
            winput.move_abs(ax, ay)
            winput.wheel(int(m["d"]), bool(m.get("h")))
            if pos:
                winput.move_abs(*pos)
        elif t == "c_send":
            text = str(m.get("text", ""))
            if not text:
                return
            pos = winput.get_cursor_pos()
            fg = winput.get_foreground()
            ax, ay = self._abs(m["x"], m["y"]) if "x" in m else (self._coop_pos or self._abs(0.5, 0.5))
            self._coop_pos = (ax, ay)
            self.vcursor.move(int(round(ax)), int(round(ay)))
            if winput.set_clipboard_text(text):
                winput.move_abs(ax, ay)
                winput.mouse_button(1, True)
                winput.mouse_button(1, False)
                time.sleep(0.025)
                winput.key_combo([0x11, 0x56])  # Ctrl+V
                if m.get("enter", True):
                    time.sleep(0.02)
                    winput.key_combo([0x0D])    # Enter
                time.sleep(0.025)
            if pos:
                winput.move_abs(*pos)
            if fg:
                winput.set_foreground(fg)
        elif t == "bye":
            self.running = False
            self.conn.close()

    # ---------- 屏幕采集推流 ----------
    def _capture_loop(self):
        import mss
        prev = None
        try:
            sct = mss.mss()
        except Exception as e:
            log.exception("mss 初始化失败: %s", e)
            self.stop()
            return
        with sct:
            while self.running:
                if not self.sem.acquire(timeout=0.5):
                    continue
                t0 = time.perf_counter()
                sent = False
                try:
                    mons = sct.monitors
                    idx = self.monitor if 1 <= self.monitor < len(mons) else 1
                    mon = mons[idx]
                    self.mon_rect = (mon["left"], mon["top"], mon["width"], mon["height"])
                    shot = sct.grab(mon)
                    img = Image.frombuffer("RGB", shot.size, shot.bgra, "raw", "BGRX", 0, 1)
                    if self.scale < 0.999:
                        nw = max(16, int(img.width * self.scale))
                        nh = max(16, int(img.height * self.scale))
                        img = img.resize((nw, nh), Image.BILINEAR)
                    arr = np.asarray(img)
                    fw, fh = img.size
                    if self.force_full or prev is None or prev.shape != arr.shape:
                        self.force_full = False
                        rects = [(0, 0, fw, fh)]
                    else:
                        rects = [(r[0], r[1], r[2] - r[0], r[3] - r[1]) for r in diff_rects(prev, arr)]
                    prev = arr
                    if rects:
                        out = []
                        for x, y, w, h in rects:
                            b = io.BytesIO()
                            img.crop((x, y, x + w, y + h)).save(
                                b, "JPEG", quality=self.quality, subsampling=self.subsampling)
                            out.append((x, y, w, h, b.getvalue()))
                        self.conn.send(MSG_FRAME, pack_frame(fw, fh, out))
                        sent = True
                except (OSError, ConnectionError):
                    self.stop()
                    break
                except Exception as e:
                    log.warning("采集失败: %s", e)
                    time.sleep(0.3)
                finally:
                    if not sent:
                        self.sem.release()
                dt = time.perf_counter() - t0
                time.sleep(max(0.0, 1.0 / MAX_FPS - dt) if sent else max(0.01, 1.0 / MAX_FPS - dt))


class RemoteServer:
    def __init__(self, get_code, is_allowed, on_event):
        self.get_code = get_code
        self.is_allowed = is_allowed
        self.on_event = on_event
        self.instance_id = secrets.token_hex(8)
        self.port = None
        self.udp_ok = False
        self.running = False
        self.sessions = set()
        self._lock = threading.Lock()
        self._fails = {}
        self._tcp = None
        self._udp = None

    def emit(self, kind, data):
        try:
            self.on_event(kind, data)
        except Exception:
            log.exception("事件回调失败")

    def start(self):
        self.running = True
        ifaces = lan_interfaces()
        primary_if = ifaces[0]["if_index"] if ifaces else 0

        self._tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # 绑定物理网卡出站索引，确保被控端开启 Clash 虚拟网卡模式时回包不走代理
        bind_unicast_if(self._tcp, primary_if)
        # 依次尝试 19520..19550；若全被系统保留或占用，自动回退到系统随机可用端口 (0)
        for p in list(range(TCP_PORT, TCP_PORT + 31)) + [0]:
            try:
                self._tcp.bind(("0.0.0.0", p))
                self.port = self._tcp.getsockname()[1]
                break
            except OSError:
                continue
        if self.port is None:
            raise OSError("无法绑定任何本地 TCP 端口")
        self._tcp.listen(5)
        threading.Thread(target=self._accept_loop, daemon=True).start()

        try:
            self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            bind_unicast_if(self._udp, primary_if)
            self._udp.bind(("0.0.0.0", UDP_PORT))
            self.udp_ok = True
            threading.Thread(target=self._udp_loop, daemon=True).start()
        except OSError as e:
            self.udp_ok = False
            log.warning("UDP 发现端口 %d 绑定失败（仍可通过 IP 直连）: %s", UDP_PORT, e)
        log.info("服务已启动 TCP:%s UDP:%s(%s) if=%s",
                 self.port, UDP_PORT, "ok" if self.udp_ok else "off", primary_if)

    def stop(self):
        self.running = False
        self.disconnect_all()
        for s in (self._tcp, self._udp):
            try:
                s and s.close()
            except OSError:
                pass

    def disconnect_all(self):
        with self._lock:
            sessions = list(self.sessions)
        for s in sessions:
            s.stop()

    # ---------- 局域网发现 ----------
    def _udp_loop(self):
        while self.running:
            try:
                data, addr = self._udp.recvfrom(4096)
            except OSError:
                if not self.running:
                    break
                continue
            try:
                msg = json.loads(data.decode("utf-8"))
                if msg.get("magic") != MAGIC:
                    continue
                t = msg.get("t")
                if t == "find":
                    if not self.is_allowed() or msg.get("tag") != code_tag(self.get_code()):
                        continue
                    reply = {"magic": MAGIC, "t": "here", "port": self.port,
                             "name": HOSTNAME, "id": self.instance_id}
                    self._udp.sendto(json.dumps(reply).encode("utf-8"), addr)
                elif t == "discover":
                    if not self.is_allowed():
                        continue
                    reply = {"magic": MAGIC, "t": "peer", "port": self.port,
                             "name": HOSTNAME, "id": self.instance_id}
                    self._udp.sendto(json.dumps(reply).encode("utf-8"), addr)
            except Exception:
                continue

    # ---------- TCP ----------
    def _accept_loop(self):
        while self.running:
            try:
                sock, addr = self._tcp.accept()
            except OSError:
                if not self.running:
                    break
                continue
            threading.Thread(target=self._handle, args=(sock, addr), daemon=True).start()

    def _blocked(self, ip):
        rec = self._fails.get(ip)
        if not rec:
            return False
        if time.time() - rec[1] > 60:
            self._fails.pop(ip, None)
            return False
        return rec[0] >= 5

    def _fail(self, ip):
        rec = self._fails.get(ip)
        if not rec or time.time() - rec[1] > 60:
            self._fails[ip] = [1, time.time()]
        else:
            rec[0] += 1

    def _handle(self, sock, addr):
        ip = addr[0]
        conn = Conn(sock)
        try:
            sock.settimeout(15)
            if self._blocked(ip):
                conn.send_json({"t": "err", "msg": "控制码错误次数过多，请 1 分钟后再试"})
                return conn.close()
            nonce = os.urandom(16).hex()
            conn.send_json({"t": "challenge", "nonce": nonce, "name": HOSTNAME})
            typ, msg = conn.recv()
            if typ != MSG_JSON or msg.get("t") != "auth":
                return conn.close()
            if not self.is_allowed():
                conn.send_json({"t": "err", "msg": "对方已关闭“允许被远程控制”"})
                return conn.close()
            import hmac as _h
            if not _h.compare_digest(str(msg.get("mac", "")), make_mac(self.get_code(), nonce)):
                self._fail(ip)
                conn.send_json({"t": "err", "msg": "控制码错误"})
                return conn.close()
            sock.settimeout(None)
            self._fails.pop(ip, None)
            import mss
            with mss.mss() as sct:
                monitors = [{"w": m["width"], "h": m["height"]} for m in sct.monitors[1:]]
            conn.send_json({"t": "ok", "name": HOSTNAME, "monitors": monitors})
        except Exception as e:
            log.info("认证阶段失败 %s: %s", ip, e)
            return conn.close()

        session = Session(self, conn, ip, msg.get("name"))
        with self._lock:
            self.sessions.add(session)
        self.emit("connected", session)
        try:
            session.run()
        finally:
            with self._lock:
                self.sessions.discard(session)
            self.emit("disconnected", session)
