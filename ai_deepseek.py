"""AI 答题客户端。

模型名和接口地址不再写死：
- 用户可以在「想不通账号信息.txt」里填「模型:」「接口地址:」两行，配置面板也能改；
- 没填就回落到下面的 PRESETS 里 DEFAULT_PRESET 指定的预设。

换别的 OpenAI 兼容服务（硅基流动、智谱、月之暗面等）时，只要对方兼容
OpenAI 的 /chat/completions 接口，改这两项就能直接用，不用动代码。
"""

from openai import OpenAI

import time

# 所有题型共用的提示语（作业和考试脚本都走这个前缀）
Q_TIP = "判断题只需要回答对错,填空题直接回答填什么,单选题和多选题只用回复正确选项,简答题请回答120字以内的答案。所有答案不要回答多余信息"

# ─────────────────────────────────────────────
# 供应商预设：新增一家只在这里加一条，配置面板的「预设」下拉框
# 会自动读到这张表（面板 import 本模块）。缺省项即用户不填时使用的值。
#
# 2026-10-18 实测（api.deepseek.com）：deepseek-flash / deepseek-chat 可用；
# 传 deepseek-v4.1-flash 会被拒（400：supported model names are
# deepseek-flash, deepseek-v4-pro）——「V4.1-Flash」是产品名，不是 API 的 model id。
# 以后换模型只改这里或配置面板里的「模型」输入框，不用动代码。
# ─────────────────────────────────────────────
PRESETS = {
    "DeepSeek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
    },
}
DEFAULT_PRESET = "DeepSeek"

DEFAULT_BASE_URL = PRESETS[DEFAULT_PRESET]["base_url"]
DEFAULT_MODEL = PRESETS[DEFAULT_PRESET]["model"]


def normalize_model(model: str | None) -> str:
    """模型名去首尾空格，空值回落到默认预设。"""
    model = (model or "").strip()
    return model or DEFAULT_MODEL


def normalize_base_url(base_url: str | None) -> str:
    """接口地址去空格、去掉末尾多余的斜杠，空值回落到默认预设。"""
    base_url = (base_url or "").strip()
    return base_url.rstrip("/") if base_url else DEFAULT_BASE_URL


class OpenDeepSeek:
    # 保留这两个类属性：老代码（或打包后的旧脚本）直接引用时不会炸
    DEEPSEEK_BASE_URL = DEFAULT_BASE_URL
    DEEPSEEK_MODEL = DEFAULT_MODEL

    def __init__(self, api_key, model=None, base_url=None):
        self.api_key = (api_key or "").strip()
        self.model = normalize_model(model)
        self.base_url = normalize_base_url(base_url)

        self.client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,  # 兼容 OpenAI 接口的服务地址
        )
        print(f"🤖 使用模型：{self.model}｜接口地址：{self.base_url}")

    def ask_deepseek(self, question):
        for attempt in range(2):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "user", "content": question}],
                    temperature=0.2,  # 随机性（0-2）
                    max_tokens=4000  # 最大回答长度（留足推理空间，太小会返回空内容）
                )
                answer = (response.choices[0].message.content or "").strip()
                if answer:
                    return answer
                if attempt == 0:
                    print("（模型返回了空答案，重试一次…）")
            except Exception as e:
                if attempt == 1:
                    return f"调用失败：{str(e)}"
                print(f"（调用失败，重试一次：{str(e)[:80]}）")
        return ""

    def ping(self, prompt="请只回复：OK", max_tokens=8, timeout=20):
        """连通性测试：返回模型回复文本，连不上就直接抛异常（给配置面板用）。"""
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
            timeout=timeout,
        )
        return (response.choices[0].message.content or "").strip()

    def ask_one(self, question):
        """回答单道题，question 格式：{"title": 题干, "options": 选项(str/list)或 None}"""
        q_text = question.get("title", "")
        options = question.get("options")
        if options:
            if isinstance(options, (list, tuple)):
                options = " ".join(str(o) for o in options)
            q_text = f"{q_text}:{options}"
        return self.ask_deepseek(Q_TIP + q_text)

    def dialogue(self, question_bank):
        answer_list = []
        total = len(question_bank)
        print(f"题库题数：{total}")

        for index, question in enumerate(question_bank, 1):
            title = (question.get("title") or "").replace("\n", " ")
            # 先报进度再请求：答题要等几秒，用户得知道卡在哪一题
            print(f"[{index}/{total}] 正在请求模型：{title[:30]}")
            started = time.time()
            answer = self.ask_one(question)
            cost = time.time() - started

            # 答案里可能有换行，日志按行读，压成一行免得面板里错位
            shown = " ".join(str(answer).split())
            print(f"[{index}/{total}] ✅ {shown[:60]}（{cost:.1f}s）")
            answer_list.append(answer)

        print(f"答题完成，共 {total} 题，开始填写到页面")
        return answer_list
