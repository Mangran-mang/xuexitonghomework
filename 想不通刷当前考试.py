from selenium import webdriver
from selenium.webdriver.edge.options import Options
import sys
import os
import re
import time
import subprocess
import zipfile
from contextlib import contextmanager
from selenium.webdriver.support.wait import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.edge.service import Service
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
# 如果你没有ai_deepseek库，注释掉这行
import ai_deepseek

# 全局配置
question_bank = []
api = ""
dep = None  # 全局DeepSeek实例，只初始化一次
action = None  # 全局ActionChains实例

# 配置面板调用时加 --auto-exit：答完直接退出脚本（浏览器保持打开，不自动交卷）
AUTO_EXIT = "--auto-exit" in sys.argv


def _arg_value(flag: str, default=None):
    """取 --flag value 这种形式的参数值。"""
    if flag in sys.argv:
        try:
            return sys.argv[sys.argv.index(flag) + 1]
        except IndexError:
            return default
    return default


# --limit N：只答前 N 道题（调试用）
LIMIT = None
_lim = _arg_value("--limit")
if _lim:
    try:
        LIMIT = int(_lim)
    except ValueError:
        pass

# --stop-file PATH：停止信号文件。面板点「停止」时创建它，
# 脚本在每个耗时动作前轮询，主动收尾退出 —— 不再依赖硬杀进程。
STOP_FILE = _arg_value("--stop-file")

# --submit-after N：进答题页后最多答 N 分钟（0 或不传 = 不限时）
SUBMIT_AFTER = 0.0
_sa = _arg_value("--submit-after")
if _sa:
    try:
        SUBMIT_AFTER = float(_sa)
    except ValueError:
        pass

# --auto-submit：收尾时真的点「交卷」；不加则只补空题 + 提醒，等你自己检查后手动交
AUTO_SUBMIT = "--auto-submit" in sys.argv

# --submit-when deadline|done：交卷时机
#   deadline（默认）＝ 等到「多少分钟后收尾」的那一刻再交，答得快也不提前交
#   done            ＝ 答完立刻交
SUBMIT_WHEN = (_arg_value("--submit-when") or "deadline").strip().lower()
if SUBMIT_WHEN not in ("deadline", "done"):
    SUBMIT_WHEN = "deadline"

# --exam-name 名字：从考试列表里挑标题包含这段文字的考试
EXAM_NAME = (_arg_value("--exam-name") or "").strip()

# --exam-url 地址：先打开这个地址，再走接管流程
EXAM_URL = (_arg_value("--exam-url") or "").strip()

# --manual-enter：只等你手动点进答题页，脚本绝不碰考试列表。
# 学习通考试入口常有人机验证，自动点不仅过不去，还可能触发风控，所以默认建议手动。
MANUAL_ENTER = "--manual-enter" in sys.argv

# 新版考试「整卷预览」页面的地址特征
PREVIEW_URL_MARK = "/exam/preview"

# 全局隐式等待（秒）。只用于「元素应该很快出现」的场景：
# 页面加载靠 WebDriverWait 显式等，隐式等待设大了只会让「找不到」的查询白等。
_IMPLICIT_WAIT = 1.0


class StopFlag:
    """跨进程停止信号。

    面板点「停止」→ 写文件；脚本在每个检查点调用 requested()。
    比 terminate() 可靠：PyInstaller onefile 是「引导父进程 + 干活子进程」，
    杀父进程杀不到子进程，只能靠脚本自己看到信号后退出。
    """

    def __init__(self, path):
        self.path = path or None

    def requested(self) -> bool:
        return bool(self.path) and os.path.exists(self.path)

    def clear(self):
        if self.path and os.path.exists(self.path):
            try:
                os.remove(self.path)
            except OSError:
                pass


class Deadline:
    """软截止时间。用 monotonic 计时，不受系统改时间影响。

    语义是「最晚答到几点」而不是「必须等到几点」：答完就提前收尾。
    """

    def __init__(self, minutes: float):
        self.end = (
            time.monotonic() + float(minutes) * 60
            if minutes and float(minutes) > 0
            else None
        )

    def left(self):
        """剩余秒数；不限时返回 None。"""
        if self.end is None:
            return None
        return self.end - time.monotonic()

    def expired(self) -> bool:
        left = self.left()
        return left is not None and left <= 0

    def clock(self) -> str:
        """换算成墙上时钟，给日志用。"""
        if self.end is None:
            return "不限时"
        return time.strftime("%H:%M:%S", time.localtime(time.time() + self.left()))

    def fmt_left(self) -> str:
        left = self.left()
        if left is None:
            return "不限时"
        left = max(0, int(left))
        m, s = divmod(left, 60)
        return f"{m} 分 {s} 秒"


def _pick_terminal():
    """拿一个能用的输出流。

    console=False 打包后 sys.stdout 可能是 None，但配置面板启动子进程时
    fd 1 是管道，把它 dup 出来照样能实时回传。
    """
    stream = sys.stdout
    if stream is None:
        try:
            stream = os.fdopen(
                os.dup(1), "w", encoding="utf-8", errors="replace", buffering=1
            )
        except OSError:
            return None
    try:
        stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
    return stream


# 输出日志类：每写一次都 flush，面板才能实时看到进度
class PrintToFile:
    def __init__(self, file_name):
        self.terminal = _pick_terminal()
        self.log = open(file_name, "w", encoding="utf-8", buffering=1)

    def write(self, message):
        for stream in (self.terminal, self.log):
            if stream is None:
                continue
            try:
                stream.write(message)
                stream.flush()
            except Exception:
                pass

    def flush(self):
        for stream in (self.terminal, self.log):
            if stream is None:
                continue
            try:
                stream.flush()
            except Exception:
                pass

    def isatty(self):
        return False


sys.stdout = PrintToFile("输出日志.txt")


def get_resource_path(relative_path):
    """获取资源文件路径，兼容开发和打包环境"""
    if getattr(sys, 'frozen', False):
        base_path = os.path.dirname(sys.executable)
    else:
        base_path = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_path, relative_path)


# ─────────────────────────────────────────────
# Edge 驱动自动匹配（Edge 自动更新后无需手动换 exe）
# ─────────────────────────────────────────────
def get_local_edge_version() -> str:
    """读本机 Edge 浏览器版本号（注册表优先，安装目录名兜底）。"""
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"Software\Microsoft\Edge\BLBeacon") as key:
                    return winreg.QueryValueEx(key, "version")[0]
            except OSError:
                continue
    except Exception:
        pass
    # Edge 的安装目录本身就是按版本号命名的：Application/<版本>/msedge.exe
    for base in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application",
        r"C:\Program Files\Microsoft\Edge\Application",
    ):
        if os.path.isdir(base):
            versions = [
                d for d in os.listdir(base) if re.fullmatch(r"\d+(\.\d+){3}", d)
            ]
            if versions:
                return max(versions, key=lambda v: tuple(map(int, v.split("."))))
    raise OSError("读不到本机 Edge 版本号")


def get_driver_file_version(path: str) -> str:
    """读本地 msedgedriver.exe 的版本号，读不到返回空串。"""
    try:
        out = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=30
        )
        m = re.search(r"\d+(\.\d+){3}", (out.stdout or "") + (out.stderr or ""))
        return m.group(0) if m else ""
    except Exception:
        return ""


def download_driver(edge_version: str, target: str) -> bool:
    """下载指定版本的 msedgedriver 解压到 target；官方源失败再用国内镜像。"""
    try:
        import requests
    except ImportError:
        print("⚠️ 未安装 requests，无法自动下载驱动")
        return False
    urls = [
        f"https://msedgedriver.microsoft.com/{edge_version}/edgedriver_win64.zip",
        f"https://registry.npmmirror.com/-/binary/edgedriver/{edge_version}/edgedriver_win64.zip",
    ]
    zip_path = target + ".zip"
    for url in urls:
        try:
            print(f"⬇ 正在下载 msedgedriver {edge_version}：{url}")
            with requests.get(url, stream=True, timeout=60) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                with open(zip_path, "wb") as f:
                    for chunk in resp.iter_content(256 * 1024):
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            print(f"\r   下载进度 {done * 100 // total}%", end="", flush=True)
            print()
            with zipfile.ZipFile(zip_path) as z:
                name = next(n for n in z.namelist() if n.endswith("msedgedriver.exe"))
                z.extract(name, os.path.dirname(target))
                extracted = os.path.join(os.path.dirname(target), name)
            if os.path.abspath(extracted) != os.path.abspath(target):
                os.replace(extracted, target)
            print(f"✅ 驱动已更新：{target}")
            return True
        except Exception as e:
            print(f"\n⚠️ 下载失败：{str(e)[:100]}")
        finally:
            if os.path.exists(zip_path):
                os.remove(zip_path)
    return False


def resolve_driver_path() -> str:
    """本地 driver/msedgedriver.exe 版本与 Edge 匹配就直接用，不匹配就自动下载新版。"""
    local = get_resource_path("driver/msedgedriver.exe")
    try:
        edge_version = get_local_edge_version()
    except OSError as e:
        print(f"⚠️ {e}，直接使用本地驱动")
        if os.path.exists(local):
            return local
        raise FileNotFoundError(f"未找到 {local}")

    if os.path.exists(local):
        driver_version = get_driver_file_version(local)
        if driver_version.split(".")[0] == edge_version.split(".")[0]:
            print(f"✅ 本地驱动({driver_version}) 与 Edge({edge_version}) 版本匹配")
            return local
        print(f"⚠️ 本地驱动({driver_version or '版本未知'}) 与 Edge({edge_version}) 不匹配，尝试自动更新")

    if download_driver(edge_version, local):
        return local
    if os.path.exists(local):
        print("⚠️ 自动下载失败，继续使用本地驱动（注意版本可能不匹配）")
        return local
    raise FileNotFoundError(f"未找到 {local}，且自动下载失败")


def kill_stale_drivers() -> None:
    """清掉上一次会话残留的 msedgedriver.exe。

    脚本被硬杀 / 崩溃时 driver 子进程不会跟着死，会一直挂着 DevTools 会话，
    导致下一次点击、导航串台，窗口也容易被挂住关不掉。
    """
    try:
        out = subprocess.run(
            ["taskkill", "/F", "/IM", "msedgedriver.exe"],
            capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="replace",
        )
        if out.returncode == 0:
            print("🧹 已清理上次残留的 msedgedriver 进程")
    except Exception:
        pass


def release_driver(driver) -> None:
    """只停 msedgedriver，不动用户的浏览器窗口。

    先 service.stop()：驱动进程一死，quit() 就连不上，浏览器不会被连带关闭。
    直接 quit() 在 attach 模式下有概率把 Edge 一起关掉，所以顺序不能反。
    """
    if driver is None:
        return
    try:
        svc = getattr(driver, "service", None)
        if svc is not None:
            svc.stop()
    except Exception:
        pass
    try:
        driver.quit()
    except Exception:
        pass


def init_browser():
    """初始化浏览器，接管本地9222端口的Edge"""
    edge_options = Options()
    # 反爬配置
    edge_options.add_argument("--disable-blink-features=AutomationControlled")
    edge_options.add_argument("--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36 Edg/145.0.0.0")
    # 接管本地调试模式的Edge
    edge_options.debugger_address = "127.0.0.1:9222"
    # 关闭密码保存提示
    edge_options.add_argument("--disable-password-manager")
    edge_options.add_argument("--disable-save-password-bubble")

    try:
        service = Service(executable_path=resolve_driver_path())
        browser = webdriver.Edge(options=edge_options, service=service)
    except Exception as e:
        print(f"❌ 浏览器初始化失败！请确保：")
        print(f"   1. 已启动带调试端口的Edge（在配置面板里点「启动考试模式 Edge」，或手动执行）：")
        print(f"      msedge.exe --remote-debugging-port=9222 --user-data-dir=\"C:\\EdgeTest\"")
        print(f"   2. 已经在窗口里打开考试答题页面")
        print(f"   3. driver/msedgedriver.exe 版本与你的Edge版本一致")
        raise e

    # 反检测：隐藏 webdriver 标记；同一标签页重复定义会报错，包一层容错
    try:
        browser.execute_script(
            "try { Object.defineProperty(navigator,'webdriver',{get:()=>undefined}); }"
            " catch(e) {}"
        )
    except Exception:
        pass
    browser.implicitly_wait(_IMPLICIT_WAIT)
    global action
    action = ActionChains(browser)
    print("✅ 浏览器初始化成功")
    return browser


def get_api():
    """从文件加载 API Key / 模型名 / 接口地址。
    按前缀取值，冒号支持中英文；老文件没有「模型」「接口地址」就走预设。"""
    global api, dep
    try:
        cfg = {}
        with open(get_resource_path("想不通账号信息.txt"), "r", encoding="utf-8-sig") as f:
            for line in f.read().splitlines():
                for key, prefix in (("api", "API"), ("model", "模型"), ("base_url", "接口地址")):
                    matched = next(
                        (
                            line[len(prefix) + 1:].strip()
                            for sep in (":", "：", "=")
                            if line.startswith(prefix + sep)
                        ),
                        None,
                    )
                    if matched is not None:
                        cfg[key] = matched
                        break

        api = cfg.get("api", "")
        if not api:
            print("⚠️  未在文件中找到API密钥")
            return

        model = ai_deepseek.normalize_model(cfg.get("model"))
        base_url = ai_deepseek.normalize_base_url(cfg.get("base_url"))

        # 全局只初始化一次
        dep = ai_deepseek.OpenDeepSeek(api, model=model, base_url=base_url)
        print(f"✅ API初始化成功｜模型 {model}｜接口 {base_url}")

    except FileNotFoundError:
        print("⚠️  未找到「想不通账号信息.txt」文件")
    except Exception as e:
        print(f"❌ API加载失败：{e}")


def scroll_to_element(driver, element):
    """滚动到元素位置，确保元素在视口内"""
    driver.execute_script("arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});", element)
    time.sleep(0.3)  # 等待滚动完成


def parse_answer(answer_text):
    """解析AI返回的答案，提取选项字母或内容"""
    answer_text = answer_text.strip().upper()
    # 处理常见的答案格式：A、B、C / ABC / 1. A / 正确 / 错误
    if "正确" in answer_text:
        return ["正确"]
    if "错误" in answer_text:
        return ["错误"]

    # 提取所有大写字母选项
    options = []
    for c in answer_text:
        if c in "ABCDEFG":
            options.append(c)
    return options if options else [answer_text]


# ═════════════════════════════════════════════
# 新版考试页面（整卷预览）：题目是顶层 li.questionLi 结构，
# 选项是可点击 div（onclick 调 saveSingleSelect/saveMultiSelect），
# 点完立即 AJAX 保存，答案值记录在隐藏域 #answer{qid} 里。
# ═════════════════════════════════════════════
def find_preview_window(driver):
    """返回已打开的整卷预览窗口句柄，没有返回 None。
    遍历期间某个窗口被关掉会让 switch_to 抛异常，逐个包住，别让整个流程崩。"""
    try:
        current = driver.current_window_handle
    except Exception:
        current = None
    for handle in driver.window_handles:
        try:
            driver.switch_to.window(handle)
            if PREVIEW_URL_MARK in (driver.current_url or ""):
                return handle
        except Exception:
            continue
    if current:
        try:
            driver.switch_to.window(current)
        except Exception:
            pass
    return None


def click_preview_button_if_found(driver):
    """在所有窗口（含一层 iframe）里找「整卷预览」按钮并点击。"""
    with _fast_find(driver):
        origin = driver.current_window_handle
        for handle in driver.window_handles:
            driver.switch_to.window(handle)
            for _ in range(2):  # 第1轮顶层，第2轮一层iframe
                try:
                    candidates = driver.find_elements(
                        By.XPATH, "//*[normalize-space(text())='整卷预览']"
                    )
                    if candidates:
                        candidates[0].click()
                        return True
                except Exception:
                    pass
                try:
                    frames = driver.find_elements(By.XPATH, "//iframe | //frame")
                    if frames:
                        driver.switch_to.frame(frames[0])
                        continue
                except Exception:
                    pass
                break
            driver.switch_to.default_content()
        driver.switch_to.window(origin)
        return False


def ensure_preview_window(driver) -> bool:
    """备用入口：只处理「整卷预览」，点不到就等 90 秒人工。

    主流程已经改用 enter_exam()（会逐级降级到考试列表），这个函数留着应急。
    返回 False 表示需要走别的路径。
    """
    handle = find_preview_window(driver)
    if handle:
        driver.switch_to.window(handle)
        print("✅ 检测到整卷预览页面，直接在上面答题")
        return True

    print("未发现整卷预览页面，尝试自动点击「整卷预览」按钮…")
    try:
        if click_preview_button_if_found(driver):
            for _ in range(20):
                time.sleep(1)
                handle = find_preview_window(driver)
                if handle:
                    driver.switch_to.window(handle)
                    print("✅ 已自动打开整卷预览页面")
                    return True
    except Exception as e:
        print(f"自动点击「整卷预览」出错：{str(e)[:80]}")

    print("⚠️ 请手动点击「整卷预览」，脚本会自动检测（最多等 90 秒）…")
    for _ in range(90):
        time.sleep(1)
        handle = find_preview_window(driver)
        if handle:
            driver.switch_to.window(handle)
            print("✅ 检测到整卷预览页面，开始答题")
            return True
    return False


# ═════════════════════════════════════════════
# 自动进入考试：预览页 / 答题页 / 考试列表 / 课程页，逐级降级
# 考试列表和「开始考试」弹层的结构各校模板可能不同，所以全部是多策略
# 尝试：能点到就继续，点不到就停下来提示手动点一次，脚本再接管。
# ═════════════════════════════════════════════
START_BTN_TEXTS = ("开始考试", "进入考试", "继续考试", "立即开始", "确定", "开始答题")
SUBMIT_BTN_TEXTS = ("交卷", "提交试卷", "提交答卷", "提交")
# 交卷确认的按钮文案。故意不放「提交」：交卷页上「提交」可能就是交卷按钮本身，
# 放进来会导致循环里反复点交卷。
CONFIRM_BTN_TEXTS = (
    "确定", "确认", "确认交卷", "确认提交", "继续交卷", "仍然交卷", "确定交卷",
)

# 超星/学习通的确认弹层：layui 的按钮类名最常见，其次是各校自定义弹层
CONFIRM_SELECTORS = (
    ".layui-layer-btn0",
    ".layui-layer-dialog .layui-layer-btn a",
    ".layui-layer-page .layui-layer-btn0",
    ".dialog-btn .btn-primary",
    ".popup .btn-confirm",
    "#confirmBtn",
)

# 考试列表：从最精确到最宽松，逐个试
EXAM_LIST_XPATHS = (
    '/html/body/div[2]/div/div/div[2]/div[2]/ul/li',
    '//div[contains(@class,"exam")]//ul/li',
    '//ul/li[contains(@class,"exam")]',
    '//ul/li',
)
LIST_SKIP_WORDS = ("首页", "登录", "注册", "更多", "上一页", "下一页", "返回", "全部")


@contextmanager
def _fast_find(driver, seconds: float = 0.4):
    """探索性查找期间把隐式等待压短。

    init_browser() 设了隐式等待：元素存在时无所谓，但「找不到」的
    XPath 会空等一整个超时。考试列表探测、空题扫描要查几十次，累积起来能拖几分钟。
    """
    try:
        driver.implicitly_wait(seconds)
    except Exception:
        pass
    try:
        yield
    finally:
        try:
            driver.implicitly_wait(_IMPLICIT_WAIT)
        except Exception:
            pass


def _click_button(driver, texts, max_len: int = 20) -> bool:
    """在当前窗口的顶层文档、以及一层 iframe 里，按可见文字点按钮。

    texts 按优先级排列（先精确匹配「开始考试」，避免一上来就点到「确定」）。
    这里用 normalize-space(.) 而不是 text()：超星的按钮文字常包在 <span>/<i> 里，
    text() 取直接文本节点会取到空串，导致「明明有确定按钮却点不到」。
    再加一条「叶子节点」约束，免得匹配到把整段文字都包住的祖先容器。
    """
    cond = " or ".join(f"normalize-space(.)='{t}'" for t in texts)
    xpath = (
        f"//*[({cond}) and string-length(normalize-space(.))<={max_len}"
        f" and not(.//*[normalize-space(.)!=''])]"
    )

    with _fast_find(driver):
        for depth in range(2):
            try:
                for el in driver.find_elements(By.XPATH, xpath):
                    try:
                        if not el.is_displayed():
                            continue
                        scroll_to_element(driver, el)
                        try:
                            el.click()
                        except Exception:
                            driver.execute_script("arguments[0].click();", el)
                        if depth == 1:
                            driver.switch_to.default_content()
                        return True
                    except Exception:
                        continue
            except Exception:
                pass

            if depth == 0:
                try:
                    frames = [
                        f
                        for f in driver.find_elements(By.XPATH, "//iframe | //frame")
                        if f.is_displayed()
                    ]
                except Exception:
                    frames = []
                if not frames:
                    break
                try:
                    driver.switch_to.frame(frames[0])
                except Exception:
                    break

        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        return False


def _is_exam_page(driver) -> bool:
    """任一窗口是否已经是答题页（有题目容器，或 URL 是考试地址）。"""
    with _fast_find(driver):
        for handle in driver.window_handles:
            try:
                driver.switch_to.window(handle)
            except Exception:
                continue
            try:
                if driver.find_elements(By.XPATH, '//*[contains(@class,"questionLi")]'):
                    return True
                if driver.find_elements(By.ID, "fanyaMarking"):
                    return True
                url = driver.current_url or ""
                if "/exam/test" in url or "reVersionTestStartNew" in url:
                    return True
            except Exception:
                continue
    return False


def _wait_new_window(driver, seconds: float, stop=None) -> None:
    """等新窗口冒出来并切过去；没有新窗口就留在原地（有些考试是同页跳转）。"""
    before = set(driver.window_handles)
    for _ in range(int(seconds * 2)):
        if stop is not None and stop.requested():
            return
        new = set(driver.window_handles) - before
        if new:
            try:
                driver.switch_to.window(new.pop())
            except Exception:
                pass
            time.sleep(1)
            return
        time.sleep(0.5)


def _wait_for_preview(driver, seconds: float, stop=None) -> bool:
    """轮询等整卷预览页出现。"""
    for _ in range(int(seconds)):
        if stop is not None and stop.requested():
            return False
        handle = find_preview_window(driver)
        if handle:
            driver.switch_to.window(handle)
            print("✅ 已进入整卷预览页面")
            return True
        time.sleep(1)
    return False


def _open_exam_tab(driver) -> bool:
    """课程页里点「考试」选项卡。"""
    try:
        driver.switch_to.default_content()
    except Exception:
        pass

    with _fast_find(driver):
        # 主路径：超星课程页的选项卡带 dataname 属性（作业=zy，考试=ks）
        try:
            for tab in driver.find_elements(By.XPATH, '//li[@dataname="ks"]'):
                try:
                    if tab.is_displayed():
                        tab.click()
                        return True
                except Exception:
                    continue
        except Exception:
            pass

        # 兜底：按文字找短标签，避免点到正文里的「考试」两个字
        try:
            for el in driver.find_elements(
                By.XPATH, '//li[normalize-space(.)="考试"] | //a[normalize-space(.)="考试"]'
            ):
                try:
                    if el.is_displayed():
                        el.click()
                        return True
                except Exception:
                    continue
        except Exception:
            pass
    return False


def _click_exam_item(driver, exam_name: str = "") -> bool:
    """在考试列表 iframe 里点一个考试。

    优先标题匹配 exam_name；否则挑状态像「未考/待考」的；再否则第一个。
    结构对不上就返回 False，由上层提示用户手动点。
    """
    with _fast_find(driver):
        for frame_id in ("frame_content-ks", "frame_content"):
            try:
                driver.switch_to.frame(driver.find_element(By.ID, frame_id))
            except Exception:
                continue

            clicked = False
            try:
                items = []
                for xpath in EXAM_LIST_XPATHS:
                    try:
                        found = driver.find_elements(By.XPATH, xpath)
                    except Exception:
                        found = []
                    for li in found:
                        try:
                            text = (li.text or "").strip()
                        except Exception:
                            continue
                        if not text or len(text) > 300:
                            continue
                        if any(w in text for w in LIST_SKIP_WORDS) and len(text) < 8:
                            continue
                        items.append((li, text))
                    if items:
                        break

                if not items:
                    continue

                # 安全阀：列表里必须出现「考试」相关字样才动，否则可能点到作业列表。
                # 用户明确填了考试名时放宽：他知道自己在点哪个。
                exam_like = [
                    (li, t)
                    for li, t in items
                    if "考试" in t
                    or any(k in t for k in ("待考", "未考", "进行中", "去考试"))
                    or (exam_name and exam_name in t)
                ]
                if not exam_like:
                    print("⚠️ 这个列表看起来不是考试列表，不点（避免误进作业）")
                    continue
                items = exam_like

                target = None
                if exam_name:
                    target = next((li for li, t in items if exam_name in t), None)
                    if target is None:
                        print(f"⚠️ 考试列表里没找到《{exam_name}》，改挑第一个待考项")
                if target is None:
                    target = next(
                        (
                            li
                            for li, t in items
                            if any(k in t for k in ("未交", "待考", "未考", "进行中", "去考试"))
                        ),
                        None,
                    )
                if target is None:
                    target = items[0][0]

                scroll_to_element(driver, target)
                try:
                    target.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", target)
                clicked = True
            except Exception:
                clicked = False
            finally:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass

            if clicked:
                return True
        return False


def enter_exam(driver, exam_name: str = "", stop=None) -> str:
    """把浏览器带到答题页面。返回 "preview" / "exam" / "unknown"。"""
    def halted() -> bool:
        return stop is not None and stop.requested()

    # A. 已经有整卷预览窗口
    handle = find_preview_window(driver)
    if handle:
        driver.switch_to.window(handle)
        print("✅ 已检测到整卷预览页面，直接开始")
        return "preview"

    # B. 当前页面能点到「整卷预览」
    print("正在查找「整卷预览」按钮…")
    try:
        if click_preview_button_if_found(driver) and _wait_for_preview(driver, 25, stop):
            return "preview"
    except Exception as e:
        print(f"点击「整卷预览」出错：{str(e)[:80]}")

    if halted():
        return "unknown"

    # C. 已经在答题页（可能是旧版，没有预览按钮）
    if _is_exam_page(driver):
        print("✅ 已在考试答题页（未找到预览按钮，按当前页作答）")
        return "exam"

    # D. 课程页 → 考试 tab
    if _open_exam_tab(driver):
        print("已切换到「考试」列表，等待加载…")
        time.sleep(1.5)

    if halted():
        return "unknown"

    # E. 考试列表 → 点目标考试
    if _click_exam_item(driver, exam_name):
        print("已点击考试条目，等待进入答题页…")
        _wait_new_window(driver, 8, stop)
        if halted():
            return "unknown"

        # 多数考试会先弹「开始考试」确认层，可能要连点两次
        for _ in range(2):
            if not _click_button(driver, START_BTN_TEXTS):
                break
            print("已点击「开始考试」，等待题目加载…")
            time.sleep(2)
            if find_preview_window(driver) or _is_exam_page(driver):
                break

        if _wait_for_preview(driver, 15, stop):
            return "preview"
        if _is_exam_page(driver):
            return "exam"
        return "unknown"

    return "unknown"


def clean_title(raw: str) -> str:
    """去掉题干里的难度星号等噪声。"""
    title = re.sub(r"[（(]★+[)）]", "", raw)
    return re.sub(r"\s+", " ", title).strip()


def _scroll_full_page(driver, steps: int = 25) -> None:
    """整页滚一遍再回到顶部。

    整卷预览可能是懒加载：不滚到那儿，后面的题根本不在 DOM 里，
    collect_preview_questions 就只收到前几道，剩下的题会被漏掉。
    """
    try:
        height = driver.execute_script(
            "return Math.max(document.body.scrollHeight,"
            " document.documentElement.scrollHeight)"
        )
        if not height:
            return
        step = max(400, int(height) // steps)
        for y in range(0, int(height) + step, step):
            driver.execute_script("window.scrollTo(0, arguments[0]);", y)
            time.sleep(0.12)
        driver.execute_script("window.scrollTo(0, 0);")
        time.sleep(0.4)
        print("   已滚一遍全页，确保题目都加载出来")
    except Exception:
        pass


def collect_preview_questions(driver) -> list:
    """扫描整卷预览页面，返回题目信息列表（只存数据，点击时按 qid 重新定位元素）。"""
    questions = []
    for li in driver.find_elements(By.XPATH, '//*[contains(@class,"questionLi")]'):
        try:
            raw_title = li.find_element(
                By.XPATH, './/*[contains(@class,"mark_name")]'
            ).text.replace("\n", " ").strip()
            qid = (li.get_attribute("data") or "").strip()
            qtype = ""
            for t in ("单选", "多选", "判断", "填空", "简答", "名词解释", "论述", "计算", "连线", "排序"):
                if t in raw_title:
                    qtype = t
                    break

            options = []
            for span in li.find_elements(
                By.XPATH, './/span[contains(@class,"num_option") and @data]'
            ):
                letter = (span.get_attribute("data") or "").strip()
                try:
                    row = span.find_element(By.XPATH, "..")
                    content = row.find_element(
                        By.XPATH, './/div[contains(@class,"answer_p")]'
                    ).text.strip()
                except Exception:
                    row, content = None, ""
                options.append({"letter": letter, "text": content})

            questions.append(
                {"qid": qid, "title": raw_title, "qtype": qtype or "未知", "options": options}
            )
        except Exception:
            continue
    return questions


def _question_el(driver, qid):
    """按 qid 重新定位题目元素，避免长答题过程中元素过期。"""
    return driver.find_element(By.ID, f"sigleQuestionDiv_{qid}")


def _read_saved_answer(driver, qid) -> str:
    """读页面隐藏域里保存的答案值（点击选项后由页面 JS 写入）。"""
    try:
        return driver.find_element(By.ID, f"answer{qid}").get_attribute("value") or ""
    except Exception:
        return ""


def _match_option(option: dict, parsed: list, qtype: str) -> bool:
    """判断某个选项是否该被选中。"""
    letter = option["letter"].upper()
    text = (option["text"] or "").strip()
    for a in parsed:
        a = a.strip().upper()
        if not a:
            continue
        if a == letter:
            return True
        if qtype == "判断":
            if a in ("正确", "对", "√", "T", "TRUE") and (
                "正确" in text or text in ("对", "√", "T")
            ):
                return True
            if a in ("错误", "错", "×", "X", "F", "FALSE") and (
                "错误" in text or text in ("错", "×", "F")
            ):
                return True
        # AI 直接回复选项内容的情况
        if len(a) > 1 and a in text.upper():
            return True
    return False


def _click_choice(driver, qid: str, letter: str) -> bool:
    """点击某个选项行（外层 div 带 onclick 保存事件）。"""
    try:
        el = _question_el(driver, qid)
        span = el.find_element(
            By.XPATH, f'.//span[contains(@class,"num_option") and @data="{letter}"]'
        )
        row = span.find_element(By.XPATH, "..")
        scroll_to_element(driver, row)
        try:
            row.click()
        except Exception:
            driver.execute_script("arguments[0].click();", row)
        time.sleep(0.4)
        return True
    except Exception as e:
        print(f"   点击选项 {letter} 失败：{str(e)[:80]}")
        return False


def _fill_choice(driver, q: dict, answer_text: str) -> bool:
    """按 AI 答案点选项；页面上的选项是"切换"语义（再点一次已选中的会取消），
    所以先读当前已保存的答案，只做必要的点击。"""
    parsed = parse_answer(answer_text)
    qid = q["qid"]
    multi = q["qtype"] == "多选"

    desired = []
    for opt in q["options"]:
        if _match_option(opt, parsed, q["qtype"]):
            desired.append(opt["letter"].upper())
    if not desired:
        print(f"   ❌ 没有匹配到可点击的选项（AI答案：{answer_text[:30]}）")
        return False
    if not multi:
        desired = desired[:1]

    current = _read_saved_answer(driver, qid).strip().upper()
    current_set = set(current)
    desired_set = set(desired)
    if current and current_set == desired_set:
        print(f"   ✅ 该题已选 {current}，与 AI 答案一致，无需操作")
        return True

    clicked = []
    if multi:
        # 多选：勾上缺的、取消多的（每次点击只切换对应选项）
        for opt in q["options"]:
            letter = opt["letter"].upper()
            if letter in desired_set and letter not in current_set:
                if _click_choice(driver, qid, letter):
                    clicked.append(letter)
            elif letter not in desired_set and letter in current_set:
                if _click_choice(driver, qid, letter):
                    clicked.append("(取消)" + letter)
    else:
        # 单选：点未选中的目标选项即可自动覆盖旧答案
        if _click_choice(driver, qid, desired[0]):
            clicked.append(desired[0])

    if not clicked:
        print(f"   ⚠️ 目标答案 {''.join(desired)} 与当前 {current or '空'} 不一致，但未执行点击")
        return False

    saved = _read_saved_answer(driver, qid).strip().upper()
    if saved:
        print(f"   ✅ 页面已保存答案：{saved}（本次点击：{' '.join(clicked)}）")
        return True
    print(f"   ⚠️ 已点击 {' '.join(clicked)}，但页面没回读到保存值（有的模板不写隐藏域），收尾会再核对")
    return True


def _read_typed_answer(driver, q: dict) -> str:
    """回读填空/简答题当前页面上的内容。

    光「send_keys 成功」不等于「答案真的进了页面」—— 编辑器可能没聚焦、
    iframe 没切进去、或者页面自己把内容清掉了。填完必须回读一次才算数。
    """
    try:
        el = _question_el(driver, q["qid"])
    except Exception:
        return ""

    texts = []
    try:
        for box in el.find_elements(By.XPATH, ".//textarea | .//input[@type='text']"):
            try:
                texts.append((box.get_attribute("value") or "").strip())
            except Exception:
                continue
    except Exception:
        pass

    if not any(texts):
        try:
            for frame in el.find_elements(By.XPATH, './/iframe[contains(@id,"ueditor")]'):
                try:
                    driver.switch_to.frame(frame)
                    texts.append(
                        (driver.find_element(By.XPATH, "/html/body").text or "").strip()
                    )
                except Exception:
                    continue
                finally:
                    try:
                        driver.switch_to.default_content()
                    except Exception:
                        pass
        except Exception:
            pass

    return "".join(t for t in texts if t)


def _fill_by_js(driver, qid: str, parts: list):
    """直接往题目容器里的 UEditor iframe 和隐藏 textarea 写内容。

    比 Selenium 模拟输入稳的原因：
    - UEditor 的 iframe 是延迟初始化的，多个简答题连着填时，
      switch_to.frame 很容易撞上 stale element，异常又会被外层吞掉；
    - contenteditable 的 <p> 上 clear() 不可靠；
    - 隐藏的 textarea（display:none）根本不能 send_keys。
    直接改 DOM 不依赖元素可见性、不用聚焦，多题连续填也不会失败。

    返回 (是否成功, 说明)。
    """
    js = r"""
    var qid = arguments[0], parts = arguments[1];
    var root = document.getElementById('sigleQuestionDiv_' + qid);
    if (!root) { return ['no-root', '题目容器没找到']; }

    function esc(s) {
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }
    function toHtml(s) {
      return String(s).split(/\n+/).filter(function (x) { return x.trim(); })
        .map(function (x) { return '<p>' + esc(x) + '</p>'; }).join('');
    }

    var ifrList = root.querySelectorAll('iframe[id^="ueditor"], iframe[src*="ueditor"]');
    var ifrCount = ifrList.length;
    var bodyCount = 0, lastHtml = '';
    for (var i = 0; i < ifrCount; i++) {
      // 只有一个编辑器（简答/论述）→ 所有片段拼成一篇；多个（多空填空）→ 按顺序对应
      var text = (ifrCount === 1)
        ? parts.join('\n')
        : ((parts[i] !== undefined) ? parts[i] : parts[parts.length - 1]);
      var html = toHtml(text);
      lastHtml = html;
      try {
        var doc = ifrList[i].contentDocument || ifrList[i].contentWindow.document;
        if (doc && doc.body) {
          doc.body.innerHTML = html;
          doc.body.dispatchEvent(new Event('input', { bubbles: true }));
          bodyCount++;
        }
      } catch (e) { /* iframe 还没就绪，交给 textarea 兜底 */ }
    }

    var ta = document.getElementById('answer' + qid);
    var taOk = false;
    if (ta) {
      // 多空填空的隐藏域按空存、简答存整篇 HTML；单编辑器时直接用 lastHtml
      ta.value = (ifrCount > 1) ? parts.join('、') : (lastHtml || parts.join('、'));
      ta.dispatchEvent(new Event('input', { bubbles: true }));
      ta.dispatchEvent(new Event('change', { bubbles: true }));
      taOk = true;
    }

    if (bodyCount === 0 && !taOk) {
      return ['no-editor', '既没有可写的 iframe，也没有隐藏域 answer' + qid];
    }
    return ['ok', 'iframe ' + bodyCount + ' 个｜隐藏域 ' + (taOk ? '已写' : '缺失')
                 + '｜' + lastHtml.length + ' 字符'];
    """
    try:
        res = driver.execute_script(js, qid, parts)
        if isinstance(res, (list, tuple)) and len(res) >= 2:
            return res[0] == "ok", str(res[1])
        return False, f"返回值异常：{str(res)[:60]}"
    except Exception as e:
        return False, f"执行出错：{str(e)[:80]}"


def _fill_blank_or_essay_new(driver, q: dict, answer: str, multi_blank: bool) -> bool:
    """填空/简答：优先用 JS 直写 DOM，失败再退回 Selenium 模拟输入。

    学习通的简答用 UEditor，iframe 是延迟初始化的。多个简答题连着填时，
    Selenium 的 switch_to.frame / clear / send_keys 很容易失败，而旧代码把这些
    异常全吞掉了，最后只报「找不到输入框」——真因全被藏起来。
    现在：JS 直写 → 模拟输入（异常打出来）→ 调页面保存 → 回读校验。
    """
    qid = q["qid"]

    parts = re.split(r"[和、，,;；]+|\s{2,}|\s和\s", answer) if multi_blank else [answer]
    parts = [p.strip() for p in parts if p.strip()] or [answer]

    # 1) JS 直写：改 UEditor 的 iframe DOM，同时写隐藏域 answer{qid}
    ok, detail = _fill_by_js(driver, qid, parts)
    if ok:
        print(f"   ✅ 已填入（JS 直写：{detail}）")
    else:
        print(f"   ↪ JS 直写没成：{detail}，改用模拟输入")
        if not _fill_by_selenium(driver, qid, parts):
            print("   ❌ 这道题没填进去（JS 和模拟输入都失败）")
            return False

    # 2) 调页面自己的保存函数（所有题型的保存最终都走 submitForm）
    saved_ok = driver.execute_script(
        "var d = document.getElementById('sigleQuestionDiv_' + arguments[0]);"
        "if (d && typeof submitForm === 'function') { submitForm(true, d, function(){}); return true; }"
        "return false;",
        qid,
    )
    time.sleep(0.6)

    # 3) 回读校验：内容真的在页面上才算数
    got = _read_typed_answer(driver, q)
    if not got:
        print(f"   ⚠️ 写进去了但页面回读为空：{answer[:40]}")
        return False
    print(f"   ✅ 页面回读 {len(got)} 字" + ("" if saved_ok else "｜⚠️ 保存函数没调到"))
    return True


def _fill_by_selenium(driver, qid: str, parts: list) -> bool:
    """后退方案：模拟输入，只在 JS 直写失败时用。异常会打出来，不再静默吞掉。"""
    try:
        el = _question_el(driver, qid)
    except Exception as e:
        print(f"   ❌ 定位题目失败：{str(e)[:60]}")
        return False

    # a) 可见的 textarea（隐藏的 send_keys 一定失败，先过滤）
    try:
        boxes = [b for b in el.find_elements(By.XPATH, ".//textarea") if b.is_displayed()]
        if boxes:
            for i, box in enumerate(boxes):
                text = parts[i] if i < len(parts) else parts[-1]
                scroll_to_element(driver, box)
                box.clear()
                box.send_keys(text)
            return True
    except Exception as e:
        print(f"   （textarea 输入失败：{str(e)[:70]}）")

    # b) contenteditable：用 JS 设 innerText，比 send_keys 稳
    try:
        boxes = [
            b for b in el.find_elements(By.XPATH, ".//*[@contenteditable='true']")
            if b.is_displayed()
        ]
        if boxes:
            for i, box in enumerate(boxes):
                text = parts[i] if i < len(parts) else parts[-1]
                scroll_to_element(driver, box)
                driver.execute_script(
                    "arguments[0].focus();"
                    "arguments[0].innerText = arguments[1];"
                    "arguments[0].dispatchEvent(new Event('input',{bubbles:true}));",
                    box, text,
                )
            return True
    except Exception as e:
        print(f"   （contenteditable 写入失败：{str(e)[:70]}）")

    return False


def _answer_one(driver, q: dict, quick: bool = False) -> bool:
    """答一道题，返回是否成功。"""
    try:
        el = _question_el(driver, q["qid"])
    except Exception as e:
        print(f"   ❌ 定位题目失败：{str(e)[:60]}")
        return False

    # 简答/填空题带图片时 AI 答不了，跳过
    if q["qtype"] in ("简答", "论述", "名词解释", "填空"):
        try:
            if el.find_elements(By.TAG_NAME, "img"):
                print("   ⚠️ 题目含图片，跳过（请人工作答）")
                return False
        except Exception:
            pass

    prompt_q = {
        "title": clean_title(q["title"]),
        "qtype": q["qtype"],
        "options": (
            [f"{o['letter']}. {o['text']}" for o in q["options"] if o["text"]]
            if q["options"] else None
        ),
    }
    answer = dep.ask_one(prompt_q).strip()
    print(f"🤖 AI答案：{answer[:80]}")
    if not answer or answer.startswith("调用失败"):
        print("   ❌ AI未给出有效答案，跳过（请人工作答）")
        return False

    if q["qtype"] in ("单选", "多选", "判断") or q["options"]:
        return _fill_choice(driver, q, answer)
    if q["qtype"] == "填空":
        return _fill_blank_or_essay_new(driver, q, answer, multi_blank=True)
    return _fill_blank_or_essay_new(driver, q, answer, multi_blank=False)


def answer_questions(driver, questions: list, deadline=None, stop=None,
                     quick: bool = False) -> list:
    """逐题作答，返回没答成功的题（交卷前补答用）。

    每题开始前检查停止信号和截止时间；快没时间了就不再碰主观题。
    """
    pending = []
    total = len(questions)

    for i, q in enumerate(questions, 1):
        if stop is not None and stop.requested():
            print("\n⏹ 收到停止信号，中断答题（已填的答案不会丢）")
            pending.extend(questions[i - 1:])
            break

        left = deadline.left() if deadline is not None else None
        if left is not None and left <= 0:
            print(f"\n⏰ 到收尾时间了，还剩 {total - i + 1} 道没来得及答")
            pending.extend(questions[i - 1:])
            break

        # 时间不够就别碰主观题：AI 写得慢，填进去也来不及保存
        if left is not None and left < 90 and q["qtype"] in ("简答", "论述", "名词解释"):
            print(f"   ⏳ 只剩 {int(left)} 秒，跳过主观题")
            pending.append(q)
            continue

        print(f"\n📝 第{i}/{total}题（{q['qtype']}）：{clean_title(q['title'])[:60]}")
        if left is not None:
            print(f"   ⏳ 距收尾还有 {deadline.fmt_left()}")

        try:
            if _answer_one(driver, q, quick):
                pass
            else:
                pending.append(q)
        except Exception as e:
            print(f"   ❌ 本题处理失败：{str(e)[:100]}")
            pending.append(q)

        time.sleep(0.2 if quick else 0.5)

    return pending


def answer_preview_page(driver, deadline=None, stop=None) -> list:
    """新版整卷预览页面的主答题流程。返回没答成功的题。"""
    print("\n🚀 开始自动答题（整卷预览页面）...")

    if not dep:
        print("⚠️  DeepSeek API未初始化，无法答题")
        return []

    # 先滚一遍触发懒加载，否则只收得到首屏那几道
    _scroll_full_page(driver)

    questions = collect_preview_questions(driver)
    if not questions:
        print("❌ 整卷预览页面上没找到题目（li.questionLi），请确认题目已显示")
        return []

    type_count = {}
    for q in questions:
        type_count[q["qtype"]] = type_count.get(q["qtype"], 0) + 1
    print(
        f"共找到 {len(questions)} 道题："
        + "，".join(f"{k} {v} 道" for k, v in type_count.items())
    )
    if LIMIT:
        questions = questions[:LIMIT]
        print(f"（--limit 生效：本次只答前 {LIMIT} 道）")

    pending = answer_questions(driver, questions, deadline, stop)
    done = len(questions) - len(pending)
    print(f"\n📊 本轮结果：已处理 {done} 道，待处理 {len(pending)} 道（共 {len(questions)} 道）")
    return pending


# ═════════════════════════════════════════════
# 交卷前：扫空题 → 补答 → 提醒（可选自动交卷）
# ═════════════════════════════════════════════
def _is_answered(driver, q: dict) -> bool:
    """判断一道题是否已经留下答案。"""
    qid = q["qid"]

    with _fast_find(driver):
        if q["options"]:
            if _read_saved_answer(driver, qid).strip():
                return True
            # 兜底：有的模板不写隐藏域，只给选项行加选中样式
            try:
                el = _question_el(driver, qid)
                for row in el.find_elements(
                    By.XPATH, './/div[contains(@class,"answer_p")]/..'
                ):
                    cls = (row.get_attribute("class") or "").lower()
                    if any(k in cls for k in ("check", "cur", "selected", "active")):
                        return True
            except Exception:
                pass
            return False

        try:
            el = _question_el(driver, qid)
        except Exception:
            return True  # 定位不到就当已答，别让补答反复卡在同一题上

        try:
            for box in el.find_elements(By.XPATH, ".//textarea | .//input[@type='text']"):
                try:
                    if (box.get_attribute("value") or "").strip():
                        return True
                except Exception:
                    continue
        except Exception:
            pass

        # UEditor 富文本：内容在 iframe 的 body 里
        try:
            for frame in el.find_elements(By.XPATH, './/iframe[contains(@id,"ueditor")]'):
                try:
                    driver.switch_to.frame(frame)
                    if (driver.find_element(By.XPATH, "/html/body").text or "").strip():
                        return True
                except Exception:
                    continue
                finally:
                    try:
                        driver.switch_to.default_content()
                    except Exception:
                        pass
        except Exception:
            pass

        return False


def scan_and_fill_empty(driver, questions: list, budget_seconds: int = 120,
                        stop=None) -> int:
    """扫一遍空题并补答，最多花 budget_seconds 秒。返回补上的数量。"""
    if not dep:
        return 0

    empty = []
    for q in questions:
        try:
            if not _is_answered(driver, q):
                empty.append(q)
        except Exception:
            continue

    if not empty:
        print("✅ 交卷前检查：所有题目都已作答，没有空题")
        return 0

    print(f"\n🔧 发现 {len(empty)} 道空题，开始补答（最多 {budget_seconds} 秒）…")
    filled = 0
    budget = Deadline(budget_seconds / 60.0)

    for i, q in enumerate(empty, 1):
        if stop is not None and stop.requested():
            print("⏹ 收到停止信号，停止补答")
            break
        if budget.expired():
            print(f"⏳ 补答预算用完，还剩 {len(empty) - i + 1} 道空题留给你")
            break
        print(f"\n🔁 补答 {i}/{len(empty)}：{clean_title(q['title'])[:50]}")
        try:
            if _answer_one(driver, q, quick=True):
                filled += 1
        except Exception as e:
            print(f"   ❌ 补答失败：{str(e)[:80]}")

    print(f"🔧 补答结束：补上 {filled} 道，仍有 {len(empty) - filled} 道空着")
    return filled


def _click_confirm(driver) -> bool:
    """点掉一层确认框：先试弹层专用选择器，再退回按钮文字匹配。"""
    with _fast_find(driver):
        for sel in CONFIRM_SELECTORS:
            try:
                els = [
                    e
                    for e in driver.find_elements(By.CSS_SELECTOR, sel)
                    if e.is_displayed()
                ]
            except Exception:
                continue
            for el in els:
                try:
                    scroll_to_element(driver, el)
                    try:
                        el.click()
                    except Exception:
                        driver.execute_script("arguments[0].click();", el)
                    return True
                except Exception:
                    continue
    return _click_button(driver, CONFIRM_BTN_TEXTS, max_len=10)


def submit_exam(driver) -> bool:
    """点「交卷」并连续处理确认弹层。

    学习通交卷一般要过三道：确认交卷 → 提示还有未答题 → 确认提交。
    每点一次都要等页面重新渲染，所以给足 8 轮、每轮停 2 秒，
    并且每轮先看是不是已经跳到结果页了 —— 免得在成绩页上乱点。
    """
    print("\n📤 准备交卷…")

    handle = find_preview_window(driver)
    if handle:
        try:
            driver.switch_to.window(handle)
        except Exception:
            pass

    if not _click_button(driver, SUBMIT_BTN_TEXTS, max_len=12):
        print("❌ 没找到「交卷」按钮，请在浏览器里自己点提交")
        return False

    print("   已点「交卷」，开始处理确认框（最多 8 轮）…")
    time.sleep(2)

    clicks = 0
    for i in range(8):
        # 已经到结果页就别再点了
        try:
            url = driver.current_url or ""
            if any(k in url for k in ("/result", "/score", "exam/test/result")):
                print("   ✅ 已跳到结果页，停止点击")
                break
        except Exception:
            pass

        # ① 浏览器原生 confirm() / alert()
        try:
            alert = driver.switch_to.alert
            text = (alert.text or "")[:50]
            print(f"   [{i + 1}] 原生确认框：{text}")
            alert.accept()
            clicks += 1
            time.sleep(2)
            continue
        except Exception:
            pass

        # ② 页面弹层按钮
        if _click_confirm(driver):
            clicks += 1
            print(f"   [{i + 1}] 已点确认按钮（累计 {clicks} 次）")
            time.sleep(2)
            continue

        # 没有可点的了：要么已经提交完，要么弹层结构认不出来
        break

    time.sleep(1.5)
    try:
        print(f"   当前页面：{(driver.title or '')[:40]}")
    except Exception:
        pass

    if clicks == 0:
        print("⚠️ 点了交卷但没检测到确认框，自己看一眼页面是否已提交")
    else:
        print(f"✅ 交卷确认处理了 {clicks} 次，请确认页面显示「已提交」")
    return clicks > 0


def notify_done(driver, total: int, pending: list, auto_submitted: bool,
                stop_requested: bool = False) -> None:
    """收尾横幅 + 提示音 + 面板可识别的标记。"""
    try:
        title = driver.title
    except Exception:
        title = ""

    print("\n" + "=" * 52)
    print("⏹ 已被停止（已填的答案不会丢）" if stop_requested else "🏁 答题流程结束")
    print(f"   总题数 {total} 道，待人工处理 {len(pending)} 道")
    if title:
        print(f"   当前页面：{title[:40]}")
    print("=" * 52)
    if auto_submitted:
        print("📤 已自动点交卷，请立刻确认页面显示「已提交」")
    elif not stop_requested:
        print("👉 请在浏览器里自己检查一遍答案，然后手动点交卷")

    try:
        import winsound
        for _ in range(3):
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            time.sleep(0.35)
    except Exception:
        pass

    # 面板读到这行会置顶窗口并弹提示
    print(f"@@EXAM_DONE@@{1 if auto_submitted else 0}")


# ═════════════════════════════════════════════
# 旧版考试/作业页面结构（marking_*），作为兜底保留
# ═════════════════════════════════════════════
def try_into_iframe(driver):
    """进入题目所在的iframe框架（必须调用！）"""
    try:
        iframe = WebDriverWait(driver, 15).until(EC.presence_of_element_located((
            By.ID, "frame_content")))
        driver.switch_to.frame(iframe)
        print("✅ 成功进入题目iframe框架")
        # 等待题目容器加载完成
        WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.ID,
                                                                        "fanyaMarking")))
    except Exception as e:
        print(f"❌ 进入iframe失败：{e}")
        print("⚠️  请确保你已经打开了考试页面，并且题目已经加载出来")
        raise e


def finish_work(driver, homework, option_elements=None, q_elem=None):
    """完成单道题目（旧版页面结构）"""
    global dep
    if not dep:
        print("⚠️  DeepSeek API未初始化，跳过本题")
        return

    title = homework["title"]
    print(f"\n📝 题目：{title}")

    try:
        # 调用AI获取答案（ask_one 内部带题型提示语）
        answer = dep.ask_one(homework).strip()
        parsed_answer = parse_answer(answer)
        print(f"🤖 AI答案：{answer}")
        print(f"🔍 解析后：{parsed_answer}")

        # 判断题/单选题
        if ("判断" in title or "单选" in title) and option_elements:
            for opt in option_elements:
                opt_text = opt.text.strip()
                # 匹配选项内容或选项字母
                if any(a in opt_text or opt_text.startswith(a) for a in
                       parsed_answer):
                    scroll_to_element(driver, opt)
                    # 点击选项的label（最稳定的点击方式）
                    label = opt.find_element(By.TAG_NAME, "label")
                    label.click()
                    print(f"✅ 已选择：{opt_text}")
                    break

        # 多选题
        elif "多选" in title and option_elements:
            selected = []
            for opt in option_elements:
                opt_text = opt.text.strip()
                if any(a in opt_text or opt_text.startswith(a) for a in
                       parsed_answer):
                    scroll_to_element(driver, opt)
                    label = opt.find_element(By.TAG_NAME, "label")
                    label.click()
                    selected.append(opt_text)
                    time.sleep(0.2)
            print(f"✅ 已选择：{selected}")

        # 填空题（限定在当前题目元素内查找输入框，避免填到别的题）
        elif "填空" in title:
            if q_elem is None:
                print("⚠️  未定位到题目元素，跳过填空题")
                return
            input_boxes = q_elem.find_elements(
                By.XPATH,
                ".//div[contains(@class, 'marking_question_input')]//input | .//textarea"
            )
            if input_boxes:
                # 简单处理：如果有多个空，用空格分割答案
                answers = answer.split()
                for i, box in enumerate(input_boxes):
                    if i < len(answers):
                        scroll_to_element(driver, box)
                        box.clear()
                        box.send_keys(answers[i])
                print(f"✅ 已填写：{answers[:len(input_boxes)]}")
            else:
                print("⚠️  未找到填空题输入框")

        # 简答题
        elif "简答" in title or "论述" in title:
            if q_elem is None:
                print("⚠️  未定位到题目元素，跳过简答题")
                return
            try:
                textarea = q_elem.find_element(By.TAG_NAME, "textarea")
                scroll_to_element(driver, textarea)
                textarea.clear()
                textarea.send_keys(answer)
                print("✅ 已填写简答题")
            except Exception:
                print("⚠️  未找到简答题输入框")

        else:
            print("⚠️  未识别的题型（或缺选项），跳过本题")

    except Exception as e:
        print(f"❌ 答题失败：{str(e)[:100]}")  # 只打印前100个字符，避免日志过长

    time.sleep(0.5)  # 答题间隔，防止过快被检测


def get_all_titles(driver):
    """获取并处理所有题目（旧版页面结构）"""
    print("\n🚀 开始自动答题...")

    # 先进入iframe（关键！）
    try_into_iframe(driver)

    # 获取所有题型分组
    type_groups = driver.find_elements(By.XPATH, '//div[contains(@class, "marking_type") and ./div/h2]')

    if not type_groups:
        print("❌ 未找到任何题目，请检查页面是否加载完成")
        return

    total_questions = 0
    for group in type_groups:
        try:
            # 获取题型名称
            type_title = group.find_element(By.XPATH, './div/h2').text.strip()
            print(f"\n📚 正在处理：{type_title}")

            # 获取该题型下的所有题目
            questions = group.find_elements(By.XPATH, './div[contains(@class, "marking_question")]')

            for q in questions:
                total_questions += 1
                try:
                    # 获取题干
                    title_elem = q.find_element(By.XPATH, './h3[contains(@class, "marking_question_title")]')
                    title_content = title_elem.text.replace("\n", "").strip()

                    # 获取选项（如果有）
                    option_elements = q.find_elements(By.XPATH, './div[contains(@class, "marking_question_option")]')

                    homework = {"title": title_content,
                        "options": [opt.text.strip() for opt in
                                    option_elements] if option_elements else None}

                    print(f"📝 第{total_questions}题（{len(option_elements)} 个选项）：{title_content[:40]}")
                    finish_work(driver, homework, option_elements, q)

                except Exception as e:
                    print(f"⚠️  跳过第{total_questions}题：{str(e)[:50]}")
                    continue

        except Exception as e:
            print(f"⚠️  跳过题型分组：{str(e)[:50]}")
            continue

    print(f"\n🎉 答题完成！共处理 {total_questions} 道题目")
    print("⚠️  请手动检查答案并点击提交按钮")


def _wait_manual_enter(driver, stop=None, seconds: int = 120) -> str:
    """等用户手动点到答题页，脚本再接管。

    手动模式（--manual-enter）直接走这里；自动模式失败后也兜底到这里。
    """
    mins = max(1, int(seconds) // 60)
    print("\n" + "!" * 52)
    print("🖐 请手动进入考试：")
    print("   ① 在浏览器里点进考试，把人机验证过掉")
    print("   ② 进入答题页后点「整卷预览」，让所有题都显示出来")
    print(f"   ③ 脚本最多等 {mins} 分钟，检测到答题页就自动接管")
    print("!" * 52)

    for _ in range(seconds):
        if stop is not None and stop.requested():
            return "unknown"
        try:
            if find_preview_window(driver):
                print("✅ 检测到整卷预览页，开始答题")
                return "preview"
            if _is_exam_page(driver):
                print("✅ 检测到答题页，开始答题")
                return "exam"
        except Exception:
            pass
        time.sleep(1)
    return "unknown"


if __name__ == "__main__":
    browser = None
    stop = StopFlag(STOP_FILE)
    stopped = False
    auto_submitted = False
    total = 0
    pending = []

    try:
        print("=" * 52)
        print("学习通自动考试")
        print("=" * 52)

        # 步骤1：加载 API
        get_api()

        # 步骤2：清掉上次残留的驱动，避免旧 DevTools 会话串台
        kill_stale_drivers()

        # 步骤3：初始化浏览器（接管 9222 端口的 Edge）
        browser = init_browser()

        # 步骤4：给了地址就先打开
        if EXAM_URL:
            print(f"\n🌐 打开指定地址：{EXAM_URL}")
            try:
                browser.get(EXAM_URL)
                time.sleep(2)
            except Exception as e:
                print(f"⚠️ 打开地址失败：{str(e)[:80]}")

        # 步骤5：进考试
        mode = "unknown"
        if stop.requested():
            stopped = True
        elif MANUAL_ENTER:
            print("\n🖐 手动进入模式：脚本不会碰考试列表，请你自己点进答题页")
            mode = _wait_manual_enter(browser, stop, seconds=300)
        else:
            try:
                mode = enter_exam(browser, EXAM_NAME, stop)
            except Exception as e:
                print(f"⚠️ 自动进入考试出错：{str(e)[:80]}")
                mode = "unknown"

            if mode == "unknown" and not stop.requested():
                mode = _wait_manual_enter(browser, stop, seconds=300)

        # 进到答题页才开始计时：onefile 解压那十几秒不该吃掉考试时间
        deadline = None
        if mode in ("preview", "exam") and SUBMIT_AFTER > 0:
            deadline = Deadline(SUBMIT_AFTER)
            print(
                f"\n⏰ 最晚答到 {deadline.clock()}（还有 {deadline.fmt_left()}），"
                "答完会提前收尾"
            )

        # 步骤6：答题
        if stop.requested():
            stopped = True
        elif mode == "preview":
            pending = answer_preview_page(browser, deadline, stop)
        elif mode == "exam":
            print("按旧版考试页面结构（marking_*）答题…")
            get_all_titles(browser)
        else:
            print("❌ 没进入任何答题页面，本次什么都没做")

        # 步骤7：收尾 —— 扫空题并补答
        stopped = stopped or stop.requested()
        if mode == "preview" and not stopped:
            try:
                questions = collect_preview_questions(browser)
                total = len(questions)
                scan_and_fill_empty(browser, questions, budget_seconds=120, stop=stop)
                # 补完再扫一遍，剩下的才是真空着的
                pending = [q for q in questions if not _is_answered(browser, q)]
            except Exception as e:
                print(f"⚠️ 收尾检查出错：{str(e)[:80]}")

        # 步骤8：交卷（只有显式加 --auto-submit 才真点，默认只提醒）
        if AUTO_SUBMIT and mode in ("preview", "exam") and not stop.requested():
            skip_submit = False

            # 等到设定时间再交：设 60 分钟就是第 60 分钟交，答得快也不提前交
            if (
                SUBMIT_WHEN == "deadline"
                and deadline is not None
                and not deadline.expired()
            ):
                print(
                    f"\n⏳ 题目答完了，等到 {deadline.clock()} 再自动交卷"
                    f"（还有 {deadline.fmt_left()}）"
                )
                print("   想提前交就自己点；点面板「停止」则取消自动交卷，页面留给你")

                last_report = None
                while not deadline.expired():
                    if stop.requested():
                        print("⏹ 收到停止信号，取消自动交卷，请手动交")
                        skip_submit = True
                        break
                    try:
                        url = browser.current_url or ""
                        if any(k in url for k in ("/result", "/score")):
                            print("   ✅ 检测到已到结果页（你已经手动交了），跳过自动交卷")
                            skip_submit = True
                            break
                    except Exception:
                        pass

                    left = max(0, int(deadline.left()))
                    if left % 60 == 0 and left != last_report:
                        print(f"   ⏳ 还剩 {left // 60} 分钟")
                        last_report = left
                    elif left <= 60 and left % 10 == 0 and left != last_report:
                        print(f"   ⏳ 还剩 {left} 秒")
                        last_report = left
                    time.sleep(1)

            if not skip_submit and not stop.requested():
                try:
                    auto_submitted = submit_exam(browser)
                except Exception as e:
                    print(f"⚠️ 交卷出错：{str(e)[:80]}")

        # 步骤9：提示收尾，然后退出（不再死循环保活）
        if mode != "unknown":
            notify_done(browser, total, pending, auto_submitted, stop.requested())

    except KeyboardInterrupt:
        stopped = True
        print("\n👋 用户手动退出程序")
    except Exception as e:
        print(f"\n❌ 程序运行出错：{e}")
    finally:
        stop.clear()
        # 只停驱动，不关浏览器：你还要在里面检查、手动交卷
        release_driver(browser)
        print("🔚 脚本退出（浏览器窗口保留，可继续手动检查/交卷）")
