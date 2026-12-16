"""通信协议：长度前缀消息 + 认证 + 帧/音频/文件打包"""
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import socket
import struct
import threading

IP_UNICAST_IF = 31

# 使用 19520 段，避开 Windows Hyper-V/WSL/Docker 常见的 49152-65535 系统保留端口段
TCP_PORT = 19520          # 被控端监听端口（被占用时自动顺延，全部不可用则系统随机分配）
UDP_PORT = 19521          # 局域网发现端口
MAGIC = "LANRC2"

MSG_JSON = 1
MSG_FRAME = 2
MSG_AUDIO = 3
MSG_FILE = 4

_HDR = struct.Struct("!BI")
_FRAME_HDR = struct.Struct("!HHH")
_RECT_HDR = struct.Struct("!HHHHI")
_AUDIO_HDR = struct.Struct("!IH")
_FILE_HDR = struct.Struct("!I")

HOSTNAME = socket.gethostname()


class Conn:
    """线程安全发送、阻塞接收的 TCP 连接封装"""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self._lock = threading.Lock()
        self.closed = False
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 << 20)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        except OSError:
            pass

    def send(self, typ: int, payload: bytes):
        data = _HDR.pack(typ, len(payload)) + payload
        with self._lock:
            self.sock.sendall(data)

    def send_json(self, obj):
        self.send(MSG_JSON, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray(n)
        mv = memoryview(buf)
        pos = 0
        while pos < n:
            r = self.sock.recv_into(mv[pos:], n - pos)
            if r == 0:
                raise ConnectionError("连接已关闭")
            pos += r
        return bytes(buf)

    def recv(self):
        typ, ln = _HDR.unpack(self._recv_exact(_HDR.size))
        if ln > (64 << 20):
            raise ConnectionError("消息过大")
        data = self._recv_exact(ln) if ln else b""
        if typ == MSG_JSON:
            return typ, json.loads(data.decode("utf-8"))
        return typ, data

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def pack_frame(full_w, full_h, rects):
    """rects: [(x, y, w, h, jpeg_bytes), ...]"""
    parts = [_FRAME_HDR.pack(full_w, full_h, len(rects))]
    for x, y, w, h, d in rects:
        parts.append(_RECT_HDR.pack(x, y, w, h, len(d)))
        parts.append(d)
    return b"".join(parts)


def unpack_frame(data: bytes):
    fw, fh, n = _FRAME_HDR.unpack_from(data, 0)
    off = _FRAME_HDR.size
    rects = []
    for _ in range(n):
        x, y, w, h, ln = _RECT_HDR.unpack_from(data, off)
        off += _RECT_HDR.size
        rects.append((x, y, w, h, data[off:off + ln]))
        off += ln
    return fw, fh, rects


def pack_audio(rate: int, channels: int, pcm: bytes) -> bytes:
    return _AUDIO_HDR.pack(rate, channels) + pcm


def unpack_audio(data: bytes):
    rate, ch = _AUDIO_HDR.unpack_from(data, 0)
    return rate, ch, data[_AUDIO_HDR.size:]


def pack_file_chunk(tid: int, chunk: bytes) -> bytes:
    return _FILE_HDR.pack(tid) + chunk


def unpack_file_chunk(data: bytes):
    (tid,) = _FILE_HDR.unpack_from(data, 0)
    return tid, data[_FILE_HDR.size:]


def make_mac(code: str, nonce_hex: str) -> str:
    return hmac.new(code.encode("utf-8"), bytes.fromhex(nonce_hex), hashlib.sha256).hexdigest()


def code_tag(code: str) -> str:
    """用于局域网广播查找的控制码摘要（不直接广播明文控制码）"""
    return hashlib.sha256(("lanrc:" + code).encode("utf-8")).hexdigest()[:24]


def format_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d B" % int(n)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "0 B"


def _is_tun_or_ignored_ip(ip: str) -> bool:
    if ip.startswith("127.") or ip.startswith("169.254.") or ip == "0.0.0.0":
        return True
    # 排除 Clash / Mihomo / sing-box / v2rayN 等虚拟网卡常用保留段 198.18.0.0/15
    if ip.startswith("198.18.") or ip.startswith("198.19."):
        return True
    return False


def _ip_priority(ip: str):
    if ip.startswith("192.168."):
        return (0, ip)
    if ip.startswith("10."):
        return (1, ip)
    if ip.startswith("172."):
        parts = ip.split(".")
        if len(parts) == 4 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return (2, ip)
    return (5, ip)


class _MIB_IPADDRROW(ctypes.Structure):
    _fields_ = [
        ("dwAddr", wintypes.DWORD),
        ("dwIndex", wintypes.DWORD),
        ("dwMask", wintypes.DWORD),
        ("dwBCastAddr", wintypes.DWORD),
        ("dwReasmSize", wintypes.DWORD),
        ("unused1", wintypes.WORD),
        ("wType", wintypes.WORD),
    ]


def lan_interfaces():
    """枚举本机真实局域网网卡（自动排除 Clash 等 198.18.x.x 虚拟网卡），返回 [{ip, if_index, mask, bcast}, ...]"""
    res = []
    try:
        iph = ctypes.WinDLL("iphlpapi")
        sz = wintypes.DWORD(0)
        iph.GetIpAddrTable(None, ctypes.byref(sz), False)
        if sz.value > 4:
            buf = ctypes.create_string_buffer(sz.value)
            if iph.GetIpAddrTable(buf, ctypes.byref(sz), False) == 0:
                cnt = struct.unpack_from("I", buf.raw, 0)[0]
                rows = (_MIB_IPADDRROW * cnt).from_buffer_copy(buf.raw, 4)
                seen = set()
                for r in rows:
                    ip = socket.inet_ntoa(struct.pack("<I", r.dwAddr))
                    if _is_tun_or_ignored_ip(ip) or ip in seen:
                        continue
                    seen.add(ip)
                    mask = socket.inet_ntoa(struct.pack("<I", r.dwMask))
                    bcast_int = (r.dwAddr | (~r.dwMask & 0xFFFFFFFF)) & 0xFFFFFFFF
                    bcast = socket.inet_ntoa(struct.pack("<I", bcast_int))
                    res.append({"ip": ip, "if_index": int(r.dwIndex), "mask": mask, "bcast": bcast})
    except Exception:
        pass
    if res:
        return sorted(res, key=lambda x: _ip_priority(x["ip"]))

    # 回退方案
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    ips = {ip for ip in ips if not _is_tun_or_ignored_ip(ip)}
    return [
        {"ip": ip, "if_index": 0, "mask": "255.255.255.0", "bcast": ip.rsplit(".", 1)[0] + ".255"}
        for ip in sorted(ips, key=_ip_priority)
    ]


def bind_unicast_if(sock: socket.socket, if_index: int):
    """绑定出站网卡索引，绕过 Clash 等虚拟网卡路由劫持（无需管理员权限）"""
    if if_index and if_index > 0:
        try:
            sock.setsockopt(socket.IPPROTO_IP, IP_UNICAST_IF, struct.pack("!I", int(if_index)))
        except OSError:
            pass


def connect_lan(host: str, port: int, timeout: float = 6.0) -> socket.socket:
    """优先通过真实物理局域网网卡直连（绕过 Clash TUN 模式），失败时回退到系统默认路由"""
    if host not in ("127.0.0.1", "localhost"):
        ifaces = lan_interfaces()
        if ifaces:
            per_t = max(2.0, min(timeout, timeout / len(ifaces) + 1.0))
            for iface in ifaces:
                if not iface["if_index"]:
                    continue
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    s.settimeout(per_t)
                    bind_unicast_if(s, iface["if_index"])
                    s.bind((iface["ip"], 0))
                    s.connect((host, port))
                    return s
                except OSError:
                    s.close()
                    continue
    return socket.create_connection((host, port), timeout=timeout)


def local_ipv4s():
    return [x["ip"] for x in lan_interfaces()]
