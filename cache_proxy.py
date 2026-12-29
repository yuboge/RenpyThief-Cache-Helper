# -*- coding: utf-8 -*-
"""
翻译缓存中转服务（可移植便携版）
- 仅依赖 Python 标准库与 Windows 原生 API，不调用 PowerShell、不弹任何黑窗口。
- 自动识别 RenpyThief 所在目录与当前注入的游戏目录（全游戏共享一个词库）。
- 先查本地 SQLite 词库：命中直接返回，不请求上游 AI、不消耗额度；未命中才转发。
"""
import ctypes
import datetime
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 兼容 PyInstaller 打包：数据库统一放在 翻译缓存助手\data 下（无论 onedir 还是单文件）
if getattr(sys, "frozen", False):
    _exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    _parent_data = os.path.join(os.path.dirname(_exe_dir), "data")
    DATA_DIR = _parent_data if os.path.isdir(_parent_data) else os.path.join(_exe_dir, "data")
    BASE_DIR = os.path.dirname(DATA_DIR)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "translations.db")
TXT_EXPORT_PATH = os.path.join(DATA_DIR, "translations_export.txt")
LOG_PATH = os.path.join(DATA_DIR, "proxy.log")
PORT_FILE = os.path.join(DATA_DIR, "port.txt")

def get_proxy_port():
    # 允许通过环境变量或 port.txt 指定端口，默认 18991
    env_p = os.environ.get("RENP_CACHE_PORT")
    if env_p and env_p.isdigit():
        return int(env_p)
    if os.path.exists(PORT_FILE):
        try:
            s = open(PORT_FILE, encoding="utf-8").read().strip()
            if s.isdigit():
                return int(s)
        except Exception:
            pass
    return 18991

PROXY_PORT = get_proxy_port()
os.makedirs(DATA_DIR, exist_ok=True)

_db_lock = threading.RLock()
_state_lock = threading.RLock()
STATE = {
    "upstream_port": None,
    "upstream_base": "",
    "proxy_port": PROXY_PORT,
    "cached_count": 0,
    "hits": 0,
    "misses": 0,
    "config_guard": True,
}

# ---------- Win32 API 原生进程枚举（零子进程、零黑窗、零报错） ----------

TH32CS_SNAPPROCESS = 0x00000002

class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]

def enum_processes():
    """返回 [(pid, exe_name_lower, exe_full_path), ...]，纯 Win32 API，绝不拉起外部进程"""
    result = []
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1 or snap == 0xFFFFFFFFFFFFFFFF:
        return result
    pe = PROCESSENTRY32W()
    pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    try:
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            pid = pe.th32ProcessID
            name = pe.szExeFile
            full = ""
            h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                buf = ctypes.create_unicode_buffer(1024)
                sz = wintypes.DWORD(1024)
                if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                    full = buf.value
                kernel32.CloseHandle(h)
            result.append((pid, name.lower(), full))
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(snap)
    return result

def find_renpy_thief_dirs():
    """动态找到 RenpyThief.exe 所在的工具根目录（可移植：不写死安装路径）"""
    found = []
    for pid, name, full in enum_processes():
        if name == "renpythief.exe" and full and os.path.exists(full):
            d = os.path.dirname(full)
            if d not in found:
                found.append(d)
    # 兜底：从本文件夹向上找包含 RenpyThief.exe 的目录
    cur = BASE_DIR
    for _ in range(4):
        if os.path.exists(os.path.join(cur, "RenpyThief.exe")):
            if cur not in found:
                found.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return found

def is_renpy_running():
    """轻量判断 RenpyThief.exe 是否在运行：只遍历进程名，找到即返回，不查进程完整路径"""
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1 or snap == 0xFFFFFFFFFFFFFFFF:
        return False
    pe = PROCESSENTRY32W()
    pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    try:
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() in ("renpythief.exe", "renpythief_original.exe"):
                return True
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(snap)
    return False

def find_active_game_dirs():
    """通用识别当前正在运行的、已被 RenpyThief 注入的游戏目录（全游戏通用）"""
    dirs = []
    for pid, name, full in enum_processes():
        if not full or name in ("renpythief.exe", "renpythiefnotice.exe", "python.exe", "pythonw.exe"):
            continue
        gdir = os.path.dirname(full)
        if os.path.exists(os.path.join(gdir, "BepInEx", "config", "AutoTranslatorConfig.ini")):
            if gdir not in dirs:
                dirs.append(gdir)
    if not dirs:
        # 读取 RenpyThief 的 settings.ini 中最近注入的游戏路径
        for tdir in find_renpy_thief_dirs():
            sini = os.path.join(tdir, "settings.ini")
            if os.path.exists(sini):
                try:
                    for line in open(sini, encoding="utf-8", errors="ignore"):
                        if line.strip().lower().startswith("lastinjectpath="):
                            gdir = line.split("=", 1)[1].strip().replace("/", "\\")
                            if os.path.exists(os.path.join(gdir, "BepInEx", "config", "AutoTranslatorConfig.ini")):
                                if gdir not in dirs:
                                    dirs.append(gdir)
                except Exception:
                    pass
    return dirs

def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

# ---------- SQLite 词库 ----------

def init_db():
    with _db_lock, sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS translations (
            src TEXT NOT NULL, dst TEXT NOT NULL, source TEXT DEFAULT 'proxy',
            updated_at TEXT DEFAULT '', PRIMARY KEY (src, dst)
        )""")
        conn.execute("CREATE TABLE IF NOT EXISTS preferred (src TEXT PRIMARY KEY, dst TEXT NOT NULL)")
        conn.commit()

def get_preferred(src):
    with _db_lock, sqlite3.connect(DB_PATH, timeout=15) as conn:
        row = conn.execute("SELECT dst FROM preferred WHERE src=?", (src,)).fetchone()
    if row:
        with _state_lock:
            STATE["hits"] += 1
        return row[0]
    return None

def save_translation(src, dst, origin="proxy"):
    src = src.strip() if src else ""
    if not dst or not isinstance(dst, str):
        return
    dst = dst.strip()
    if not src or not dst:
        return
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock, sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.execute("INSERT OR IGNORE INTO translations(src, dst, source, updated_at) VALUES (?,?,?,?)",
                     (src, dst, origin, now))
        conn.execute("INSERT OR REPLACE INTO preferred(src, dst) VALUES (?,?)", (src, dst))
        conn.commit()

def save_translations_bulk(pairs, origin="xunity_file"):
    """批量保存（仅写入新增/变化的条目），返回实际变更条数"""
    cleaned = {}
    for src, dst in pairs:
        src = src.strip() if isinstance(src, str) else ""
        dst = dst.strip() if isinstance(dst, str) else ""
        if src and dst and src != dst:
            cleaned[src] = dst
    if not cleaned:
        return 0
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock, sqlite3.connect(DB_PATH, timeout=15) as conn:
        existing = dict(conn.execute("SELECT src, dst FROM preferred").fetchall())
        changed = [(s, d) for s, d in cleaned.items() if existing.get(s) != d]
        if not changed:
            return 0
        conn.executemany(
            "INSERT OR IGNORE INTO translations(src, dst, source, updated_at) VALUES (?,?,?,?)",
            [(s, d, origin, now) for s, d in changed])
        conn.executemany("INSERT OR REPLACE INTO preferred(src, dst) VALUES (?,?)", changed)
        conn.commit()
    return len(changed)

def refresh_cache_count():
    with _db_lock, sqlite3.connect(DB_PATH, timeout=15) as conn:
        n = conn.execute("SELECT COUNT(*) FROM preferred").fetchone()[0]
    with _state_lock:
        STATE["cached_count"] = n
    return n

def export_txt():
    with _db_lock, sqlite3.connect(DB_PATH, timeout=15) as conn:
        rows = conn.execute("SELECT src, dst FROM preferred ORDER BY rowid").fetchall()
    lines = []
    for s, d in rows:
        es = s.replace("=", "\\=").replace("\r", "\\r").replace("\n", "\\n")
        ed = d.replace("=", "\\=").replace("\r", "\\r").replace("\n", "\\n")
        lines.append("%s=%s" % (es, ed))
    with open(TXT_EXPORT_PATH, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(lines) + "\n")
    return len(lines)

# ---------- 上游 4090 端口定位（仅内存枚举监听表，不发探测包、不扣额度） ----------

class MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [("dwState", wintypes.ULONG), ("dwLocalAddr", wintypes.ULONG),
                ("dwLocalPort", wintypes.ULONG), ("dwRemoteAddr", wintypes.ULONG),
                ("dwRemotePort", wintypes.ULONG), ("dwOwningPid", wintypes.ULONG)]

def get_renpy_pids():
    return [pid for pid, name, _ in enum_processes() if name == "renpythief.exe"]

def get_listening_ports_by_pid(pids):
    result = []
    try:
        iphlpapi = ctypes.windll.iphlpapi
        size = wintypes.ULONG(0)
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 5, 0)
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 5, 0) == 0:
            num = struct.unpack('<I', buf.raw[:4])[0]
            off = 4
            for _ in range(num):
                r = MIB_TCPROW_OWNER_PID.from_buffer_copy(buf.raw[off:off+24])
                off += 24
                if r.dwState == 2 and r.dwOwningPid in pids:
                    ip = socket.inet_ntoa(struct.pack('<I', r.dwLocalAddr))
                    port = socket.ntohs(r.dwLocalPort)
                    if ip in ("127.0.0.1", "0.0.0.0") and port not in result:
                        result.append(port)
    except Exception:
        pass
    return sorted(result)

def probe_upstream_port():
    with _state_lock:
        if STATE["upstream_port"]:
            return STATE["upstream_base"] or ("http://127.0.0.1:%d" % STATE["upstream_port"])
    pids = get_renpy_pids()
    if not pids:
        return None
    ports = [p for p in get_listening_ports_by_pid(pids) if p != PROXY_PORT and p > 1024]
    if ports:
        port = ports[-1]
        base = "http://127.0.0.1:%d" % port
        with _state_lock:
            STATE["upstream_port"] = port
            STATE["upstream_base"] = base
        log("定位 RenpyThief 本地端口: %s" % base)
        return base
    return None

def capture_upstream_from_ini(dirs=None):
    with _state_lock:
        if STATE["upstream_port"]:
            return
    for gdir in (dirs if dirs is not None else find_active_game_dirs()):
        cfg_path = os.path.join(gdir, "BepInEx", "config", "AutoTranslatorConfig.ini")
        if not os.path.exists(cfg_path):
            continue
        try:
            with open(cfg_path, "r", encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
        except Exception:
            continue
        m = re.search(r'^\s*Url\s*=\s*(https?://127\.0\.0\.1:(\d+))', text, re.M | re.I)
        if m:
            url_base, port_s = m.group(1), m.group(2)
            port = int(port_s)
            # 排除自身监听端口，避免把自己当作上游造成循环转发
            if port != PROXY_PORT and port != 18991:
                with _state_lock:
                    if STATE["upstream_port"] != port:
                        log("从配置捕获到上游 AI 端口: %s" % url_base)
                    STATE["upstream_port"] = port
                    STATE["upstream_base"] = url_base
                return

def _fetch_from(base, text, from_lang, to_lang):
    url = "%s/?from=%s&to=%s&text=%s" % (
        base, urllib.parse.quote(from_lang), urllib.parse.quote(to_lang), urllib.parse.quote(text)
    )
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
    return extract_translation(raw), raw

def query_upstream(text, from_lang="auto", to_lang="zh"):
    base = probe_upstream_port()
    if not base:
        return None, "未检测到正在运行的 RenpyThief 本地翻译服务"
    try:
        return _fetch_from(base, text, from_lang, to_lang)
    except Exception:
        with _state_lock:
            STATE["upstream_port"] = None
            STATE["upstream_base"] = ""
        capture_upstream_from_ini()
        base2 = probe_upstream_port()
        if base2 and base2 != base:
            log("上游端口已变更，重试新地址: %s" % base2)
            return _fetch_from(base2, text, from_lang, to_lang)
        raise

def extract_translation(raw):
    raw = raw.strip()
    if not raw:
        return ""
    if raw.startswith("{") or raw.startswith("["):
        try:
            obj = json.loads(raw)
            if isinstance(obj, str):
                return obj
            if isinstance(obj, list) and obj:
                return str(obj[0])
            if isinstance(obj, dict):
                for k in ("text", "translatedText", "translation", "data", "result", "dst"):
                    if k in obj and isinstance(obj[k], str):
                        return obj[k]
        except Exception:
            pass
    return raw

# ---------- 配置守护（支持全游戏、同时吸收多游戏缓存） ----------

def patch_config_ini(target_url, dirs=None):
    any_patched = False
    for gdir in (dirs if dirs is not None else find_active_game_dirs()):
        cfg_path = os.path.join(gdir, "BepInEx", "config", "AutoTranslatorConfig.ini")
        if not os.path.exists(cfg_path):
            continue
        try:
            with open(cfg_path, "r", encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
        except Exception:
            continue
        # 覆盖 Url 之前先捕获 RenpyThief 写入的真实上游端口，避免竞态丢失
        m = re.search(r'^\s*Url\s*=\s*(https?://127\.0\.0\.1:(\d+))', text, re.M | re.I)
        if m:
            port = int(m.group(2))
            if port != PROXY_PORT and port != 18991:
                with _state_lock:
                    if not STATE["upstream_port"]:
                        STATE["upstream_port"] = port
                        STATE["upstream_base"] = m.group(1)
                        log("从配置捕获到上游 AI 端口: %s" % m.group(1))
        orig = text
        lines = text.splitlines()
        section = ""
        for i, line in enumerate(lines):
            s = line.strip()
            if s.startswith("[") and s.endswith("]"):
                section = s[1:-1].strip().lower()
                continue
            if section == "service" and s.lower().startswith("endpoint"):
                lines[i] = "Endpoint=CustomTranslate"
            elif section == "custom" and s.lower().startswith("url"):
                lines[i] = "Url=%s" % target_url
        new_text = "\n".join(lines) + "\n"
        if new_text != orig:
            try:
                with open(cfg_path, "w", encoding="utf-8") as f:
                    f.write(new_text)
                log("已写入配置 (%s): Url=%s" % (os.path.basename(gdir), target_url))
                any_patched = True
            except Exception:
                pass
    return any_patched

def parse_xunity_line(line):
    """与 XUnity.AutoTranslator TextHelper.ReadTranslationLineAndDecode 一致的解码"""
    line = line.rstrip("\r\n")
    if not line:
        return None
    lines = [None, None]
    lidx = 0
    escape_next = False
    buf = []
    n = len(line)
    i = 0
    while i < n:
        c = line[i]
        if escape_next:
            if c in ("=", "\\"):
                buf.append(c)
            elif c == "n":
                buf.append("\n")
            elif c == "r":
                buf.append("\r")
            elif c == "u":
                if i + 4 < n:
                    try:
                        buf.append(chr(int(line[i+1:i+5], 16)))
                    except ValueError:
                        return None
                    i += 4
                else:
                    return None
            else:
                buf.append("\\")
                buf.append(c)
            escape_next = False
        elif c == "\\":
            escape_next = True
        elif c == "=":
            if lidx > 1:
                return None
            lines[lidx] = "".join(buf)
            buf = []
            lidx += 1
        elif c == "%":
            if i + 2 < n and line[i+1] == "3" and line[i+2] == "D":
                buf.append("=")
                i += 2
            else:
                buf.append(c)
        elif c == "/":
            if i + 1 < n and line[i+1] == "/":
                lines[lidx] = "".join(buf)
                lidx += 1
                if lidx == 2:
                    return lines[0], lines[1]
                return None
            buf.append(c)
        else:
            buf.append(c)
        i += 1
    if lidx != 1:
        return None
    lines[lidx] = "".join(buf)
    return lines[0], lines[1]

_last_file_sigs = {}
def absorb_cache_file_once(dirs=None):
    total_added = 0
    for gdir in (dirs if dirs is not None else find_active_game_dirs()):
        cache_txt = os.path.join(gdir, "BepInEx", "Translation", "zh", "Text", "_AutoGeneratedTranslations.txt")
        if not os.path.exists(cache_txt):
            continue
        try:
            st = os.stat(cache_txt)
            sig = (st.st_mtime, st.st_size)
            if _last_file_sigs.get(cache_txt) == sig:
                continue
            pairs = []
            with open(cache_txt, "r", encoding="utf-8-sig", errors="replace") as f:
                for line in f:
                    parsed = parse_xunity_line(line)
                    if parsed:
                        src, dst = parsed
                        if src and dst and src != dst:
                            pairs.append((src, dst))
            added = save_translations_bulk(pairs, origin="xunity_file")
            _last_file_sigs[cache_txt] = sig
            if added:
                log("从游戏 (%s) 吸收译文 %d 条" % (os.path.basename(gdir), added))
            total_added += added
        except Exception as e:
            log("吸收缓存异常: %r" % e)
    return total_added

# ---------- 同步离线翻译文件（XUnity 原生静态翻译文件，可脱离 RenpyThief 离线运行） ----------

KNOWN_UNITY_GAMES_PATH = os.path.join(DATA_DIR, "known_unity_games.json")
FONT_CRASH_GAMES_PATH = os.path.join(DATA_DIR, "font_crash_games.json")
_offline_lock = threading.RLock()

def _esc_xunity(s):
    """与 XUnity.AutoTranslator TextHelper.EscapeNewlines 完全一致的编码"""
    out = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "/":
            if i + 1 < n and s[i+1] == "/":
                out.append("\\/\\/")
                i += 2
                continue
            out.append("/")
        elif c == "\\":
            out.append("\\\\")
        elif c == "=":
            out.append("\\=")
        elif c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        else:
            out.append(c)
        i += 1
    return "".join(out)

def _is_unity_bepinex_dir(gdir):
    return os.path.exists(os.path.join(gdir, "BepInEx", "config", "AutoTranslatorConfig.ini"))

def _load_known_unity_games():
    try:
        with open(KNOWN_UNITY_GAMES_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [p for p in data if isinstance(p, str)]
    except Exception:
        return []

def _save_known_unity_games(dirs):
    try:
        with open(KNOWN_UNITY_GAMES_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(set(dirs)), f, ensure_ascii=False, indent=2)
    except Exception:
        pass

def collect_unity_game_dirs():
    """收集所有已注入过的 Unity (BepInEx) 游戏目录：运行中 + 历史登记 + RenpyThief 注入历史"""
    found = set()
    for d in find_active_game_dirs():
        if _is_unity_bepinex_dir(d):
            found.add(os.path.normpath(d))
    for d in _load_known_unity_games():
        if os.path.isdir(d) and _is_unity_bepinex_dir(d):
            found.add(os.path.normpath(d))
    for tdir in find_renpy_thief_dirs():
        hist = os.path.join(tdir, "userdata", "injecthistory.db")
        if not os.path.exists(hist):
            continue
        try:
            conn = sqlite3.connect(hist, timeout=5)
            for (fp,) in conn.execute("SELECT file_path FROM inject_history"):
                if not fp:
                    continue
                fp = fp.replace("/", "\\").strip()
                if fp.lower().startswith("inject:"):
                    fp = fp[7:]
                gd = os.path.dirname(fp) if fp.lower().endswith(".exe") else fp
                if gd and os.path.isdir(gd) and _is_unity_bepinex_dir(gd):
                    found.add(os.path.normpath(gd))
            conn.close()
        except Exception:
            pass
    if found:
        _save_known_unity_games(found)
    return sorted(found)

def _get_language_from_config(gdir):
    cfg = os.path.join(gdir, "BepInEx", "config", "AutoTranslatorConfig.ini")
    lang = "zh"
    try:
        with open(cfg, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                s = line.strip()
                if s.lower().startswith("language="):
                    v = s.split("=", 1)[1].strip()
                    if v:
                        lang = v
                    break
    except Exception:
        pass
    return lang

def _load_font_crash_games():
    try:
        with open(FONT_CRASH_GAMES_PATH, "r", encoding="utf-8") as f:
            return set(p for p in json.load(f) if isinstance(p, str))
    except Exception:
        return set()

def _save_font_crash_games(items):
    try:
        with open(FONT_CRASH_GAMES_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(items), f, ensure_ascii=False, indent=2)
    except Exception:
        pass

def _fix_font_override_for_crash_games(dirs):
    """部分 IL2CPP 游戏上 XUnity 的 OverrideFont 会触发 ChangeFont AccessViolation 崩溃；
    检测到该崩溃日志后，自动清空该游戏的字体覆盖项（中文仍可正常显示）。"""
    crash_games = _load_font_crash_games()
    changed = False
    for gdir in dirs:
        ng = os.path.normpath(gdir)
        errlog = os.path.join(ng, "BepInEx", "ErrorLog.log")
        if os.path.exists(errlog):
            try:
                with open(errlog, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                if ("ChangeFont" in content or "set_fontSharedMaterial" in content) and ng not in crash_games:
                    crash_games.add(ng)
                    changed = True
                    log("检测到字体覆盖崩溃记录，将清除 OverrideFont: %s" % os.path.basename(ng))
            except Exception:
                pass
    if changed:
        _save_font_crash_games(crash_games)
    for gdir in dirs:
        ng = os.path.normpath(gdir)
        if ng not in crash_games:
            continue
        cfg = os.path.join(ng, "BepInEx", "config", "AutoTranslatorConfig.ini")
        if not os.path.exists(cfg):
            continue
        try:
            with open(cfg, "r", encoding="utf-8-sig", errors="replace") as f:
                lines = f.read().splitlines()
            modified = False
            for i, line in enumerate(lines):
                s = line.strip()
                if s.startswith("OverrideFont=") and s != "OverrideFont=":
                    lines[i] = "OverrideFont="
                    modified = True
                elif s.startswith("OverrideFontTextMeshPro=") and s != "OverrideFontTextMeshPro=":
                    lines[i] = "OverrideFontTextMeshPro="
                    modified = True
            if modified:
                with open(cfg, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
                log("已清除字体覆盖设置以避免离线启动崩溃 (%s)" % os.path.basename(ng))
        except Exception:
            pass

def sync_offline_translations():
    """把词库同步到所有 Unity 游戏目录的 XUnity 离线翻译文件（合并已有手工翻译，内容不变则不写盘）"""
    with _offline_lock:
        dirs = collect_unity_game_dirs()
        if not dirs:
            return []
        _fix_font_override_for_crash_games(dirs)
        with _db_lock, sqlite3.connect(DB_PATH, timeout=15) as conn:
            rows = conn.execute("SELECT src, dst FROM preferred ORDER BY rowid").fetchall()
        pairs = {}
        for src, dst in rows:
            if src and dst:
                pairs[_esc_xunity(src)] = _esc_xunity(dst)
        if not pairs:
            return []
        written = []
        for gdir in dirs:
            lang = _get_language_from_config(gdir)
            txt_dir = os.path.join(gdir, "BepInEx", "Translation", lang, "Text")
            path = os.path.join(txt_dir, "_AutoGeneratedTranslations.txt")
            try:
                os.makedirs(txt_dir, exist_ok=True)
                merged = {}
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                        for line in f:
                            raw = line.rstrip("\r\n")
                            if not raw or raw.lstrip().startswith("//"):
                                continue
                            parsed = parse_xunity_line(raw)
                            if parsed:
                                k = _esc_xunity(parsed[0])
                                if k not in pairs:
                                    merged[k] = raw
                content = "\n".join(list(merged.values()) + ["%s=%s" % kv for kv in pairs.items()]) + "\n"
                old = ""
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                        old = f.read()
                if old != content:
                    tmp = path + ".sync_tmp"
                    with open(tmp, "w", encoding="utf-8-sig") as f:
                        f.write(content)
                    os.replace(tmp, path)
                    st = os.stat(path)
                    _last_file_sigs[path] = (st.st_mtime, st.st_size)
                    log("已同步离线翻译文件 (%s): %d 条" % (os.path.basename(gdir), len(pairs)))
                    written.append(path)
            except Exception as e:
                log("同步离线翻译文件失败 (%s): %r" % (gdir, e))
        with _state_lock:
            STATE["offline_targets"] = len(dirs)
        return written

# ---------- HTTP 服务 ----------

class ProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _reply(self, body, status=200, content_type="text/plain; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/status":
            with _state_lock:
                st = dict(STATE)
            st["cached_count"] = refresh_cache_count()
            self._reply(json.dumps(st, ensure_ascii=False), content_type="application/json; charset=utf-8")
            return
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if "text" in qs:
            self.handle_translate(qs["text"][0], qs.get("from", ["auto"])[0] or "auto", qs.get("to", ["zh"])[0] or "zh")
            return
        self._reply("Cache proxy running. Entries: %d" % refresh_cache_count())

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        qs = urllib.parse.parse_qs(raw)
        if "text" in qs:
            self.handle_translate(qs["text"][0], qs.get("from", ["auto"])[0], qs.get("to", ["zh"])[0])
            return
        self._reply("unsupported", status=400)

    def handle_translate(self, text, from_lang, to_lang):
        cached = get_preferred(text)
        if cached is not None:
            self._reply(cached)
            return
        with _state_lock:
            STATE["misses"] += 1
        try:
            trans, raw = query_upstream(text, from_lang, to_lang)
            if trans and trans.strip():
                save_translation(text, trans, origin="ai_4090")
                self._reply(trans)
            else:
                self._reply(raw if raw else text)
        except Exception as e:
            log("转发失败 (%s): %r" % (text[:40], e))
            self._reply(text)

init_db()

# ---------- 自动在被注入游戏目录生成“缓存版一键汉化.lnk”（与官方启动器区分） ----------

GAME_LNK_NAME = "缓存版一键汉化.lnk"
SHORTCUT_STATE_PATH = os.path.join(DATA_DIR, "shortcut_state.json")

class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]
    def __init__(self, s):
        p = s.split("-")
        d4 = bytes.fromhex(p[3] + p[4])
        super().__init__(int(p[0], 16), int(p[1], 16), int(p[2], 16), (ctypes.c_ubyte * 8)(*d4))

def _create_shortcut_com(lnk_path, target, args, workdir, icon, desc):
    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx(None, 2)
    CLSID_ShellLink = _GUID("00021401-0000-0000-C000-000000000046")
    IID_IShellLinkW = _GUID("000214F9-0000-0000-C000-000000000046")
    IID_IPersistFile = _GUID("0000010B-0000-0000-C000-000000000046")
    psl = ctypes.c_void_p()
    r = ole32.CoCreateInstance(ctypes.byref(CLSID_ShellLink), None, 1,
                               ctypes.byref(IID_IShellLinkW), ctypes.byref(psl))
    if r != 0:
        raise OSError("CoCreateInstance ShellLink failed: %x" % (r & 0xFFFFFFFF))
    try:
        vtbl = ctypes.cast(ctypes.cast(psl, ctypes.POINTER(ctypes.c_void_p))[0],
                           ctypes.POINTER(ctypes.c_void_p))
        def call(idx, restype, *argtypes):
            return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[idx])
        call(20, ctypes.HRESULT, ctypes.c_wchar_p)(psl, target)
        call(11, ctypes.HRESULT, ctypes.c_wchar_p)(psl, args)
        call(9, ctypes.HRESULT, ctypes.c_wchar_p)(psl, workdir)
        call(17, ctypes.HRESULT, ctypes.c_wchar_p, ctypes.c_int)(psl, icon, 0)
        call(7, ctypes.HRESULT, ctypes.c_wchar_p)(psl, desc)
        ppf = ctypes.c_void_p()
        r = call(0, ctypes.HRESULT, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
            psl, ctypes.byref(IID_IPersistFile), ctypes.byref(ppf))
        if r != 0:
            raise OSError("QueryInterface IPersistFile failed: %x" % (r & 0xFFFFFFFF))
        try:
            pv = ctypes.cast(ctypes.cast(ppf, ctypes.POINTER(ctypes.c_void_p))[0],
                             ctypes.POINTER(ctypes.c_void_p))
            r = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int)(
                pv[6])(ppf, lnk_path, 1)
            if r != 0:
                raise OSError("Save shortcut failed: %x" % (r & 0xFFFFFFFF))
        finally:
            pv = ctypes.cast(ctypes.cast(ppf, ctypes.POINTER(ctypes.c_void_p))[0],
                             ctypes.POINTER(ctypes.c_void_p))
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(pv[2])(ppf)
    finally:
        call(2, ctypes.c_ulong)(psl)

def _locate_game_exe_in_dir(gdir):
    """优先读官方写入的 renpythiefconfig.ini (game_exe=...)，兜底找游戏 EXE"""
    cfg = os.path.join(gdir, "renpythiefconfig.ini")
    if os.path.exists(cfg):
        try:
            for line in open(cfg, encoding="utf-8", errors="ignore"):
                s = line.strip()
                if s.lower().startswith("game_exe="):
                    rel = s.split("=", 1)[1].strip().strip('"').replace("/", "\\")
                    cand = rel if os.path.isabs(rel) else os.path.join(gdir, rel)
                    if os.path.exists(cand):
                        return cand
        except Exception:
            pass
    # 从运行中的进程路径匹配该目录
    for pid, name, full in enum_processes():
        if full and os.path.dirname(full).lower() == gdir.lower() and name.endswith(".exe"):
            return full
    return None

def _find_launcher_exe():
    """定位 GameLauncher.exe（打包模式下位于上级 翻译缓存助手 目录）"""
    cand = os.path.join(BASE_DIR, "GameLauncher.exe")
    if os.path.exists(cand):
        return cand
    cand2 = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "GameLauncher.exe")
    if os.path.exists(cand2):
        return cand2
    return cand

def ensure_cache_shortcuts():
    """检查已被注入过的游戏目录，缺少“缓存版一键汉化.lnk”时自动创建（绝不覆盖已有同名文件）"""
    launcher = _find_launcher_exe()
    if not os.path.exists(launcher):
        return []
    candidate_dirs = set(collect_unity_game_dirs())
    for gdir in find_active_game_dirs():
        candidate_dirs.add(gdir)
    # 额外兜底：settings.ini 的 lastInjectPath 即便游戏当前没运行也可以补上
    for tdir in find_renpy_thief_dirs():
        sini = os.path.join(tdir, "settings.ini")
        if os.path.exists(sini):
            try:
                for line in open(sini, encoding="utf-8", errors="ignore"):
                    if line.strip().lower().startswith("lastinjectpath="):
                        g = line.split("=", 1)[1].strip().strip('"').replace("/", "\\")
                        if os.path.isdir(g):
                            candidate_dirs.add(g)
            except Exception:
                pass

    state = {}
    try:
        if os.path.exists(SHORTCUT_STATE_PATH):
            with open(SHORTCUT_STATE_PATH, "r", encoding="utf-8") as f:
                state = json.load(f)
    except Exception:
        state = {}
    state_changed = False
    created = []
    for gdir in candidate_dirs:
        ini = os.path.join(gdir, "BepInEx", "config", "AutoTranslatorConfig.ini")
        if not os.path.exists(ini):
            continue
        lnk = os.path.join(gdir, GAME_LNK_NAME)
        if os.path.exists(lnk) and state.get(lnk) == 2:
            continue
        gexe = _locate_game_exe_in_dir(gdir)
        if not gexe or not os.path.exists(gexe):
            continue
        # 若游戏目录里已有官方启动器，要求目标不冲突：本快捷方式扩展名为 .lnk，与官方 .exe 天然区分
        args = '"%s"' % gexe
        workdir = os.path.dirname(launcher)
        icon = gexe  # SetIconLocation 的路径参数不能带 ",0"，图标索引单独传 0
        desc = "通过翻译缓存助手一键汉化（复用本地词库，不重复消耗额度；与官方启动器并存互不冲突）"
        try:
            _create_shortcut_com(lnk, launcher, args, workdir, icon, desc)
            state[lnk] = 2
            state_changed = True
            log("已在游戏目录自动生成缓存快捷方式: %s" % lnk)
            created.append(lnk)
        except Exception as e:
            log("创建缓存快捷方式失败 (%s): %r" % (gdir, e))
    if state_changed:
        try:
            with open(SHORTCUT_STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return created
