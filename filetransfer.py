"""文件传输管理：支持拖拽文件/文件夹、分块流式传输、进度统计与取消"""
import logging
import os
import queue
import threading
import time

from protocol import MSG_FILE, pack_file_chunk

log = logging.getLogger("filetransfer")

CHUNK_SIZE = 64 * 1024  # 64 KB


def default_save_dir() -> str:
    home = os.path.expanduser("~")
    desktop = os.path.join(home, "Desktop")
    base = desktop if os.path.isdir(desktop) else home
    path = os.path.join(base, "LanRemote接收文件")
    os.makedirs(path, exist_ok=True)
    return path


def _safe_relpath(name: str) -> str:
    name = name.replace("\\", "/").lstrip("/")
    parts = [p for p in name.split("/") if p and p not in (".", "..")]
    if not parts:
        parts = ["unnamed"]
    # 过滤 Windows 非法文件名字符
    bad = '<>:"|?*'
    clean = []
    for p in parts:
        for ch in bad:
            p = p.replace(ch, "_")
        clean.append(p)
    return os.path.join(*clean)


def _unique_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    root, ext = os.path.splitext(path)
    i = 1
    while True:
        cand = "%s (%d)%s" % (root, i, ext)
        if not os.path.exists(cand):
            return cand
        i += 1


class FileTransferManager:
    def __init__(self, conn, save_dir=None, on_update=None):
        self.conn = conn
        self.save_dir = save_dir or default_save_dir()
        self.on_update = on_update
        self._lock = threading.Lock()
        self._next_id = 1
        self._send_q = queue.Queue()
        self._recv_files = {}   # tid -> {"fp": file, "path": str, "size": int, "done": int, "t0": float}
        self._cancelled = set()
        self.items = []         # 按加入顺序记录传输项，供界面展示
        self._item_map = {}     # key=(dir, tid) -> dict
        self.running = True
        self._last_notify = 0.0
        threading.Thread(target=self._send_loop, daemon=True).start()

    def _notify(self, force=False):
        if not self.on_update:
            return
        now = time.monotonic()
        if not force and now - self._last_notify < 0.12:
            return
        self._last_notify = now
        try:
            self.on_update()
        except Exception:
            pass

    def snapshot(self):
        with self._lock:
            return [dict(it) for it in self.items]

    def stop(self):
        self.running = False
        self._send_q.put(None)
        with self._lock:
            for rec in list(self._recv_files.values()):
                try:
                    rec["fp"].close()
                except Exception:
                    pass
            self._recv_files.clear()

    # ---------------- 发送端 ----------------
    def send_paths(self, paths):
        """加入若干文件或文件夹到发送队列"""
        files = []
        for p in paths:
            p = os.path.abspath(p)
            if os.path.isfile(p):
                files.append((p, os.path.basename(p)))
            elif os.path.isdir(p):
                parent = os.path.dirname(p)
                for root, _, names in os.walk(p):
                    for fn in names:
                        full = os.path.join(root, fn)
                        rel = os.path.relpath(full, parent).replace("\\", "/")
                        files.append((full, rel))
        added = 0
        for full, rel in files:
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            with self._lock:
                tid = self._next_id
                self._next_id += 1
                item = {
                    "id": tid,
                    "dir": "send",
                    "name": rel,
                    "size": size,
                    "done": 0,
                    "speed": 0.0,
                    "status": "等待中",
                    "path": full,
                }
                self.items.append(item)
                self._item_map[("send", tid)] = item
            self._send_q.put((tid, full, rel, size))
            added += 1
        if added:
            self._notify(force=True)
        return added

    def cancel(self, direction: str, tid: int):
        with self._lock:
            self._cancelled.add((direction, tid))
            item = self._item_map.get((direction, tid))
            if item and item["status"] in ("等待中", "传输中"):
                item["status"] = "已取消"
        try:
            self.conn.send_json({"t": "f_cancel", "id": tid, "dir": direction})
        except Exception:
            pass
        self._notify(force=True)

    def _send_loop(self):
        while self.running:
            job = self._send_q.get()
            if job is None or not self.running:
                break
            tid, full, rel, size = job
            if ("send", tid) in self._cancelled:
                continue
            item = self._item_map.get(("send", tid))
            t0 = time.monotonic()
            try:
                with self._lock:
                    item["status"] = "传输中"
                self._notify(force=True)
                self.conn.send_json({"t": "f_start", "id": tid, "name": rel, "size": size})
                sent = 0
                with open(full, "rb") as fp:
                    while self.running:
                        if ("send", tid) in self._cancelled:
                            break
                        chunk = fp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        self.conn.send(MSG_FILE, pack_file_chunk(tid, chunk))
                        sent += len(chunk)
                        el = max(0.001, time.monotonic() - t0)
                        with self._lock:
                            item["done"] = sent
                            item["speed"] = sent / el
                        self._notify()
                if ("send", tid) in self._cancelled:
                    continue
                self.conn.send_json({"t": "f_end", "id": tid})
                with self._lock:
                    item["done"] = size
                    item["status"] = "等待确认"
                self._notify(force=True)
            except Exception as e:
                log.warning("发送文件失败 %s: %s", rel, e)
                with self._lock:
                    if item["status"] != "已取消":
                        item["status"] = "失败: %s" % e
                self._notify(force=True)

    # ---------------- 接收端 ----------------
    def on_json(self, m: dict) -> bool:
        t = m.get("t")
        if t == "f_start":
            self._on_start(int(m["id"]), str(m.get("name", "file")), int(m.get("size", 0)))
            return True
        if t == "f_end":
            self._on_end(int(m["id"]))
            return True
        if t == "f_ack":
            self._on_ack(int(m["id"]), bool(m.get("ok")), m.get("err", ""), m.get("path", ""))
            return True
        if t == "f_cancel":
            tid = int(m["id"])
            # 对方取消发送 -> 我方中止接收；对方取消接收 -> 我方中止发送
            src_dir = m.get("dir", "send")
            local_dir = "recv" if src_dir == "send" else "send"
            with self._lock:
                self._cancelled.add((local_dir, tid))
                item = self._item_map.get((local_dir, tid))
                if item and item["status"] in ("等待中", "传输中", "等待确认"):
                    item["status"] = "对方已取消"
                rec = self._recv_files.pop(tid, None)
                if rec:
                    try:
                        rec["fp"].close()
                        os.remove(rec["path"])
                    except OSError:
                        pass
            self._notify(force=True)
            return True
        return False

    def _on_start(self, tid: int, name: str, size: int):
        rel = _safe_relpath(name)
        os.makedirs(self.save_dir, exist_ok=True)
        dst = _unique_path(os.path.join(self.save_dir, rel))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            fp = open(dst, "wb")
        except OSError as e:
            log.warning("创建接收文件失败 %s: %s", dst, e)
            try:
                self.conn.send_json({"t": "f_ack", "id": tid, "ok": False, "err": str(e)})
            except Exception:
                pass
            return
        with self._lock:
            item = {
                "id": tid,
                "dir": "recv",
                "name": name,
                "size": size,
                "done": 0,
                "speed": 0.0,
                "status": "传输中",
                "path": dst,
            }
            self.items.append(item)
            self._item_map[("recv", tid)] = item
            self._recv_files[tid] = {"fp": fp, "path": dst, "size": size, "done": 0, "t0": time.monotonic()}
        self._notify(force=True)

    def on_chunk(self, tid: int, chunk: bytes):
        with self._lock:
            rec = self._recv_files.get(tid)
            item = self._item_map.get(("recv", tid))
        if not rec:
            return
        try:
            rec["fp"].write(chunk)
            rec["done"] += len(chunk)
            el = max(0.001, time.monotonic() - rec["t0"])
            if item:
                with self._lock:
                    item["done"] = rec["done"]
                    item["speed"] = rec["done"] / el
            self._notify()
        except OSError as e:
            log.warning("写入接收文件失败: %s", e)
            with self._lock:
                self._recv_files.pop(tid, None)
                if item:
                    item["status"] = "失败: %s" % e
            try:
                rec["fp"].close()
            except Exception:
                pass
            try:
                self.conn.send_json({"t": "f_ack", "id": tid, "ok": False, "err": str(e)})
            except Exception:
                pass
            self._notify(force=True)

    def _on_end(self, tid: int):
        with self._lock:
            rec = self._recv_files.pop(tid, None)
            item = self._item_map.get(("recv", tid))
        if not rec:
            return
        try:
            rec["fp"].close()
            if item:
                with self._lock:
                    item["done"] = item["size"]
                    item["status"] = "已完成"
            self.conn.send_json({"t": "f_ack", "id": tid, "ok": True, "path": rec["path"]})
        except Exception as e:
            if item:
                with self._lock:
                    item["status"] = "失败: %s" % e
            try:
                self.conn.send_json({"t": "f_ack", "id": tid, "ok": False, "err": str(e)})
            except Exception:
                pass
        self._notify(force=True)

    def _on_ack(self, tid: int, ok: bool, err: str, path: str):
        with self._lock:
            item = self._item_map.get(("send", tid))
            if item:
                item["status"] = "已完成" if ok else ("失败: %s" % (err or "未知错误"))
                if path:
                    item["remote_path"] = path
        self._notify(force=True)
