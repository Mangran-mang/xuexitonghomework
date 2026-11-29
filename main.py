"""单入口分发器：同一个 exe 跑三种模式。

   想不通一键作业与考试.exe                   → 配置面板
   想不通一键作业与考试.exe --run-hw           → 刷作业（内部，由面板拉起）
   想不通一键作业与考试.exe --run-exam <参数>  → 刷考试（内部，由面板拉起）

为什么用 runpy 而不是 import：
两个子脚本都是「模块级干重活」的写法（一进来就 sys.stdout = PrintToFile(...)），
import 的话会立刻生效并抢走面板的输出。runpy.run_path(..., run_name="__main__")
相当于在独立进程里跑一次 python 脚本，行为和原来双击 exe 完全一致，
所以那两个文件一行都不用改。

打包后 .py 放在 _internal/scripts/ 下（见 spec 的 datas），
开发时就在项目根目录，两边都能跑。
"""

import os
import runpy
import sys


def _declare_deps():
    """只为打包工具存在，永远不会被调用。

    main.py 是用 runpy 动态执行子脚本的，PyInstaller 静态分析只看得到
    main.py 自己的 import，看不到子脚本里的 selenium / openai / requests，
    结果就是打出来的包一跑就 ModuleNotFoundError。
    把这些 import 写在函数体里，PyInstaller 会扫描字节码把它们收进去，
    而运行时因为函数不执行，不会多加载任何东西。
    """
    import customtkinter  # noqa: F401
    import openai  # noqa: F401
    import requests  # noqa: F401
    import selenium  # noqa: F401


def _app_dir():
    """exe 所在目录（打包后）；开发时是项目目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _scripts_dir():
    """三个 py 放哪：打包后在 _MEIPASS/scripts，开发时在项目根目录。"""
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", _app_dir())
        return os.path.join(base, "scripts")
    return _app_dir()


def _run(script_name: str) -> None:
    path = os.path.join(_scripts_dir(), script_name)
    if not os.path.exists(path):
        print(f"❌ 找不到子脚本：{path}")
        sys.exit(1)
    # 让子脚本能 import 同目录的 ai_deepseek
    scripts = _scripts_dir()
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    runpy.run_path(path, run_name="__main__")


def main() -> None:
    argv = sys.argv[1:]

    if "--run-hw" in argv:
        sys.argv.remove("--run-hw")
        _run("想不通一键刷作业.py")
    elif "--run-exam" in argv:
        sys.argv.remove("--run-exam")
        _run("想不通刷当前考试.py")
    else:
        _run("想不通配置面板.py")


if __name__ == "__main__":
    main()
