"""学习通一键刷作业 · 配置面板

页签一「一键刷作业」：填写账号 / 密码 / 课程名，保存后自动登录刷未交作业。
页签二「刷当前考试」：接管你手动打开的考试答题页面，AI 自动作答当前页所有题目。
配置统一保存到「想不通账号信息.txt」，格式与原有脚本完全兼容。
"""

import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from tkinter import messagebox

try:
    import customtkinter as ctk
except ImportError:
    try:
        import tkinter as tk

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "缺少依赖", "未安装 customtkinter，请先执行：\n\npip install customtkinter"
        )
    except Exception:
        print("未安装 customtkinter，请先执行: pip install customtkinter")
    sys.exit(1)


# ─────────────────────────────────────────────
# 声明 DPI 感知，必须在创建任何窗口之前。
#
# 不声明的话，Windows 在 150% 缩放的屏幕上会把整个窗口再放大 1.5 倍：
# geometry("980x967") 实际渲染成 1470x1450，而屏幕只有 1707x1067 ——
# 窗口底部直接顶到屏幕外面，日志区就被裁没了（这就是「日志看不到」的真凶）。
# 声明之后 Tk 的坐标就是真实像素，customtkinter 自己的缩放不会和系统叠加。
# ─────────────────────────────────────────────
if sys.platform.startswith("win"):
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_DPI_AWARE
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


# ─────────────────────────────────────────────
# 路径与配置文件读写（兼容 PyInstaller 打包环境）
# ─────────────────────────────────────────────
BASE_DIR = (
    os.path.dirname(sys.executable)
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
CONFIG_FILE = "想不通账号信息.txt"
HW_SCRIPT = "想不通一键刷作业.py"
EXAM_SCRIPT = "想不通刷当前考试.py"

# 模型名 / 接口地址的预设从 ai_deepseek 读，避免两处各写一份；读不到就本地兜底
try:
    import ai_deepseek

    PRESETS = ai_deepseek.PRESETS
    DEFAULT_PRESET = ai_deepseek.DEFAULT_PRESET
except Exception:
    ai_deepseek = None
    PRESETS = {
        "DeepSeek": {
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash",
        }
    }
    DEFAULT_PRESET = "DeepSeek"

DEFAULT_MODEL = PRESETS[DEFAULT_PRESET]["model"]
DEFAULT_BASE_URL = PRESETS[DEFAULT_PRESET]["base_url"]

# 配置文件字段顺序（新建文件时按这个顺序写）
TEMPLATE_LINES = [
    "注：不要修改原有文字，要刷的课程之间要用英文逗号隔开",
    "账号:",
    "密码:",
    "要刷的课程名:",
    "API:",
    "模型:",
    "接口地址:",
    "====================================",
    "上面原有的文字一个不要改，误触的话返回一下或者手动改回去就行",
    "注意你课程名中的大小写，程序是没问题的",
    "妥善保管你的API，不要公开给别人",
    "课程名字不需要特别全，比如你是分布式数据库，那你只要写分布式数，脚本会自己找到课程",
]

# (配置键, 文件前缀)——前缀匹配兼容中英文冒号
FIELD_PREFIXES = [
    ("zhanghao", "账号"),
    ("mima", "密码"),
    ("courses", "要刷的课程名"),
    ("api", "API"),
    ("model", "模型"),
    ("base_url", "接口地址"),
]

# 刷考试：带调试端口的独立 Edge
EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
EXAM_DEBUG_PORT = 9222
EXAM_USER_DATA_DIR = r"C:\EdgeTest"  # 独立数据目录，避免和日常使用的 Edge 冲突

# 停止信号文件：面板点「停止」写它，脚本轮询到就主动收尾
EXAM_STOP_FLAG = os.path.join(BASE_DIR, ".exam_stop")

EXAM_STEPS = (
    "① 启动 Edge → ② 自己点进考试、点「整卷预览」（验证码走人工）"
    " → ③ 填收尾时间点「开始答题」，脚本逐题填入，到点自动交卷"
)


def read_config():
    """从 txt 里读出现有配置，文件不存在返回 None。
    老文件没有模型/接口地址时，返回预设值（下拉框不空着）。"""
    path = os.path.join(BASE_DIR, CONFIG_FILE)
    if not os.path.exists(path):
        return None
    cfg = {key: "" for key, _ in FIELD_PREFIXES}
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f.read().splitlines():
            for key, prefix in FIELD_PREFIXES:
                if line.startswith(prefix + ":") or line.startswith(prefix + "："):
                    cfg[key] = line[len(prefix) + 1:].strip()
                    break
    cfg["model"] = cfg["model"] or DEFAULT_MODEL
    cfg["base_url"] = cfg["base_url"] or DEFAULT_BASE_URL
    return cfg


def write_config(zhanghao: str, mima: str, courses: str, api: str,
                 model: str = "", base_url: str = ""):
    """写回 txt：已有文件只替换对应前缀的行，其余文字原样保留；没有则用模板新建。
    老文件缺少「模型」「接口地址」两行时，自动补在最后一个配置行后面。"""
    path = os.path.join(BASE_DIR, CONFIG_FILE)
    values = {
        "账号": zhanghao,
        "密码": mima,
        "要刷的课程名": courses,
        "API": api,
        "模型": model or DEFAULT_MODEL,
        "接口地址": base_url or DEFAULT_BASE_URL,
    }

    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    else:
        lines = list(TEMPLATE_LINES)

    new_lines, replaced, last_cfg_idx = [], set(), -1
    for line in lines:
        hit = next(
            (
                prefix for _, prefix in FIELD_PREFIXES
                if prefix not in replaced
                and (
                    line.startswith(prefix + ":") or line.startswith(prefix + "：")
                )
            ),
            None,
        )
        if hit:
            new_lines.append(f"{hit}:{values[hit]}")
            replaced.add(hit)
            last_cfg_idx = len(new_lines) - 1
        else:
            new_lines.append(line)

    missing = [prefix for _, prefix in FIELD_PREFIXES if prefix not in replaced]
    if missing:
        if last_cfg_idx < 0:
            last_cfg_idx = 0
        for offset, prefix in enumerate(missing):
            new_lines.insert(last_cfg_idx + 1 + offset, f"{prefix}:{values[prefix]}")

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(new_lines) + "\n")


# ─────────────────────────────────────────────
# 配置面板界面
# ─────────────────────────────────────────────
class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("学习通一键刷作业 · 配置面板")
        # 按真实 DPI 算：声明过 DPI 感知后，winfo_screenwidth 就是物理像素，
        # 而 geometry() 收到的值会被 customtkinter 乘上缩放比，所以要先除掉。
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        try:
            scale = (self.winfo_fpixels("1i") / 96.0) or 1.0
        except Exception:
            scale = 1.0
        w = int(min(1020, max(760, (sw - 80) / scale)))
        h = int(min(1060, max(820, (sh - 140) / scale)))
        # 显式给位置：CTk 默认居中是按逻辑尺寸算的，实际渲染被放大后
        # 底部会跑到屏幕外面（日志区就这么被裁掉的）。贴左上留点边距最稳。
        self.geometry(f"{w}x{h}+16+8")
        self.minsize(700, 700)

        self.hw_proc = None
        self.exam_proc = None
        self.log_queue = queue.Queue()

        self._build_ui()
        self._load_config()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_log)

    # ---------- 界面布局 ----------
    def _build_ui(self):
        # 左右分栏：左边功能设置，右边独立日志（纵向撑满，能看二十多行）
        # 右列给 minsize：否则左边按钮/输入框的请求宽度会把日志挤成一条竖线
        self.grid_columnconfigure(0, weight=5, minsize=620)
        self.grid_columnconfigure(1, weight=4, minsize=500)
        self.grid_rowconfigure(2, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=20, pady=(16, 6))
        ctk.CTkLabel(
            header, text="学习通一键刷作业", font=("Microsoft YaHei UI", 22, "bold")
        ).pack(anchor="w")
        ctk.CTkLabel(
            header,
            text="「一键刷作业」自动登录刷未交作业；「刷当前考试」接管你手动打开的答题页面。"
                 "配置保存在 想不通账号信息.txt，与原脚本完全兼容。",
            font=("Microsoft YaHei UI", 12),
            text_color="gray65",
            wraplength=1000,
            justify="left",
        ).pack(anchor="w", pady=(2, 0))
        ctk.CTkLabel(
            header,
            text="如果你节省下的时间只是去玩游戏，那这个脚本的存在就是错的",
            font=("Microsoft YaHei UI", 13, "italic"),
            text_color="#c9975c",
        ).pack(anchor="w", pady=(6, 0))

        # API Key + 模型名 + 接口地址（两个功能共用）
        api_frame = ctk.CTkFrame(self)
        api_frame.grid(row=1, column=0, columnspan=2, sticky="ew", padx=20, pady=8)
        api_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            api_frame, text="API Key", font=("Microsoft YaHei UI", 13, "bold")
        ).grid(row=0, column=0, padx=(14, 6), pady=(12, 6), sticky="w")
        self.api_entry = ctk.CTkEntry(
            api_frame, placeholder_text="sk-...", show="•", height=36
        )
        self.api_entry.grid(row=0, column=1, sticky="ew", padx=(0, 10), pady=(12, 6))
        self.api_switch = ctk.CTkSwitch(
            api_frame, text="显示", width=64, command=self._toggle_api
        )
        self.api_switch.grid(row=0, column=2, padx=(0, 8), pady=(12, 6))
        self.test_btn = ctk.CTkButton(
            api_frame, text="测试", width=64, height=32, command=self._test_api
        )
        self.test_btn.grid(row=0, column=3, padx=(0, 14), pady=(12, 6))

        # 预设：选一次就把模型名和接口地址填好，再手动改也行
        ctk.CTkLabel(api_frame, text="预设").grid(
            row=1, column=0, padx=(14, 6), pady=6, sticky="w"
        )
        self.preset_combo = ctk.CTkComboBox(
            api_frame,
            values=list(PRESETS.keys()),
            width=170,
            height=32,
            state="readonly",
            command=self._apply_preset,
        )
        self.preset_combo.set(DEFAULT_PRESET)
        self.preset_combo.grid(row=1, column=1, sticky="w", padx=(0, 10), pady=6)
        ctk.CTkLabel(
            api_frame,
            text="换其他 OpenAI 兼容服务时，直接改下面两栏即可",
            font=("Microsoft YaHei UI", 11),
            text_color="gray60",
        ).grid(row=1, column=2, columnspan=2, sticky="w", padx=(0, 14), pady=6)

        ctk.CTkLabel(api_frame, text="模型").grid(
            row=2, column=0, padx=(14, 6), pady=6, sticky="w"
        )
        self.model_entry = ctk.CTkEntry(
            api_frame, placeholder_text=DEFAULT_MODEL, height=34
        )
        self.model_entry.grid(
            row=2, column=1, columnspan=3, sticky="ew", padx=(0, 14), pady=6
        )

        ctk.CTkLabel(api_frame, text="接口地址").grid(
            row=3, column=0, padx=(14, 6), pady=(6, 12), sticky="w"
        )
        self.url_entry = ctk.CTkEntry(
            api_frame, placeholder_text=DEFAULT_BASE_URL, height=34
        )
        self.url_entry.grid(
            row=3, column=1, columnspan=3, sticky="ew", padx=(0, 14), pady=(6, 12)
        )

        # 左列：两个功能页签
        self.tabview = ctk.CTkTabview(self, command=self._on_tab_changed)
        self.tabview.grid(row=2, column=0, sticky="nsew", padx=(20, 8), pady=8)
        try:
            self.tabview.segmented_button.configure(font=("Microsoft YaHei UI", 13))
        except Exception:
            pass
        tab_hw = self.tabview.add("一键刷作业")
        tab_exam = self.tabview.add("刷当前考试")
        self._build_hw_tab(tab_hw)
        self._build_exam_tab(tab_exam)
        try:
            self.tabview.configure(command=self._on_tab_changed)
        except Exception:
            pass

        # 右列：独立日志面板
        self._build_log_panel()

        # 状态栏
        self.status_label = ctk.CTkLabel(
            self, text="就绪", anchor="w", font=("Microsoft YaHei UI", 12), text_color="gray65"
        )
        self.status_label.grid(
            row=3, column=0, columnspan=2, sticky="ew", padx=22, pady=(0, 10)
        )

    def _build_hw_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)  # 课程名输入框吃掉剩余高度

        # 账号 / 密码
        info = ctk.CTkFrame(tab)
        info.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 6))
        info.grid_columnconfigure(1, weight=1)
        info.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(info, text="账号").grid(row=0, column=0, padx=(14, 6), pady=12)
        self.account_entry = ctk.CTkEntry(info, placeholder_text="手机号", height=36)
        self.account_entry.grid(row=0, column=1, sticky="ew", padx=(0, 14), pady=12)

        ctk.CTkLabel(info, text="密码").grid(row=0, column=2, padx=(0, 6), pady=12)
        self.password_entry = ctk.CTkEntry(info, placeholder_text="密码", show="•", height=36)
        self.password_entry.grid(row=0, column=3, sticky="ew", padx=(0, 10), pady=12)
        self.password_switch = ctk.CTkSwitch(
            info, text="显示", width=64, command=self._toggle_password
        )
        self.password_switch.grid(row=0, column=4, padx=(0, 14))

        # 课程名
        course_frame = ctk.CTkFrame(tab)
        course_frame.grid(row=1, column=0, sticky="nsew", padx=14, pady=6)
        course_frame.grid_columnconfigure(0, weight=1)
        course_frame.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(
            course_frame, text="要刷的课程名（每行一个）", font=("Microsoft YaHei UI", 13, "bold")
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 2))
        self.course_box = ctk.CTkTextbox(course_frame, height=88, font=("Microsoft YaHei UI", 13))
        self.course_box.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 4))
        ctk.CTkLabel(
            course_frame,
            text="不用写全名，能对上就行，例如「操作系统」；保存时自动转成英文逗号分隔。",
            font=("Microsoft YaHei UI", 11),
            text_color="gray60",
        ).grid(row=2, column=0, sticky="w", padx=14, pady=(0, 10))

        # 操作按钮
        btns = ctk.CTkFrame(tab, fg_color="transparent")
        btns.grid(row=2, column=0, sticky="ew", padx=14, pady=(6, 4))
        btns.grid_columnconfigure((0, 1, 2), weight=1, uniform="hwbtn")
        self.save_btn = ctk.CTkButton(btns, text="保存配置", height=40, command=self._save_config)
        self.save_btn.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.hw_run_btn = ctk.CTkButton(
            btns, text="启动刷作业", height=40,
            fg_color="#2fa572", hover_color="#1a7a4d", command=self._start_hw,
        )
        self.hw_run_btn.grid(row=0, column=1, sticky="ew", padx=6)
        self.hw_stop_btn = ctk.CTkButton(
            btns, text="停止", height=40,
            fg_color="#b34141", hover_color="#7c2a2a",
            state="disabled", command=self._stop_hw,
        )
        self.hw_stop_btn.grid(row=0, column=2, sticky="ew", padx=(6, 0))

    def _build_exam_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)

        # 步骤压成一行灰字：原来单独一个「使用步骤」框占了 130px，
        # 直接把日志区挤成三行高。详细信息在 使用说明.txt 里。
        ctk.CTkLabel(
            tab,
            text=EXAM_STEPS,
            justify="left",
            anchor="w",
            font=("Microsoft YaHei UI", 12),
            text_color="gray70",
            wraplength=680,
        ).grid(row=0, column=0, sticky="w", padx=28, pady=(12, 2))

        # 自动收尾设置
        auto = ctk.CTkFrame(tab)
        auto.grid(row=1, column=0, sticky="ew", padx=14, pady=(6, 4))
        auto.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            auto, text="考试设置", font=("Microsoft YaHei UI", 13, "bold")
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 4), columnspan=3)

        ctk.CTkLabel(auto, text="多少分钟后收尾").grid(
            row=1, column=0, padx=(14, 6), pady=4, sticky="w"
        )
        self.submit_after_entry = ctk.CTkEntry(
            auto, width=72, height=32, placeholder_text="0"
        )
        self.submit_after_entry.insert(0, "0")
        self.submit_after_entry.grid(row=1, column=1, sticky="w", pady=4)
        ctk.CTkLabel(
            auto,
            text="0 = 不限时；从进入答题页开始计时",
            font=("Microsoft YaHei UI", 11),
            text_color="gray60",
        ).grid(row=1, column=2, sticky="w", padx=(8, 14), pady=4)

        ctk.CTkLabel(auto, text="考试名称").grid(
            row=2, column=0, padx=(14, 6), pady=4, sticky="w"
        )
        self.exam_name_entry = ctk.CTkEntry(
            auto, height=32, placeholder_text="自动模式才用；手动进入时可以不填"
        )
        self.exam_name_entry.grid(
            row=2, column=1, columnspan=2, sticky="ew", padx=(0, 14), pady=4
        )

        self.manual_enter_switch = ctk.CTkCheckBox(
            auto,
            text="手动进入考试（推荐：考试入口有人机验证，脚本只等待、不点考试列表）",
            font=("Microsoft YaHei UI", 12),
        )
        self.manual_enter_switch.select()
        self.manual_enter_switch.grid(
            row=3, column=0, columnspan=3, sticky="w", padx=14, pady=(8, 4)
        )

        self.auto_submit_switch = ctk.CTkCheckBox(
            auto,
            text="到点后自动点交卷（不勾＝只补空题并提醒，由你手动交）",
            font=("Microsoft YaHei UI", 12),
            command=self._sync_submit_when,
        )
        self.auto_submit_switch.grid(
            row=4, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 2)
        )

        self.deadline_submit_switch = ctk.CTkCheckBox(
            auto,
            text="严格等到设定时间再交（不勾＝答完立刻交）",
            font=("Microsoft YaHei UI", 12),
        )
        self.deadline_submit_switch.select()
        self.deadline_submit_switch.grid(
            row=5, column=0, columnspan=3, sticky="w", padx=14, pady=(0, 12)
        )
        self._sync_submit_when()

        btns = ctk.CTkFrame(tab, fg_color="transparent")
        btns.grid(row=2, column=0, sticky="ew", padx=14, pady=(6, 4))
        btns.grid_columnconfigure((0, 1, 2), weight=1, uniform="exbtn")
        self.edge_btn = ctk.CTkButton(
            btns, text="启动考试模式 Edge", height=40, command=self._launch_exam_edge
        )
        self.edge_btn.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.exam_btn = ctk.CTkButton(
            btns, text="开始答题", height=40,
            fg_color="#2fa572", hover_color="#1a7a4d", command=self._start_exam,
        )
        self.exam_btn.grid(row=0, column=1, sticky="ew", padx=6)
        self.exam_stop_btn = ctk.CTkButton(
            btns, text="停止", height=40,
            fg_color="#b34141", hover_color="#7c2a2a",
            state="disabled", command=self._stop_exam,
        )
        self.exam_stop_btn.grid(row=0, column=2, sticky="ew", padx=(6, 0))

    def _build_log_panel(self):
        """右列固定日志区。

        两个页签各一个文本框，叠在同一格里，按页签切换显示 ——
        这样日志区能纵向撑满窗口，不再被设置项挤成三行。
        """
        panel = ctk.CTkFrame(self)
        panel.grid(row=2, column=1, sticky="nsew", padx=(8, 20), pady=8)
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(1, weight=1)

        bar = ctk.CTkFrame(panel, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        ctk.CTkLabel(
            bar, text="运行日志", font=("Microsoft YaHei UI", 13, "bold")
        ).pack(side="left")
        ctk.CTkButton(
            bar, text="清空", width=56, height=26,
            fg_color="gray40", hover_color="gray30", command=self._clear_log,
        ).pack(side="right")

        self.hw_log = ctk.CTkTextbox(
            panel, font=("Microsoft YaHei UI", 12), wrap="word"
        )
        self.hw_log.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))

        self.exam_log = ctk.CTkTextbox(
            panel, font=("Microsoft YaHei UI", 12), wrap="word"
        )
        self.exam_log.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
        self.exam_log.grid_remove()  # 默认显示「一键刷作业」那份

        for box in (self.hw_log, self.exam_log):
            box.configure(state="disabled")

    def _on_tab_changed(self):
        """切页签时切换右列显示哪个日志框。"""
        try:
            current = self.tabview.get()
        except Exception:
            return
        if current == "一键刷作业":
            self.exam_log.grid_remove()
            self.hw_log.grid()
        else:
            self.hw_log.grid_remove()
            self.exam_log.grid()

    def _clear_log(self):
        try:
            current = self.tabview.get()
        except Exception:
            current = "一键刷作业"
        box = self.hw_log if current == "一键刷作业" else self.exam_log
        box.configure(state="normal")
        box.delete("1.0", "end")
        box.configure(state="disabled")

    def _sync_submit_when(self):
        """没开「自动点交卷」时，「严格等到设定时间」没有意义，灰掉。"""
        state = "normal" if self.auto_submit_switch.get() else "disabled"
        try:
            self.deadline_submit_switch.configure(state=state)
        except Exception:
            pass

    def _make_log_area(self, parent, row: int):
        """已弃用：日志区改到右列独立的 _build_log_panel()。保留空壳防止旧引用报错。"""
        return None

    # ---------- 小工具 ----------
    def _set_status(self, text: str):
        self.status_label.configure(text=text)

    def _append_to(self, box, text: str):
        box.configure(state="normal")
        box.insert("end", text + "\n")
        box.see("end")
        box.configure(state="disabled")

    def _toggle_password(self):
        self.password_entry.configure(show="" if self.password_switch.get() else "•")

    def _toggle_api(self):
        self.api_entry.configure(show="" if self.api_switch.get() else "•")

    def _apply_preset(self, name: str):
        """选中预设后把模型名和接口地址填进输入框（仍可手动改）。"""
        preset = PRESETS.get(name)
        if not preset:
            return
        self.model_entry.delete(0, "end")
        self.model_entry.insert(0, preset["model"])
        self.url_entry.delete(0, "end")
        self.url_entry.insert(0, preset["base_url"])
        self._set_status(f"已套用预设：{name}")

    def _poll_log(self):
        try:
            while True:
                kind, payload = self.log_queue.get_nowait()
                if kind == "api_result":
                    ok, msg = payload
                    self.test_btn.configure(state="normal", text="测试")
                    self._append_to(self.hw_log, ("✅ " if ok else "❌ ") + msg)
                    self._set_status(msg)
                elif kind == "hw_end":
                    self._append_to(self.hw_log, f"—— 脚本已退出，退出码 {payload} ——")
                    self.hw_run_btn.configure(state="normal")
                    self.hw_stop_btn.configure(state="disabled")
                    self._set_status(f"刷作业脚本已退出（退出码 {payload}）")
                elif kind == "exam_end":
                    self._append_to(self.exam_log, f"—— 答题脚本已退出，退出码 {payload} ——")
                    self.exam_btn.configure(state="normal")
                    self.exam_stop_btn.configure(state="disabled")
                    self._set_status("刷考试已结束，请在浏览器里检查答案并手动提交")
                elif kind == "exam" and payload.startswith("@@EXAM_DONE@@"):
                    # 脚本发的结束标记：把面板提到最前面 + 弹提示
                    submitted = payload.strip().endswith("1")
                    self.after(100, lambda s=submitted: self._alert_user(s))
                elif kind.startswith("hw"):
                    self._append_to(self.hw_log, payload)
                elif kind.startswith("exam"):
                    self._append_to(self.exam_log, payload)
        except queue.Empty:
            pass
        self.after(100, self._poll_log)

    def _alert_user(self, submitted: bool):
        """答题结束时把人叫回来：置顶窗口 + 弹提示 + 状态栏。"""
        try:
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.after(2000, lambda: self.attributes("-topmost", False))
        except Exception:
            pass

        self._set_status("⏰ 答题已结束，等你检查/交卷")
        if submitted:
            msg = "已自动点交卷！\n\n请立刻到浏览器确认页面显示「已提交」。"
        else:
            msg = "答题流程已结束，空题也补过了。\n\n请到浏览器里检查一遍答案，然后手动点交卷。"
        messagebox.showinfo("答题结束", msg)

    # ---------- 读取 / 保存 ----------
    def _load_config(self):
        cfg = read_config()
        if cfg is None:
            self._append_to(self.hw_log, "未找到「想不通账号信息.txt」，保存时会自动生成新文件。")
            self._set_status("就绪（新配置）")
            return
        self.account_entry.insert(0, cfg["zhanghao"])
        self.password_entry.insert(0, cfg["mima"])
        self.api_entry.insert(0, cfg["api"])
        self.model_entry.insert(0, cfg["model"])
        self.url_entry.insert(0, cfg["base_url"])
        for name in cfg["courses"].split(","):
            name = name.strip()
            if name:
                self.course_box.insert("end", name + "\n")
        self._append_to(self.hw_log, "已从「想不通账号信息.txt」读取现有配置。")
        self._set_status("已读取现有配置")

    def _collect_fields(self):
        courses = self.course_box.get("1.0", "end").replace("，", ",")
        names = [line.strip() for line in courses.splitlines() if line.strip()]
        model = self.model_entry.get().strip() or DEFAULT_MODEL
        base_url = (self.url_entry.get().strip() or DEFAULT_BASE_URL).rstrip("/")
        return (
            self.account_entry.get().strip(),
            self.password_entry.get().strip(),
            ",".join(names),
            self.api_entry.get().strip(),
            model,
            base_url,
            len(names),
        )

    def _save_config(self, mode: str = "hw") -> bool:
        zhanghao, mima, courses, api, model, base_url, course_count = self._collect_fields()
        if mode == "hw":
            if not zhanghao or not mima or not api:
                messagebox.showwarning("信息不完整", "账号、密码、API Key 都不能为空。")
                return False
            if course_count == 0 and not messagebox.askyesno(
                "课程为空", "没有填写任何课程名，确定仍要保存吗？"
            ):
                return False
        else:
            if not api:
                messagebox.showwarning("缺少 API Key", "刷考试至少需要填写 API Key。")
                return False
        write_config(zhanghao, mima, courses, api, model, base_url)
        self._append_to(
            self.hw_log, f"已保存：账号 {zhanghao}，课程 [{courses}]\n模型 {model}｜接口 {base_url}"
        )
        self._set_status("✅ 已保存到 想不通账号信息.txt")
        return True

    # ---------- API 测试 ----------
    def _test_api(self):
        api = self.api_entry.get().strip()
        if not api:
            messagebox.showwarning("缺少 API Key", "请先填写 API Key。")
            return
        model = self.model_entry.get().strip() or DEFAULT_MODEL
        base_url = (self.url_entry.get().strip() or DEFAULT_BASE_URL).rstrip("/")
        self.test_btn.configure(state="disabled", text="测试中")

        def work():
            ok, msg = False, ""
            try:
                if ai_deepseek is not None:
                    text = ai_deepseek.OpenDeepSeek(
                        api, model=model, base_url=base_url
                    ).ping()
                else:  # 极端情况：模块没打进包里，直接用 openai 兜底
                    from openai import OpenAI

                    client = OpenAI(api_key=api, base_url=base_url)
                    resp = client.chat.completions.create(
                        model=model,
                        max_tokens=8,
                        timeout=20,
                        messages=[{"role": "user", "content": "请只回复：OK"}],
                    )
                    text = (resp.choices[0].message.content or "").strip()
                ok, msg = True, f"{model} 可用，模型回复：{text}"
            except Exception as e:
                msg = f"{model} 测试失败：{e}"
            self.log_queue.put(("api_result", (ok, msg)))

        threading.Thread(target=work, daemon=True).start()

    # ---------- 子进程通用逻辑 ----------
    # 子脚本 → 单体 exe 的模式标志
    SCRIPT_FLAGS = {
        "想不通一键刷作业.py": "--run-hw",
        "想不通刷当前考试.py": "--run-exam",
    }

    def _spawn(self, script_name: str, extra_args, kind: str):
        """启动子进程跑对应脚本，输出转发到日志区；失败返回 None。

        合并成单体后，子进程就是「再启动一次自己」加个模式标志：
        依赖只打一份（省 200MB 左右），同时保留进程隔离 —— 脚本崩了不影响面板。
        开发模式下走 python main.py + 同样的标志。
        """
        flag = self.SCRIPT_FLAGS.get(script_name, "")

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"

        if getattr(sys, "frozen", False):
            cmd = [sys.executable]
            label = os.path.basename(sys.executable)
        else:
            main_py = os.path.join(BASE_DIR, "main.py")
            if not os.path.exists(main_py):
                messagebox.showerror(
                    "找不到入口",
                    f"未找到 {main_py}\n请确认 main.py 和面板在同一个目录。",
                )
                return None
            cmd = [sys.executable, "-u", main_py]
            label = "main.py"

        if flag:
            cmd.append(flag)

        try:
            proc = subprocess.Popen(
                cmd + list(extra_args),
                cwd=BASE_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as e:
            messagebox.showerror("启动失败", str(e))
            return None

        self.log_queue.put(
            (kind, f"—— 已启动 {label} {flag}（PID {proc.pid}）——")
        )
        threading.Thread(target=self._reader, args=(proc, kind), daemon=True).start()
        return proc

    def _reader(self, proc, kind: str):
        if proc.stdout is None:
            self.log_queue.put((kind, "⚠ 子进程没有输出流，无法显示进度"))
            proc.wait()
            self.log_queue.put((kind + "_end", proc.returncode))
            return
        try:
            for line in iter(proc.stdout.readline, ""):
                self.log_queue.put((kind, line.rstrip("\r\n")))
        finally:
            proc.stdout.close()
            code = proc.wait()
            self.log_queue.put((kind + "_end", code))

    def _kill_tree(self, proc) -> None:
        """结束整个进程树。

        PyInstaller onefile 的 exe 是「引导父进程 + 干活子进程」两层，
        Popen.terminate() 只杀父进程，干活那个会变孤儿继续操作浏览器 ——
        这就是以前「点了停止，页面还在动/关不掉」的根因。
        taskkill /T 会连子进程和 msedgedriver.exe 一起收掉。
        """
        if not proc or proc.poll() is not None:
            return
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    # ---------- 刷作业 ----------
    def _start_hw(self):
        if self.hw_proc and self.hw_proc.poll() is None:
            return
        if not self._save_config("hw"):
            return
        proc = self._spawn(HW_SCRIPT, [], "hw")
        if proc is None:
            return
        self.hw_proc = proc
        self.hw_run_btn.configure(state="disabled")
        self.hw_stop_btn.configure(state="normal")
        self._set_status("刷作业脚本运行中…（启动约 1~2 秒，随后逐题刷新日志）")

    def _stop_hw(self):
        if self.hw_proc and self.hw_proc.poll() is None:
            if not messagebox.askyesno(
                "停止", "确定要停止刷作业脚本吗？\n（已经打开的 Edge 窗口可能需要手动关闭）"
            ):
                return
            self._kill_tree(self.hw_proc)
            self._append_to(self.hw_log, "⏹ 已结束刷作业进程（含子进程和驱动）")
            self._set_status("正在停止刷作业脚本…")

    # ---------- 刷考试 ----------
    def _edge_port_open(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", EXAM_DEBUG_PORT), timeout=0.5):
                return True
        except OSError:
            return False

    def _launch_exam_edge(self):
        if self._edge_port_open():
            self._append_to(self.exam_log, "检测到调试端口 9222 的 Edge 已在运行，无需重复启动。")
            self._set_status("考试模式 Edge 已在运行")
            return
        edge = next((p for p in EDGE_CANDIDATES if os.path.exists(p)), None) or shutil.which("msedge")
        if not edge:
            messagebox.showerror(
                "未找到 Edge",
                "没有找到 msedge.exe，请手动启动：\n"
                f'msedge --remote-debugging-port={EXAM_DEBUG_PORT} '
                f'--user-data-dir="{EXAM_USER_DATA_DIR}"',
            )
            return
        subprocess.Popen(
            [
                edge,
                f"--remote-debugging-port={EXAM_DEBUG_PORT}",
                f"--user-data-dir={EXAM_USER_DATA_DIR}",
                "--no-first-run",
            ]
        )
        self._append_to(self.exam_log, "正在启动考试模式 Edge…")

        def wait_port():
            for _ in range(20):
                if self._edge_port_open():
                    self.log_queue.put(
                        ("exam", "✅ 考试模式 Edge 已就绪：请登录学习通，打开到课程页或考试列表页，然后点「开始答题」。")
                    )
                    return
                time.sleep(0.5)
            self.log_queue.put(("exam", "⚠ 没检测到调试端口 9222，若窗口没弹出来请手动启动 Edge。"))

        threading.Thread(target=wait_port, daemon=True).start()

    def _start_exam(self):
        if self.exam_proc and self.exam_proc.poll() is None:
            return
        if not self._save_config("exam"):
            return
        if not self._edge_port_open():
            messagebox.showwarning(
                "未检测到考试 Edge",
                "没有检测到调试端口 9222 的 Edge。\n"
                "请先点「启动考试模式 Edge」，登录学习通并打开到课程页或考试列表，再点「开始答题」。",
            )
            return

        # 分钟数：空/0 = 不限时，答完就收尾
        raw_minutes = self.submit_after_entry.get().strip()
        try:
            minutes = float(raw_minutes) if raw_minutes else 0.0
        except ValueError:
            messagebox.showwarning(
                "分钟数不对",
                "「多少分钟后收尾」要填数字，例如 45。\n留空或填 0 表示不限时。",
            )
            return

        # 清掉上次残留的停止信号，否则新进程一启动就自我停止
        try:
            if os.path.exists(EXAM_STOP_FLAG):
                os.remove(EXAM_STOP_FLAG)
        except OSError:
            pass

        args = ["--auto-exit", "--stop-file", EXAM_STOP_FLAG]
        if self.manual_enter_switch.get():
            args += ["--manual-enter"]
        if minutes > 0:
            args += ["--submit-after", str(minutes)]
        name = self.exam_name_entry.get().strip()
        if name:
            args += ["--exam-name", name]
        if self.auto_submit_switch.get():
            args += ["--auto-submit"]
            # 默认就是「等到设定时间」，只有明确取消才传 done
            if not self.deadline_submit_switch.get():
                args += ["--submit-when", "done"]

        proc = self._spawn(EXAM_SCRIPT, args, "exam")
        if proc is None:
            return
        self.exam_proc = proc
        self.exam_btn.configure(state="disabled")
        self.exam_stop_btn.configure(state="normal")

        if minutes > 0:
            time_tip = f"{minutes:g} 分钟"
        else:
            time_tip = "不限时"

        if self.auto_submit_switch.get():
            if minutes > 0 and self.deadline_submit_switch.get():
                sub_tip = "到点自动交卷"
            elif minutes > 0:
                sub_tip = "答完立刻交卷"
            else:
                sub_tip = "答完自动交卷"
        else:
            sub_tip = "只提醒不交卷"

        enter_tip = "手动进入" if self.manual_enter_switch.get() else "自动点考试"
        self._set_status(
            f"刷考试（{enter_tip}｜{time_tip}｜{sub_tip}）…启动约 1~2 秒"
        )

    def _stop_exam(self):
        proc = self.exam_proc
        if not (proc and proc.poll() is None):
            return
        if not messagebox.askyesno(
            "停止",
            "确定要停止答题吗？\n\n"
            "脚本会先释放驱动再退出，已填的答案不会丢。\n"
            "4 秒内没退出就强制结束整个进程树。",
        ):
            return

        # 先礼后兵：写信号让脚本自己收尾（它会调 driver 释放，不留孤儿进程）
        try:
            with open(EXAM_STOP_FLAG, "w", encoding="utf-8") as f:
                f.write("stop")
        except OSError as e:
            self._append_to(self.exam_log, f"⚠ 写停止信号失败：{e}，将直接强制结束")

        self.exam_stop_btn.configure(state="disabled")
        self._set_status("正在让脚本收尾…")
        self._append_to(self.exam_log, "⏹ 已发出停止信号，等脚本自己收尾（最多 4 秒）…")

        def force_kill():
            if proc.poll() is None:
                self._append_to(self.exam_log, "⚠ 脚本 4 秒内没退出，强制结束进程树")
                self._kill_tree(proc)

        self.after(4000, force_kill)

    # ---------- 退出 ----------
    def _on_close(self):
        running = [
            name for name, proc in (("刷作业", self.hw_proc), ("刷考试", self.exam_proc))
            if proc and proc.poll() is None
        ]
        if running and not messagebox.askyesno(
            "退出", f"{'、'.join(running)}还在运行，退出会一起结束它，确定吗？"
        ):
            return

        if any(p and p.poll() is None for p in (self.hw_proc, self.exam_proc)):
            # 先发信号给脚本自己收尾，再统一清进程树
            try:
                with open(EXAM_STOP_FLAG, "w", encoding="utf-8") as f:
                    f.write("stop")
            except OSError:
                pass
            for _ in range(10):
                if not any(
                    p and p.poll() is None for p in (self.hw_proc, self.exam_proc)
                ):
                    break
                time.sleep(0.2)

        for proc in (self.hw_proc, self.exam_proc):
            self._kill_tree(proc)

        try:
            if os.path.exists(EXAM_STOP_FLAG):
                os.remove(EXAM_STOP_FLAG)
        except OSError:
            pass
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
