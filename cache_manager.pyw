# -*- coding: utf-8 -*-
"""
翻译缓存助手 - 仅与 RenpyThief.exe 主进程强关联（便携内嵌版）
- 纯 Win32 API 监测进程，绝不启动 tasklist / powershell，零黑窗零报错。
- RenpyThief.exe 退出后数秒内自动关闭，后台零残留。
- 所有路径相对自身动态识别，全游戏共享一个词库，可直接拷贝分发。
"""
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox
from http.server import ThreadingHTTPServer

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

sys.path.insert(0, BASE_DIR)
import cache_proxy  # noqa: E402

def renpy_running():
    # 仅关联汉化工具主进程（兼容原版备份名 RenpyThief_Original.exe），与游戏进程无关
    procs = cache_proxy.enum_processes()
    return any(n in ('renpythief.exe', 'renpythief_original.exe') for _, n, _ in procs)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("翻译缓存助手 - 已关联 RenpyThief")
        self.geometry("680x500")
        self.configure(bg="#f7f8fa")
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.httpd = None
        self.worker_stop = threading.Event()
        self.auto_guard = True
        self._missing_count = 0

        self._build_ui()
        self.start_service()

        self.after(1000, self._ui_loop)
        self.after(2000, self._watch_loop)

    def _build_ui(self):
        top = tk.Frame(self, bg="#2b6de0", height=54)
        top.pack(fill="x")
        tk.Label(top, text="本地翻译缓存（已绑定汉化工具）", bg="#2b6de0", fg="white",
                 font=("Microsoft YaHei", 14, "bold")).pack(side="left", padx=16, pady=10)

        box = tk.LabelFrame(self, text="运行状态", font=("Microsoft YaHei", 10), bg="white", padx=12, pady=8)
        box.pack(fill="x", padx=14, pady=(12, 6))
        self.lbl_status = tk.Label(box, text="", font=("Microsoft YaHei", 10), bg="white", anchor="w")
        self.lbl_status.pack(fill="x", pady=2)
        self.lbl_upstream = tk.Label(box, text="", font=("Microsoft YaHei", 10), bg="white", anchor="w")
        self.lbl_upstream.pack(fill="x", pady=2)
        self.lbl_stats = tk.Label(box, text="", font=("Microsoft YaHei", 10, "bold"), bg="white", fg="#d4380d", anchor="w")
        self.lbl_stats.pack(fill="x", pady=2)
        self.lbl_hit = tk.Label(box, text="", font=("Microsoft YaHei", 10), bg="white", anchor="w")
        self.lbl_hit.pack(fill="x", pady=2)
        self.lbl_offline = tk.Label(box, text="", font=("Microsoft YaHei", 10), bg="white", anchor="w")
        self.lbl_offline.pack(fill="x", pady=2)

        btns = tk.Frame(self, bg="#f7f8fa")
        btns.pack(fill="x", padx=14, pady=6)
        tk.Button(btns, text="导出词库 TXT", width=18, font=("Microsoft YaHei", 10),
                  command=self.export_txt).pack(side="left", padx=5)
        tk.Button(btns, text="导入已有 TXT 词库", width=18, font=("Microsoft YaHei", 10),
                  command=self.import_txt).pack(side="left", padx=5)
        tk.Button(btns, text="打开词库文件夹", width=18, font=("Microsoft YaHei", 10),
                  command=lambda: os.startfile(DATA_DIR)).pack(side="left", padx=5)
        tk.Button(btns, text="同步离线翻译", width=14, bg="#16a34a", fg="white", font=("Microsoft YaHei", 10),
                  command=self.sync_offline_now).pack(side="left", padx=5)
        tk.Button(btns, text="停止并退出", bg="#dc2626", fg="white", width=14, font=("Microsoft YaHei", 10),
                  command=self.on_close).pack(side="right", padx=5)

        help_box = tk.LabelFrame(self, text="联动规则", font=("Microsoft YaHei", 10), bg="white", padx=12, pady=10)
        help_box.pack(fill="both", expand=True, padx=14, pady=(6, 14))
        txt = (
            "1. 本助手只关联 RenpyThief.exe 主进程，与具体游戏无关，所有游戏共用同一个词库。\n\n"
            "2. 汉化工具退出后，本助手几秒内自动关闭，不留任何后台进程。\n\n"
            "3. 已缓存句子命中本地词库直接返回中文，不消耗每日免费额度；\n"
            "   未见过的新句子通过 RenpyThief 的 4090 AI 翻译并自动永久存入词库。\n\n"
            "4. 被注入过的游戏目录会自动生成【缓存版一键汉化.lnk】，下次直接双击即可。\n\n"
            "5. 汉化工具退出时会在关闭前自动把最新词库同步到各 Unity 游戏的 XUnity\n"
            "   离线翻译文件；之后不启动汉化工具、直接启动游戏 exe 也能离线显示中文。\n\n"
            "6. 关闭本窗口右上角 X 也会立即停止服务并退出。"
        )
        tk.Label(help_box, text=txt, justify="left", font=("Microsoft YaHei", 9), bg="white", fg="#333", anchor="nw").pack(fill="both", expand=True)

    def start_service(self):
        # Windows 独占端口绑定：真被其他程序占用时才切换端口，避免 SO_REUSEADDR 多进程抢同一端口
        import socket
        class ExclusiveServer(ThreadingHTTPServer):
            allow_reuse_address = False
            def server_bind(self):
                try:
                    import struct
                    self.socket.setsockopt(socket.SOL_SOCKET, -5, 1)  # SO_EXCLUSIVEADDRUSE on Windows
                except Exception:
                    pass
                super().server_bind()

        port = cache_proxy.PROXY_PORT
        for attempt in range(30):
            try:
                self.httpd = ExclusiveServer(("127.0.0.1", port), cache_proxy.ProxyHandler)
                cache_proxy.PROXY_PORT = port
                cache_proxy.STATE["proxy_port"] = port
                if port != 18991:
                    with open(cache_proxy.PORT_FILE, "w") as f:
                        f.write(str(port))
                elif os.path.exists(cache_proxy.PORT_FILE):
                    os.remove(cache_proxy.PORT_FILE)
                break
            except OSError:
                port += 1
        if self.httpd is None:
            messagebox.showerror("启动失败", "无法绑定本地中转端口，请关闭旧的缓存助手后重试。")
            os._exit(1)

        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

        self.worker_stop.clear()
        threading.Thread(target=self._embedded_worker, daemon=True).start()
        cache_proxy.log("内嵌中转站已启动于端口 %d" % cache_proxy.PROXY_PORT)

    def _embedded_worker(self):
        last_export = time.time()
        last_lnk_check = 0.0
        while not self.worker_stop.is_set():
            try:
                cache_proxy.capture_upstream_from_ini()
                cache_proxy.absorb_cache_file_once()
                if self.auto_guard:
                    cache_proxy.patch_config_ini("http://127.0.0.1:%d" % cache_proxy.PROXY_PORT)
                cache_proxy.refresh_cache_count()
                if time.time() - last_lnk_check > 5:
                    try:
                        cache_proxy.ensure_cache_shortcuts()
                    except Exception as e:
                        cache_proxy.log("自动建快捷方式异常: %r" % e)
                    last_lnk_check = time.time()
                if time.time() - last_export > 15:
                    cache_proxy.export_txt()
                    last_export = time.time()
            except Exception as e:
                cache_proxy.log("守护循环异常: %r" % e)
            time.sleep(0.8)

    def stop_service(self):
        self.worker_stop.set()
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None

    def on_close(self):
        # 退出前统一把词库同步到离线翻译文件，避免运行中与游戏/汉化工具写同一文件冲突
        try:
            cache_proxy.sync_offline_translations()
        except Exception as e:
            cache_proxy.log("退出前同步离线翻译文件异常: %r" % e)
        self.stop_service()
        try:
            self.destroy()
        except Exception:
            pass
        os._exit(0)

    def export_txt(self):
        n = cache_proxy.export_txt()
        messagebox.showinfo("导出成功", f"已导出 {n} 条译文到：\n{cache_proxy.TXT_EXPORT_PATH}")

    def import_txt(self):
        fp = filedialog.askopenfilename(filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")])
        if not fp:
            return
        count = 0
        with open(fp, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                p = cache_proxy.parse_xunity_line(line)
                if p and p[0] and p[1]:
                    cache_proxy.save_translation(p[0], p[1], origin="import")
                    count += 1
        cache_proxy.export_txt()
        messagebox.showinfo("导入成功", f"成功导入 {count} 条译文！")

    def sync_offline_now(self):
        paths = cache_proxy.sync_offline_translations()
        if paths:
            messagebox.showinfo("同步完成", "已同步 %d 个游戏的离线翻译文件：\n%s" % (len(paths), "\n".join(paths)))
        else:
            messagebox.showinfo("同步完成", "离线翻译文件已是最新，无需更新。")

    def _ui_loop(self):
        if self.httpd is not None:
            self.lbl_status.config(text=f"服务状态：✔ 正在运行 (端口 {cache_proxy.PROXY_PORT}，单进程)", fg="#16a34a")
            up = cache_proxy.STATE.get("upstream_base") or "未连接（缓存句可翻，新句由 RenpyThief 提供）"
            self.lbl_upstream.config(text=f"上游 4090 服务：{up}")
            self.lbl_stats.config(text=f"通用词库：{cache_proxy.STATE.get('cached_count', 0)} 条（所有游戏共享）")
            self.lbl_hit.config(text=f"本次运行：命中缓存（免费） {cache_proxy.STATE.get('hits', 0)} 次  |  请求 AI（扣额度） {cache_proxy.STATE.get('misses', 0)} 次")
            n_targets = cache_proxy.STATE.get('offline_targets', 0)
            self.lbl_offline.config(text=f"离线翻译同步：已覆盖 {n_targets} 个 Unity 游戏（BepInEx\\Translation\\zh\\Text）")
        self.after(1500, self._ui_loop)

    def _watch_loop(self):
        if renpy_running():
            self._missing_count = 0
        else:
            self._missing_count += 1
            if self._missing_count == 1:
                # 汉化工具刚退出：利用关闭前缓冲时间做最终离线同步（内容无变化不会重复写盘）
                try:
                    cache_proxy.sync_offline_translations()
                except Exception as e:
                    cache_proxy.log("退出缓冲期同步离线翻译文件异常: %r" % e)
            if self._missing_count >= 3:  # 约 6 秒未检测到主进程即自动关闭
                cache_proxy.log("RenpyThief.exe 已退出，缓存助手自动关闭。")
                self.on_close()
                return
        self.after(2000, self._watch_loop)


if __name__ == "__main__":
    App().mainloop()
