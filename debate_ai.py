#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""双 AI 辩论室 · 引擎：ChatGPT（codex CLI，ChatGPT 登录态）vs DeepSeek API。

后端要求：
- ChatGPT：本机装有 Codex CLI 并用 ChatGPT 账号登录过（调用 `codex exec`）。
  定位顺序：环境变量 CODEX_BIN → PATH 里的 codex → Windows 下
  %LOCALAPPDATA%\\OpenAI\\Codex\\bin\\*\\codex.exe（取最新）。
- DeepSeek：官方 API，模型默认 deepseek-flash。
  Key 读取顺序：环境变量 DEEPSEEK_API_KEY → ~/.dsh/.credentials.yaml
  （或环境变量 DSH_CREDENTIALS 指向的文件，YAML 里一行 `DEEPSEEK_API_KEY: ...`）。
- 可选代理：环境变量 DEBATE_PROXY（如 http://127.0.0.1:7897），只作用于 codex 子进程。

CLI 用法：
    python debate_ai.py [--rounds 3] [--ds-model deepseek-flash] [--gpt-model gpt-6-luna]
                        [--topic "..."] [--out 文件]
输出：逐轮打印，完整记录写进 UTF-8 文本文件（默认 .tmp/debate/）。

桌面版 debate_room.py 复用本模块的 gpt_request / ds_request / 评审函数 / ds_balance。
本模块不打印、不返回任何 API Key；密钥只在发起请求的那一刻读取。
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

# pythonw.exe（桌面快捷方式）下没有控制台，sys.stdout / sys.stderr 是 None，不能 reconfigure
if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None:
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.abspath(__file__))
TMP = os.path.join(ROOT, ".tmp", "debate")
# DeepSeek Key 的备用来源（首选是环境变量 DEEPSEEK_API_KEY）
CRED = os.environ.get("DSH_CREDENTIALS") or os.path.join(
    os.path.expanduser("~"), ".dsh", ".credentials.yaml")


class DebateCancelled(Exception):
    """辩手调用被主持人终止（不再发起新请求 / 不再重试）。"""


def find_codex():
    """定位本机 codex CLI：CODEX_BIN 环境变量 → PATH → Codex 安装目录里最新的 codex.exe。"""
    env_bin = (os.environ.get("CODEX_BIN") or "").strip().strip('"')
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    which = shutil.which("codex")
    if which:
        return which
    import glob
    local = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    cands = glob.glob(os.path.join(local, "OpenAI", "Codex", "bin", "*", "codex.exe"))
    if not cands:
        raise RuntimeError(
            "找不到 codex CLI：请先安装并用 ChatGPT 账号登录 Codex，"
            "或把 codex 放进 PATH / 设置环境变量 CODEX_BIN 指向它")
    return max(cands, key=os.path.getmtime)


# 惰性解析：GUI 导入本模块时，即使暂时找不到 codex 也不该整窗崩掉。
CODE = None
# 可选代理（只给 codex 子进程用）；不设置时沿用当前环境已有的代理环境变量
PROXY = (os.environ.get("DEBATE_PROXY") or "").strip()


def get_codex():
    global CODE
    if CODE is None:
        CODE = find_codex()
    return CODE


TOPIC = "AI 时代，普通年轻人该不该把「学会用 AI」当作主要出路？"

STANCE = {
    "gpt": (
        "正方（ChatGPT）。立场：不该把全部希望押在个人学 AI 上。"
        "AI 使用能力可以帮助个人适应技术变化，但解决不了技术进步带来的就业总量和分配问题；"
        "岗位从 10 个变 3 个、信任门槛不会自动降低，这些都是个人努力填不平的结构性缺口。"
    ),
    "ds": (
        "反方（DeepSeek）。立场：对普通人来说，学 AI、拿它做东西，就是眼下最实在的出路之一。"
        "别空着手等别人给位置；先用 AI 做出能被真实的人使用的东西，换来第一件小责任，"
        "再把信任一点点攒起来。就业形式也会变，自雇、接活不再只是「进公司上班」一条路。"
        "同时承认单干有风险、制度保障不可缺。"
    ),
}

RULES = (
    "这是辩论赛，不是闲聊。要求：\n"
    "1. 直接输出你的发言正文，不加「正方：」「反方：」之类前缀，不用 Markdown 标题或加粗。\n"
    "2. 每次发言控制在 {limit} 个汉字左右，短句、口语、锋利、有来有回。\n"
    "3. 必须正面回应对方上一轮的关键论点，再推进自己的立场；可举具体例子，不复读已说过的话。\n"
    "4. 不要调用任何工具，不要读取或修改文件，不要解释规则。\n"
    "5. 记录里出现「主持人」时，那是主持人插话，双方都必须把主持人的话纳入上下文并作出回应。\n"
)

CHAT_NAME = {"gpt": "ChatGPT", "ds": "DeepSeek"}

CHAT_RULES = (
    "这是「双 AI 辩论室」的聊天模式，不是辩论赛。要求：\n"
    "1. 直接输出你要说的话，不加「ChatGPT：」「DeepSeek：」之类前缀，不用 Markdown 标题或加粗。\n"
    "2. 像在群聊里跟朋友说话一样自然、口语、简短：一般一两句到一小段，不超过 {limit} 个汉字。\n"
    "3. 房间里还有主持人和另一位 AI。另一位 AI 的发言和主持人的话一样，都是你亲眼看到的真实聊天内容，"
    "不是转述、不是背景资料。每次开口前先读懂它最近说了什么，自然地接上：同意、反对、补充或追问都行，"
    "不要装没看见，也不要只顾着对主持人说话。\n"
    "4. 主持人点名让谁回答，谁就回答；主持人问「你们」时，两位都可以各自表态，同时接上另一位 AI 的话。\n"
    "5. 这里没有正方反方、没有立场要守，不要再以辩手身份立论或答辩；除非主持人主动挑起争论。\n"
    "6. 不要调用任何工具，不要读取或修改文件，不要解释规则。\n"
)


def load_ds_key():
    """读取 DeepSeek API Key：优先环境变量 DEEPSEEK_API_KEY，其次 ~/.dsh/.credentials.yaml。"""
    env_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip().strip('"').strip("'")
    if env_key:
        return env_key
    try:
        with open(CRED, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        raise RuntimeError(
            "找不到 DeepSeek API Key：请设置环境变量 DEEPSEEK_API_KEY，或把 "
            "DEEPSEEK_API_KEY: <你的 key> 写进 %s" % CRED)
    m = re.search(r"DEEPSEEK_API_KEY:\s*([^\s#]+)", text)
    if not m:
        raise RuntimeError("%s 里找不到 DEEPSEEK_API_KEY" % CRED)
    return m.group(1).strip().strip('"').strip("'")


# 惰性读取：导入模块不读密钥；只有真正要发请求时才读。
DS_KEY = None
DS_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get_ds_key():
    global DS_KEY
    if DS_KEY is None:
        DS_KEY = load_ds_key()
    return DS_KEY


def build_system(side, topic, limit, stance=None, mode="debate"):
    """拼某一方的系统提示词。stance 为空时用默认立场；mode="chat" 时是自由聊天人设。"""
    if mode == "chat":
        other = "DeepSeek" if side == "gpt" else "ChatGPT"
        topic_line = ("\n当前话题：" + topic.strip()) if (topic or "").strip() else ""
        return (
            "你是 %s，正在「双 AI 辩论室」的聊天模式里。这是一个三个人的聊天室：主持人、你（%s）、"
            "另一位 AI（%s）。你们三位看到的是同一条按时间排列的完整聊天记录——包括另一位 AI 说过的每一句话；"
            "记录是真实发生的对话，不是示例，也不是需要你转述的材料。" % (CHAT_NAME[side], CHAT_NAME[side], other)
            + topic_line + "\n\n" + CHAT_RULES.format(limit=limit)
        )
    who = "正方（ChatGPT）" if side == "gpt" else "反方（DeepSeek）"
    stance_text = (stance or "").strip() or STANCE[side]
    return (
        "你是一位敏锐、犀利的中文辩论选手，" + stance_text + "\n辩题：" + topic + "\n\n"
        + RULES.format(limit=limit)
    )


def history_lines(topic, history, mode="debate", me=None):
    """把共享上下文（含对方发言与主持人插话）拼成提示词里的发言记录。

    mode="chat" 且给出 me（"gpt"/"ds"）时，给两位 AI 的发言标注「你」/「另一位 AI」，
    让模型一眼分清哪句是自己的、哪句是对手的。
    """
    if mode == "chat":
        if me:
            lines = ["群里此刻的对话记录（按时间顺序）——这是你们三位真实说过的话："]
        else:
            lines = ["群里此刻的对话记录（按时间顺序）："]
        if not history:
            lines.append("（还没有人说话。）")
    else:
        lines = ["辩题：" + topic, "", "目前发言记录："]
        if not history:
            lines.append("（还没有人发言，你先立论。）")
    for side, name, text in history:
        if mode == "chat" and me and side in ("gpt", "ds"):
            name = name + ("（你）" if side == me else "（另一位 AI）")
        lines.append("[%s] %s" % (name, text))
    return lines


def _peer_reminder(side, history):
    """聊天模式用：把另一位 AI 最近一条发言单独点出来，提醒模型接话。没有则返回 None。"""
    for s, name, text in reversed(list(history or [])):
        if s in ("gpt", "ds") and s != side:
            snippet = " ".join(str(text).split())
            if len(snippet) > 160:
                snippet = snippet[:160] + "…"
            return ("另一位 AI（%s）最近一条发言是：「%s」。接着它的话来：先接上这句"
                    "（回应、补充、反驳或反问都行），再照顾主持人的话；不要只回答主持人、假装没看见它。"
                    % (name, snippet))
    return None


def _is_stopped(should_stop):
    return bool(should_stop and should_stop())


# ---------------------------------------------------------------- 独立评审
# 两位评审拿到的 user 提示词逐字相同；身份只在 system 里（决定谁在评），
# 评审输入只有：辩题、双方立场、原始发言记录。绝不包含另一方评审的内容。
REVIEW_NAME = {"gpt": "ChatGPT", "ds": "DeepSeek"}
REVIEW_MAX_TOKENS = 3000

REVIEW_RULES = (
    "你现在是独立、严格的辩论评审，评审者是 {name}。你不参与这场辩论，也不为任何一方站队。\n"
    "评审纪律：\n"
    "1. 只依据下面提供的辩题、双方立场与原始发言记录作判断，不要假设记录之外还有别的发言或资料。\n"
    "2. 这是独立评审：你看不到另一位评审的意见，也不要猜测对方会怎么评。只写你自己的判断。\n"
    "3. 不要为了显得中立而刻意判平。如果一方论证明显更强，就明确说出来并给出理由；如果确实势均力敌，也要说清楚依据。\n"
    "4. 重点看论证质量：论点是否清楚、论据是否支撑结论、推理有没有漏洞、有没有正面回应对方的核心挑战、"
    "有没有把事实、推测和断言区分开。\n"
    "5. 用中文写，用 Markdown 小标题分节；每节直接给结论和来自记录的论据，不要空话套话。"
)

REVIEW_SECTIONS = [
    "双方各自的核心论点是什么？论证质量如何（论据、推理、结构）？",
    "各自有没有逻辑漏洞、偷换概念或未经验证的推断？",
    "各自有没有真正回应对方的质疑与攻击？回应得怎么样？",
    "哪些判断有事实或现实依据，哪些只是推测或没有依据的断言？",
    "各自最有说服力的一点是什么？",
    "各自最明显的不足是什么？",
    "如果各自重来一次，最该改进什么？",
    "你的独立结论：双方各自表现如何、谁在这场辩论中更有说服力、为什么？",
]


def build_review_prompt(side, topic, stance_gpt, stance_ds, record_text):
    """生成独立评审的 (system, user)。side 只影响 system 里的评审者身份，user 两位评审完全相同。"""
    system = REVIEW_RULES.format(name=REVIEW_NAME[side])
    user = (
        "请独立评审下面这场辩论。\n\n"
        "【辩题】\n" + topic + "\n\n"
        "【正方立场（ChatGPT）】\n" + stance_gpt + "\n\n"
        "【反方立场（DeepSeek）】\n" + stance_ds + "\n\n"
        "【原始发言记录】\n" + record_text + "\n\n"
        "【评审要求】\n请逐项回答，用 Markdown 二级标题分节：\n"
        + "\n".join("%d. %s" % (i + 1, s) for i, s in enumerate(REVIEW_SECTIONS))
        + "\n\n最后请单独给出结论：谁在这场辩论中更有说服力，为什么。"
    )
    return system, user


def render_transcript(transcript):
    """把逐条发言记录拼成给评审看的原始记录文本（只含原始发言与主持人插话，不含任何评审结果）。"""
    blocks = []
    for item in transcript or []:
        side = item.get("side")
        text = (item.get("text") or "").strip()
        ts = item.get("time") or ""
        if side == "host":
            blocks.append("【主持人插话 · %s】\n%s" % (ts, text))
        elif side == "gpt":
            blocks.append("【第 %d 轮 · 正方 ChatGPT】\n%s" % (int(item.get("round") or 0), text))
        elif side == "ds":
            blocks.append("【第 %d 轮 · 反方 DeepSeek】\n%s" % (int(item.get("round") or 0), text))
    return "\n\n".join(blocks) if blocks else "（没有发言记录）"


def gpt_review_request(topic, stance_gpt, stance_ds, record_text, model, workdir=None,
                       timeout=600, should_stop=None):
    """ChatGPT（codex CLI）独立评审。返回 {"text", "tokens"}。"""
    system, user = build_review_prompt("gpt", topic, stance_gpt, stance_ds, record_text)
    prompt = system + "\n\n" + user
    return _codex_exec(prompt, model, workdir, timeout=timeout, should_stop=should_stop,
                       retries=2, warn_name="ChatGPT 评审")


def ds_review_request(topic, stance_gpt, stance_ds, record_text, model, workdir=None,
                      timeout=300, should_stop=None):
    """DeepSeek API 独立评审（低温度、长输出）。返回 {"text", "usage"}。workdir 仅用于与 gpt 评审统一签名。"""
    system, user = build_review_prompt("ds", topic, stance_gpt, stance_ds, record_text)
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    return _deepseek_chat(messages, model, max_tokens=REVIEW_MAX_TOKENS, temperature=0.3,
                          timeout=timeout, should_stop=should_stop, retries=2)


# ---------------------------------------------------------------- 底层调用
def _deepseek_chat(messages, model, max_tokens=1200, temperature=0.85, timeout=90,
                   should_stop=None, retries=3):
    """底层 DeepSeek chat/completions 调用（带重试，不打印、不记录密钥）。返回 {"text", "usage"}。"""
    if _is_stopped(should_stop):
        raise DebateCancelled()
    body = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_err = None
    total_tries = max(1, int(retries))
    for attempt in range(total_tries):
        if _is_stopped(should_stop):
            raise DebateCancelled()
        try:
            req = urllib.request.Request(
                "https://api.deepseek.com/chat/completions",
                data=data,
                headers={
                    "Authorization": "Bearer " + _get_ds_key(),
                    "Content-Type": "application/json",
                },
            )
            with DS_OPENER.open(req, timeout=timeout) as r:
                j = json.loads(r.read().decode("utf-8"))
            txt = (j["choices"][0]["message"].get("content") or "").strip()
            if txt:
                usage = {}
                for k, v in (j.get("usage") or {}).items():
                    if isinstance(v, (int, float)):
                        usage[k] = int(v)
                return {"text": txt, "usage": usage}
            last_err = RuntimeError("DeepSeek 返回空内容")
        except Exception as e:  # noqa: BLE001
            last_err = e
        if _is_stopped(should_stop):
            raise DebateCancelled()
        if attempt + 1 < total_tries:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("DeepSeek 调用失败: %r" % (last_err,))


def ds_request(topic, history, limit, model, stance=None, timeout=90, should_stop=None,
               mode="debate"):
    """调用 DeepSeek API 生成反方发言（mode="chat" 时是聊天回复）。返回 {"text", "usage"}。"""
    if _is_stopped(should_stop):
        raise DebateCancelled()
    system = build_system("ds", topic, limit, stance, mode=mode)
    lines = history_lines(topic, history, mode=mode, me="ds")
    lines.append("")
    if mode == "chat":
        # 把对方 AI 最近一句单独点出来：聊天模式下两位要互相接话，不能只对着主持人说
        note = _peer_reminder("ds", history)
        if note:
            lines.append(note)
            lines.append("")
        lines.append("现在轮到你（DeepSeek）在聊天里说话：像群聊里的朋友一样自然回应。只输出你要说的内容。")
    else:
        lines.append("现在轮到你以「反方（DeepSeek）」身份发言。只输出发言正文。")
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]
    return _deepseek_chat(messages, model, max_tokens=1200, temperature=0.85,
                          timeout=timeout, should_stop=should_stop, retries=3)


def ds_speak(topic, history, limit, model, stance=None):
    """兼容旧调用：返回发言文本。"""
    return ds_request(topic, history, limit, model, stance=stance)["text"]


def ds_balance(timeout=10):
    """查询 DeepSeek 账户余额（币种、总额）。失败返回 None，不抛异常、不记录密钥。"""
    try:
        req = urllib.request.Request(
            "https://api.deepseek.com/user/balance",
            headers={"Authorization": "Bearer " + _get_ds_key()},
        )
        with DS_OPENER.open(req, timeout=timeout) as r:
            j = json.loads(r.read().decode("utf-8"))
        infos = j.get("balance_infos") or []
        info = next((x for x in infos if x.get("currency") == "CNY"), infos[0] if infos else None)
        if not info:
            return None
        return {"currency": info.get("currency") or "CNY", "total": float(info.get("total_balance"))}
    except Exception:  # noqa: BLE001
        return None


def parse_codex_tokens(text):
    """从 codex CLI 的 stderr 里解析 'tokens used' 数字（可能带千分位逗号）。"""
    m = re.search(r"tokens used\s*\n?\s*([\d,]+)", text or "", re.I)
    if not m:
        m = re.search(r"tokens used[:\s]+([\d,]+)", text or "", re.I)
    if not m:
        return 0
    try:
        return int(m.group(1).replace(",", ""))
    except ValueError:
        return 0


def _codex_exec(prompt, model, workdir, timeout=240, should_stop=None, retries=2,
                warn_name="ChatGPT"):
    """底层 codex CLI 调用（带重试）。返回 {"text": str, "tokens": int}。

    tokens 为 codex 自报的 'tokens used'；拿不到时为 0。
    每次尝试用独立的输出文件，避免并发/残留串台。
    """
    if _is_stopped(should_stop):
        raise DebateCancelled()
    env = dict(os.environ)
    env.pop("OPENAI_BASE_URL", None)
    env.pop("OPENAI_API_KEY", None)
    if PROXY:
        env["HTTP_PROXY"] = PROXY
        env["HTTPS_PROXY"] = PROXY
        env["ALL_PROXY"] = PROXY
    env["PYTHONIOENCODING"] = "utf-8"

    os.makedirs(TMP, exist_ok=True)
    code = get_codex()
    last_err = None
    total_tries = max(1, int(retries))
    for attempt in range(total_tries):
        if _is_stopped(should_stop):
            raise DebateCancelled()
        fd, out_file = tempfile.mkstemp(prefix="codex_last_", suffix=".txt", dir=TMP)
        os.close(fd)
        try:
            os.remove(out_file)  # 让 codex 的 -o 自己写
        except OSError:
            pass
        cmd = [
            code, "exec",
            "-c", "model_provider=openai",
        ]
        if (model or "").strip():
            cmd += ["-c", "model=" + model.strip()]
        cmd += [
            "--skip-git-repo-check", "--ephemeral",
            "-s", "read-only",
            "-o", out_file,
            prompt,
        ]
        try:
            p = subprocess.run(
                cmd, input="", cwd=workdir, env=env, timeout=timeout,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            if _is_stopped(should_stop):
                raise DebateCancelled()
            err_text = p.stderr.decode("utf-8", errors="replace")
            tokens = parse_codex_tokens(err_text)
            if not tokens and p.stdout:
                tokens = parse_codex_tokens(p.stdout.decode("utf-8", errors="replace"))
            if os.path.exists(out_file):
                txt = open(out_file, "r", encoding="utf-8-sig").read().strip()
                if txt:
                    return {"text": txt, "tokens": tokens}
            tail = err_text.strip().splitlines()[-4:]
            last_err = "codex rc=%s stderr=%s" % (p.returncode, " | ".join(tail))
        except DebateCancelled:
            raise
        except subprocess.TimeoutExpired:
            last_err = "codex 超时 (%ss)" % timeout
        except Exception as e:  # noqa: BLE001
            last_err = repr(e)
        finally:
            try:
                os.remove(out_file)
            except OSError:
                pass
        if sys.stdout is not None:  # pythonw 没有控制台，print 会报错并掩盖真正的失败原因
            print("  [warn] %s 第 %d 次失败: %s" % (warn_name, attempt + 1, last_err), flush=True)
        if _is_stopped(should_stop):
            raise DebateCancelled()
        if attempt + 1 < total_tries:
            time.sleep(3)
    raise RuntimeError("codex 调用失败: %s" % last_err)


def gpt_request(topic, history, limit, model, workdir, timeout=240, stance=None, should_stop=None,
                mode="debate"):
    """调用本机 codex CLI（ChatGPT 登录态）生成正方发言（mode="chat" 时是聊天回复）。
    返回 {"text": str, "tokens": int}。
    """
    if _is_stopped(should_stop):
        raise DebateCancelled()
    system = build_system("gpt", topic, limit, stance, mode=mode)
    lines = history_lines(topic, history, mode=mode, me="gpt")
    lines.append("")
    if mode == "chat":
        note = _peer_reminder("gpt", history)
        if note:
            lines.append(note)
            lines.append("")
        lines.append("现在轮到你（ChatGPT）在聊天里说话：像群聊里的朋友一样自然回应。只输出你要说的内容。")
    else:
        lines.append("现在轮到你以「正方（ChatGPT）」身份发言。只输出发言正文。")
    prompt = system + "\n" + "\n".join(lines)
    return _codex_exec(prompt, model, workdir, timeout=timeout, should_stop=should_stop,
                       retries=2, warn_name="ChatGPT")


def gpt_speak(topic, history, limit, model, workdir, timeout=240, stance=None):
    """兼容旧调用：返回发言文本。"""
    return gpt_request(topic, history, limit, model, workdir, timeout=timeout, stance=stance)["text"]


def clean(txt):
    """去掉模型可能自作主张加的身份前缀 / 包裹引号。"""
    # 只认「正方：」「【反方】」「反方（DeepSeek）:」这类纯身份标签；
    # 正文里的「正方第一次发言，回应……：」这种正常句子不能误删。
    txt = re.sub(
        r"^\s*[\[【]?(正方|反方)(?:（[^）\n]{0,12}）|\([^)\n]{0,12}\))?"
        r"[^\[\]【】\n:：，。！？；、,.!?;]{0,8}[\]】]?\s*[:：]\s*",
        "", txt,
    )
    txt = txt.strip().strip('"“”').strip()
    return txt


def main():
    ap = argparse.ArgumentParser(description="ChatGPT vs DeepSeek 自动辩论")
    ap.add_argument("--rounds", type=int, default=3, help="回合数（每回合双方各发言一次）")
    ap.add_argument("--ds-model", default="deepseek-flash")
    ap.add_argument("--gpt-model", default="gpt-6-luna")
    ap.add_argument("--limit", type=int, default=280, help="每次发言字数上限（提示用）")
    ap.add_argument("--topic", default=TOPIC)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    os.makedirs(TMP, exist_ok=True)
    workdir = os.path.join(TMP, "codex_work")
    os.makedirs(workdir, exist_ok=True)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = args.out or os.path.join(TMP, "debate-%s.txt" % stamp)
    history = []

    def log(line=""):
        print(line, flush=True)
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("双 AI 辩论赛  %s\n" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        f.write("辩题：%s\n" % args.topic)
        f.write("正方：ChatGPT（codex CLI，%s）\n" % args.gpt_model)
        f.write("反方：DeepSeek（API，%s）\n" % args.ds_model)
        f.write("回合数：%d\n" % args.rounds)
        f.write("=" * 60 + "\n\n")

    t0 = time.time()
    try:
        for r in range(1, args.rounds + 1):
            log("【第 %d 轮 · 正方 ChatGPT】" % r)
            t = time.time()
            res = gpt_request(args.topic, history, args.limit, args.gpt_model, workdir)
            txt = clean(res["text"])
            history.append(("gpt", "正方·ChatGPT", txt))
            log(txt)
            log("（%.1fs · %d 字 · tokens %s）\n" % (time.time() - t, len(txt), res["tokens"] or "—"))

            log("【第 %d 轮 · 反方 DeepSeek】" % r)
            t = time.time()
            res = ds_request(args.topic, history, args.limit, args.ds_model)
            txt = clean(res["text"])
            history.append(("ds", "反方·DeepSeek", txt))
            log(txt)
            log("（%.1fs · %d 字 · tokens %s）\n" % (
                time.time() - t, len(txt), res["usage"].get("total_tokens", "—")))
    finally:
        log("=" * 60)
        log("总耗时 %.1fs" % (time.time() - t0))
        print("\n记录已写入：" + out_path, flush=True)


if __name__ == "__main__":
    main()
