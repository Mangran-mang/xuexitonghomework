"""AI 答题客户端。

模型名和接口地址不再写死：
- 用户可以在「想不通账号信息.txt」里填「模型:」「接口地址:」两行，配置面板也能改；
- 没填就回落到下面的 PRESETS 里 DEFAULT_PRESET 指定的预设。

换别的 OpenAI 兼容服务（硅基流动、智谱、月之暗面等）时，只要对方兼容
OpenAI 的 /chat/completions 接口，改这两项就能直接用，不用动代码。
"""

from openai import OpenAI

import time

# ─────────────────────────────────────────────
# 提示词：按题型分开写。
#
# 原来所有题型共用一句「简答题请回答120字以内 … 所有答案不要回答多余信息」，
# 对选择题没问题，但主观题会被压成一两句话 —— 这是简答题效果差的直接原因：
# 老师按要点给分，120 字装不下几个要点，模型还被禁止展开。
# 现在客观题走「只要答案」，主观题走「分点作答 + 中文术语」。
# ─────────────────────────────────────────────
_OBJ_HEAD = (
    "你在作答大学课程的考试题。只输出答案本身："
    "不要解释、不要复述题目、不要写「答案：」或「选项：」。\n"
)

PROMPT_JUDGE = _OBJ_HEAD + "判断题只回答「正确」或「错误」。\n题目："
PROMPT_SINGLE = _OBJ_HEAD + "单选题只回答一个选项字母，例如 A。\n题目："
PROMPT_MULTI = _OBJ_HEAD + "多选题只回答选项字母并连写，例如 ABD。\n题目："
PROMPT_BLANK = (
    _OBJ_HEAD
    + "填空题只回答应该填的内容，不要带序号；有多个空时用顿号「、」隔开。\n题目："
)

PROMPT_ESSAY = (
    "你在作答大学课程考试的主观题，老师按要点给分。\n"
    "直接给答案，不要铺垫、不要复述题目、不要写「以下是答案」这类话。\n"
    "分点作答，用「一、二、三、四」或者「1. 2. 3. 4.」编号，"
    "不要用 •、·、-、* 这类特殊符号分点。\n"
    "专业名词用中文写，不要在后面加英文翻译或括号注释。\n"
    "题目："
)

# 老脚本不传题型时，从题干里捞题型关键词（作业脚本只给 title + options）
_QTYPE_WORDS = ("多选", "单选", "判断", "填空", "简答", "论述", "名词解释")

# 兼容旧引用（打包后的旧脚本可能还在用 Q_TIP）
Q_TIP = PROMPT_SINGLE

# ─────────────────────────────────────────────
# 推理强度：low / high / max（官方还接受 medium/xhigh/ultra，会映射到这三档）
# 默认拉满 —— 考试要的是答案质量，速度让位。
# v4.1-flash 的思考模式默认就是开的，effort 默认 high，这里显式提到 max。
# ─────────────────────────────────────────────
DEFAULT_REASONING_EFFORT = "max"

# 单次调用的输出预算上限（思考 + 答案算在一起）。max 强度思考很长，
# 预算给小了会出现「思考写完、答案为空」，所以ask_deepseek 里带截断翻倍重试。
OUTPUT_BUDGET_OBJECTIVE = 4000
OUTPUT_BUDGET_ESSAY = 8000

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

    def ask_deepseek(self, question, temperature=0.2, max_tokens=4000,
                     thinking=True, effort=None):
        """调用模型。

        thinking=True 开思考模式，effort 是推理强度（low/high/max）。
        官方文档里有两条必须知道的规则：
        1. 思考模式下 temperature 不生效 —— 设了不报错，但会被忽略。
           所以只在关闭思考时才传 temperature。
        2. 思考消耗的 token 也算在 max_tokens 里。effort=max 时思考可能吃掉
           几千 token，预算给小了会出现「思考写完、答案为空」。所以下面带
           截断检测：finish_reason=length 就把预算翻倍重试一次。
        """
        effort = (effort or DEFAULT_REASONING_EFFORT).strip().lower()
        budget = max_tokens

        params = {
            "model": self.model,
            "messages": [{"role": "user", "content": question}],
            "max_tokens": budget,
            "extra_body": {
                "thinking": {"type": "enabled" if thinking else "disabled"}
            },
        }
        if thinking:
            params["reasoning_effort"] = effort
        else:
            params["temperature"] = temperature

        for attempt in range(3):
            try:
                response = self.client.chat.completions.create(**params)
                choice = response.choices[0]
                answer = (choice.message.content or "").strip()
                reasoning = getattr(choice.message, "reasoning_content", None) or ""
                if reasoning and thinking:
                    print(f"🧠 思考 {len(reasoning)} 字｜强度 {effort}")

                if choice.finish_reason == "length" and attempt < 2:
                    budget = min(budget * 2, 32000)
                    params["max_tokens"] = budget
                    print(f"（输出被截断，预算提到 {budget} 重试…）")
                    continue

                if answer:
                    if choice.finish_reason == "length":
                        print("（⚠️ 预算仍不够，答案可能不完整）")
                    return answer
                if attempt == 0:
                    print("（模型返回了空答案，重试一次…）")
            except Exception as e:
                if attempt == 2:
                    return f"调用失败：{str(e)}"
                print(f"（调用失败，重试一次：{str(e)[:80]}）")
        return ""

    def ping(self, prompt="请只回复：OK", max_tokens=32, timeout=20):
        """连通性测试：返回模型回复文本，连不上就直接抛异常（给配置面板用）。

        必须关思考：max_tokens 很小，思考会把额度吃光、content 返回空。
        """
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
            timeout=timeout,
            extra_body={"thinking": {"type": "disabled"}},
        )
        return (response.choices[0].message.content or "").strip()

    def ask_one(self, question):
        """回答单道题。

        question 格式：{"title": 题干, "options": 选项列表或 None, "qtype": 题型(可选)}
        qtype 不传就从题干里猜（兼容只给 title/options 的老调用方）。
        """
        title = (question.get("title") or "").strip()
        options = question.get("options")
        qtype = (question.get("qtype") or "").strip()

        q_text = title
        if options:
            if isinstance(options, (list, tuple)):
                options = " ".join(str(o) for o in options)
            q_text = f"{title}\n选项：{options}"

        if not qtype:
            # 只从题干里找，别从选项里找（选项正文可能正好含这些词）
            qtype = next((w for w in _QTYPE_WORDS if w in title), "")

        prompt, temperature, max_tokens, thinking = self._prompt_for(
            qtype, q_text, bool(question.get("options"))
        )
        return self.ask_deepseek(
            prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            thinking=thinking,
        )

    @staticmethod
    def _prompt_for(qtype, q_text, has_options):
        """按题型选提示词和输出预算。

        返回 (prompt, temperature, max_tokens, thinking)。
        所有题型都开思考、都用 DEFAULT_REASONING_EFFORT（默认 max）——
        考试要答案质量。temperature 只在关思考时才生效，这里保留返回值是
        为了以后想关思考时不用改结构。
        客观题答案虽短，但 max 强度下思考可能上千 token，预算也得给够。
        """
        if qtype == "判断":
            return PROMPT_JUDGE + q_text, 0.1, OUTPUT_BUDGET_OBJECTIVE, True
        if qtype == "多选":
            return PROMPT_MULTI + q_text, 0.1, OUTPUT_BUDGET_OBJECTIVE, True
        if qtype == "单选":
            return PROMPT_SINGLE + q_text, 0.1, OUTPUT_BUDGET_OBJECTIVE, True
        if qtype == "填空":
            return PROMPT_BLANK + q_text, 0.1, OUTPUT_BUDGET_OBJECTIVE, True
        if qtype in ("简答", "论述", "名词解释"):
            return PROMPT_ESSAY + q_text, 0.7, OUTPUT_BUDGET_ESSAY, True
        # 题型未知：有选项按单选处理，没选项按主观题处理
        if has_options:
            return PROMPT_SINGLE + q_text, 0.1, OUTPUT_BUDGET_OBJECTIVE, True
        return PROMPT_ESSAY + q_text, 0.6, OUTPUT_BUDGET_ESSAY, True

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
