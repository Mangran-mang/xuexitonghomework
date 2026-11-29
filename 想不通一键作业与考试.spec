# -*- mode: python ; coding: utf-8 -*-
"""单体版打包配置（文件夹模式 / onedir）。

一个主程序「想不通一键作业与考试.exe」承载三种模式：
  无参数        → 配置面板
  --run-hw      → 刷作业
  --run-exam    → 刷考试
依赖只打一份，比原来三个 onefile 各带一套省 200MB 左右；
onedir 不用解压，启动 1~2 秒（onefile 每次要 15 秒）。

注意：selenium / openai / requests 不在 main.py 里直接 import，
靠 main.py 里的 _declare_deps() 让静态分析收集到，别删那个函数。
"""

from PyInstaller.utils.hooks import collect_all

datas = []
binaries = []
hiddenimports = []

# 这四个包必须整包收集：
# main.py 只用 runpy 动态执行子脚本，静态分析看不到子模块依赖。
# 只写 import selenium 的话，selenium.webdriver.edge 这类子模块不会被收进来，
# 打出来的包一跑就 ModuleNotFoundError（实测踩过）。
for pkg in ('customtkinter', 'selenium', 'openai', 'requests'):
    tmp_ret = collect_all(pkg)
    datas += tmp_ret[0]
    binaries += tmp_ret[1]
    hiddenimports += tmp_ret[2]

# 四个 py 以源码形式带进 _internal/scripts/，由 main.py 用 runpy 分发
for f in (
    '想不通配置面板.py',
    '想不通一键刷作业.py',
    '想不通刷当前考试.py',
    'ai_deepseek.py',
):
    datas.append((f, 'scripts'))

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='想不通一键作业与考试',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='想不通一键作业与考试',
)
