# -*- coding: utf-8 -*-
"""打包翻译缓存助手为免 Python 的便携分发 ZIP（输出到 release/ 目录）"""
import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))

README_TXT = """翻译缓存助手 - 缓存版快捷方式（不修改原版工具、不怕更新）
====================================================

【安装方法（给别的电脑用）】
1. 对方先下载并解压好原版“游戏一键汉化工具 (RenpyThief)”。
2. 将本压缩包里的【翻译缓存助手】整个文件夹解压到对方的汉化工具根目录下，
   确保路径形如：<汉化工具目录>\\翻译缓存助手\\GameLauncher.exe
   （本方案完全不改动官方 RenpyThief.exe，因此工具自动更新永远不会失效！）

【专属快捷方式在哪？怎么生成？】
1) 正常通过汉化工具注入一次游戏（或用工具目录里“为游戏生成桌面图标.bat”建桌面图标双击）。
2) 只要游戏被注入过（目录里出现 BepInEx 翻译配置），缓存助手就会自动在游戏 EXE
   所在文件夹里生成一个【缓存版一键汉化.lnk】快捷方式（带游戏原图标）。
   它和官方生成的【启动游戏一键汉化工具.exe】放在同一个文件夹里，名字不同、绝不冲突。
3) 以后想玩这款游戏，直接双击游戏文件夹里的【缓存版一键汉化.lnk】即可。

【双击缓存版快捷方式会发生什么】
  1) 自动拉起本地翻译缓存助手；
  2) 自动启动原版汉化工具并把游戏送入注入流程（无需手动拖入 EXE）；
  3) 在工具弹出的紫色提示框上自己点一下【确定】，游戏自动重启并完成汉化。
关闭汉化工具后，缓存助手会在几秒内自动退出，后台零残留。

【其他】
- 不需要对方电脑安装 Python（已打包为独立程序）。
- 端口 18991 若被其他程序占用会自动切换到空闲端口并同步给游戏。
- 已缓存句子命中本地词库直接返回中文、不消耗每日免费额度；新句子走原版 4090 AI 翻译并存词库。
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", default="v1.0.0", help="版本号，例如 v1.0.0")
    ap.add_argument("--skip-build", action="store_true", help="不重新 PyInstaller 编译，直接复用现有 app/")
    args = ap.parse_args()

    app_dir = os.path.join(ROOT, "app")
    if not args.skip_build:
        if os.path.isdir(app_dir):
            shutil.rmtree(app_dir)
        subprocess.check_call([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
            "--windowed", "--onedir", "--name", "翻译缓存助手",
            "--icon", os.path.join(ROOT, "app.ico"),
            os.path.join(ROOT, "cache_manager.pyw"),
        ], cwd=ROOT)
        shutil.move(os.path.join(ROOT, "dist", "翻译缓存助手"), app_dir)
        shutil.rmtree(os.path.join(ROOT, "build"), ignore_errors=True)
        if os.path.exists(os.path.join(ROOT, "翻译缓存助手.spec")):
            os.remove(os.path.join(ROOT, "翻译缓存助手.spec"))

    out_dir = os.path.join(ROOT, "release")
    os.makedirs(out_dir, exist_ok=True)
    zip_path = os.path.join(out_dir, "RenpyThief-Cache-Helper-%s.zip" % args.version)
    if os.path.exists(zip_path):
        os.remove(zip_path)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in ["GameLauncher.exe", "gen_link.ps1", "为游戏生成桌面图标.bat",
                  "cache_manager.pyw", "cache_proxy.py", "README.md", "LICENSE"]:
            p = os.path.join(ROOT, f)
            if os.path.exists(p):
                z.write(p, "翻译缓存助手/" + f)
        for root, _, files in os.walk(app_dir):
            for f in files:
                full = os.path.join(root, f)
                rel = os.path.relpath(full, ROOT).replace(os.sep, "/")
                z.write(full, "翻译缓存助手/" + rel)

        # Export clean DB snapshot from current preferred table (or empty schema)
        db_src = os.path.join(ROOT, "data", "translations.db")
        fd, tmp_db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(tmp_db)
        if os.path.exists(db_src):
            c1 = sqlite3.connect(db_src)
            c2 = sqlite3.connect(tmp_db)
            c1.backup(c2)
            c2.close()
            c1.close()
        else:
            c2 = sqlite3.connect(tmp_db)
            c2.execute("CREATE TABLE translations (src TEXT NOT NULL, dst TEXT NOT NULL, source TEXT DEFAULT 'proxy', updated_at TEXT DEFAULT '', PRIMARY KEY (src, dst))")
            c2.execute("CREATE TABLE preferred (src TEXT PRIMARY KEY, dst TEXT NOT NULL)")
            c2.commit()
            c2.close()
        z.write(tmp_db, "翻译缓存助手/data/translations.db")
        os.remove(tmp_db)
        z.writestr("翻译缓存助手/使用说明.txt", README_TXT.encode("utf-8-sig"))

    print("Package created:", zip_path, "size:", os.path.getsize(zip_path))


if __name__ == "__main__":
    main()
