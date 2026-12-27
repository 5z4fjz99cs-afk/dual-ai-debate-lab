#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""双 AI 辩论室 · DUAL AI DEBATE LAB

ChatGPT（codex CLI · 正方） vs DeepSeek（API · 反方），你当主持人。
运行：python debate_room.py（依赖：pip install -r requirements.txt）

设计要点：
- 打开即待机：构造窗口、定时器、界面都不调用任何模型/接口；只有点「开始辩论」才启动后台线程。
- 后台线程 DebateWorker 负责轮流调用 debate_ai.gpt_request / ds_request；UI 只通过 Qt 信号更新。
- 暂停：request_pause() 清掉 resume 闸门，线程在发起下一个请求前必须等闸门放开；
  在途的那个请求返回后会显示出来，但不会再发起新请求。
- 终止：stop 事件让线程在下一个检查点抛 DebateCancelled，不再进下一轮、不再重试。
- 存档：主线程在每次发言/主持人插话/状态变化后追加写 TXT 并立即关闭文件（自动落盘）。
- 密钥：不进入界面、不写入日志；只在发起请求时读取（环境变量 DEEPSEEK_API_KEY 或 ~/.dsh/.credentials.yaml）。
"""
import datetime
import html as htmlmod
import os
import sys
import threading
import time

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFont, QIcon, QPainter, QColor, QPixmap
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QLineEdit, QPlainTextEdit, QTextBrowser, QPushButton, QSpinBox,
    QComboBox, QFrame, QSizePolicy, QDialog, QFileDialog, QMessageBox,
)

import debate_ai as engine

ROOT = os.path.dirname(os.path.abspath(__file__))
RECORDS_DIR = os.path.join(ROOT, "debate_records")

# 配色
C_GPT = "#1ec998"     # ChatGPT 青绿
C_DS = "#5b8cff"      # DeepSeek 蓝
C_HOST = "#e0a83e"    # 主持人 琥珀
C_TEXT = "#e8ecf4"
C_MUTED = "#8a94ab"

PLACEHOLDER_GPT = (
    '<div style="color:#56627a; text-align:center; margin-top:70px; font-size:13px;">'
    '等待开始…<br><br>点击下方「开始辩论」<br>ChatGPT 正方先立论</div>'
)
PLACEHOLDER_DS = (
    '<div style="color:#56627a; text-align:center; margin-top:70px; font-size:13px;">'
    '等待开始…<br><br>ChatGPT 发言后<br>DeepSeek 反方回应</div>'
)
PLACEHOLDER_CHAT_GPT = (
    '<div style="color:#56627a; text-align:center; margin-top:70px; font-size:13px;">'
    '聊天模式<br><br>在下面说一句<br>ChatGPT 会回应你</div>'
)
PLACEHOLDER_CHAT_DS = (
    '<div style="color:#56627a; text-align:center; margin-top:70px; font-size:13px;">'
    '聊天模式<br><br>ChatGPT 说完后<br>DeepSeek 也会回应你</div>'
)


def fmt_int(n):
    try:
        return "{:,}".format(int(n))
    except (TypeError, ValueError):
        return "—"


def fmt_time(sec):
    sec = max(0, int(sec))
    return "%02d:%02d" % (sec // 60, sec % 60)


def _repolish(w):
    w.style().unpolish(w)
    w.style().polish(w)
    w.update()


class DebateWorker(QThread):
    """一场辩论的后台执行者。只碰自己的 history（加锁）和注入的请求函数。"""

    sig_thinking = Signal(int, str)      # 轮次，side
    sig_message = Signal(dict)           # 一条发言
    sig_metrics = Signal(dict)           # {"balance_start": {...}|None}
    sig_error = Signal(dict)             # {"side":..., "message":...}
    sig_done = Signal(str)               # completed / stopped / error

    def __init__(self, *, run_id, topic, stance_gpt, stance_ds, rounds, limit,
                 gpt_model, ds_model, gpt_fn=None, ds_fn=None, balance_fn=None,
                 workdir=None, parent=None):
        super().__init__(parent)
        self.run_id = run_id
        self.topic = topic
        self.stance_gpt = stance_gpt
        self.stance_ds = stance_ds
        self.rounds = rounds
        self.limit = limit
        self.gpt_model = gpt_model
        self.ds_model = ds_model
        self._gpt_fn = gpt_fn or engine.gpt_request
        self._ds_fn = ds_fn or engine.ds_request
        self._balance_fn = balance_fn if balance_fn is not None else engine.ds_balance
        self.workdir = workdir or os.path.join(engine.TMP, "codex_work")
        self.history = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()

    # ---- 主线程调用（只设置事件 / 加锁追加） ----
    def request_pause(self):
        self._resume.clear()

    def request_resume(self):
        self._resume.set()

    def stop(self):
        self._stop.set()
        self._resume.set()

    def add_host_message(self, text):
        with self._lock:
            self.history.append(("host", "主持人", text))

    # ---- 线程内部 ----
    def _wait_runnable(self):
        while not self._resume.wait(0.05):
            if self._stop.is_set():
                raise engine.DebateCancelled()
        if self._stop.is_set():
            raise engine.DebateCancelled()

    def _balance(self):
        if self._balance_fn is None:
            return None
        try:
            return self._balance_fn()
        except Exception:  # noqa: BLE001
            return None

    def run(self):
        reason = "completed"
        side = None
        try:
            self._wait_runnable()
            self.sig_metrics.emit({"balance_start": self._balance()})
            for r in range(1, self.rounds + 1):
                for s in ("gpt", "ds"):
                    side = s
                    self._wait_runnable()
                    self.sig_thinking.emit(r, s)
                    with self._lock:
                        hist = list(self.history)
                    t0 = time.time()
                    if s == "gpt":
                        res = self._gpt_fn(
                            self.topic, hist, self.limit, self.gpt_model, self.workdir,
                            stance=self.stance_gpt, should_stop=self._stop.is_set,
                        )
                        usage = {}
                        tokens = int(res.get("tokens") or 0)
                        usage = {"total_tokens": tokens}
                        extra = {"tokens": tokens}
                    else:
                        res = self._ds_fn(
                            self.topic, hist, self.limit, self.ds_model,
                            stance=self.stance_ds, should_stop=self._stop.is_set,
                        )
                        usage = {k: int(v) for k, v in (res.get("usage") or {}).items()
                                 if isinstance(v, (int, float))}
                        tokens = int(usage.get("total_tokens") or 0)
                        extra = {"tokens": tokens, "usage": usage, "balance": self._balance()}
                    if self._stop.is_set():
                        raise engine.DebateCancelled()
                    text = engine.clean(str(res.get("text") or ""))
                    if not text:
                        raise RuntimeError("模型返回了空内容")
                    elapsed = time.time() - t0
                    name = "正方·ChatGPT" if s == "gpt" else "反方·DeepSeek"
                    with self._lock:
                        self.history.append((s, name, text))
                    msg = {
                        "side": s, "round": r, "text": text, "elapsed": elapsed,
                        "time": datetime.datetime.now().strftime("%H:%M:%S"),
                        "chars": len(text), "tokens": tokens, "usage": usage,
                    }
                    msg.update(extra)
                    self.sig_message.emit(msg)
        except engine.DebateCancelled:
            reason = "stopped"
        except Exception as e:  # noqa: BLE001
            if self._stop.is_set():
                reason = "stopped"
            else:
                reason = "error"
                self.sig_error.emit({"side": side, "message": str(e) or repr(e)})
        self.sig_done.emit(reason)


class ChatWorker(QThread):
    """聊天模式的常驻后台线程：等主持人发话 → 依次让 ChatGPT、DeepSeek 各回一条。

    - 不会自己找话聊：没有主持人消息时线程只在条件变量上等待，不调用任何接口。
    - 主持人每发一句就是一个任务：两位各回一条（按 ChatGPT → DeepSeek 顺序）。
      回复期间主持人还可以继续说，新消息立刻写进共享历史；排在后面的任务会看到它。
    - 某一位调用失败只影响他这一条：记录错误，继续处理下一位、继续等下一句，不终止整段聊天。
    """

    sig_thinking = Signal(int, str)      # run_id, side
    sig_message = Signal(dict)           # 一条回复
    sig_metrics = Signal(dict)           # {"balance_start": {...}|None}
    sig_error = Signal(dict)             # {"side":..., "message":...}
    sig_batch_done = Signal(int)         # 一个任务（两位各一次尝试）结束，回到待命

    def __init__(self, *, run_id, topic, limit, gpt_model, ds_model,
                 gpt_fn=None, ds_fn=None, balance_fn=None, workdir=None, parent=None):
        super().__init__(parent)
        self.run_id = run_id
        self.topic = topic
        self.limit = limit
        self.gpt_model = gpt_model
        self.ds_model = ds_model
        self._gpt_fn = gpt_fn or engine.gpt_request
        self._ds_fn = ds_fn or engine.ds_request
        self._balance_fn = balance_fn if balance_fn is not None else engine.ds_balance
        self.workdir = workdir or os.path.join(engine.TMP, "codex_work")
        self.history = []
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._queue = []          # 待回复任务（主持人每发一句一个），受 _cv 保护
        self._balance_started = False

    # ---- 主线程调用（只加锁追加 / 设置事件） ----
    def enqueue_host(self, text, *, topic, limit, gpt_model, ds_model):
        with self._cv:
            self.history.append(("host", "主持人", text))
            self._queue.append({
                "topic": topic, "limit": limit,
                "gpt_model": gpt_model, "ds_model": ds_model,
            })
            self._cv.notify_all()

    def stop(self):
        self._stop.set()
        with self._cv:
            self._cv.notify_all()

    # ---- 线程内部 ----
    def _balance(self):
        if self._balance_fn is None:
            return None
        try:
            return self._balance_fn()
        except Exception:  # noqa: BLE001
            return None

    def run(self):
        while True:
            with self._cv:
                while not self._queue and not self._stop.is_set():
                    self._cv.wait(0.1)
                if self._stop.is_set():
                    return
                job = self._queue.pop(0)
            if not self._balance_started:
                self._balance_started = True
                self.sig_metrics.emit({"balance_start": self._balance()})
            for s in ("gpt", "ds"):
                if self._stop.is_set():
                    return
                self.sig_thinking.emit(self.run_id, s)
                with self._lock:
                    hist = list(self.history)
                t0 = time.time()
                try:
                    if s == "gpt":
                        res = self._gpt_fn(
                            job["topic"], hist, job["limit"], job["gpt_model"], self.workdir,
                            stance=None, should_stop=self._stop.is_set, mode="chat",
                        )
                        tokens = int(res.get("tokens") or 0)
                        usage = {"total_tokens": tokens}
                        extra = {"tokens": tokens}
                    else:
                        res = self._ds_fn(
                            job["topic"], hist, job["limit"], job["ds_model"],
                            stance=None, should_stop=self._stop.is_set, mode="chat",
                        )
                        usage = {k: int(v) for k, v in (res.get("usage") or {}).items()
                                 if isinstance(v, (int, float))}
                        tokens = int(usage.get("total_tokens") or 0)
                        extra = {"tokens": tokens, "usage": usage, "balance": self._balance()}
                except engine.DebateCancelled:
                    return
                except Exception as e:  # noqa: BLE001
                    if self._stop.is_set():
                        return
                    self.sig_error.emit({"side": s, "message": str(e) or repr(e)})
                    continue
                if self._stop.is_set():
                    return
                text = engine.clean(str(res.get("text") or ""))
                if not text:
                    self.sig_error.emit({"side": s, "message": "模型返回了空内容"})
                    continue
                with self._lock:
                    self.history.append((s, engine.CHAT_NAME[s], text))
                msg = {
                    "side": s, "text": text, "elapsed": time.time() - t0,
                    "time": datetime.datetime.now().strftime("%H:%M:%S"),
                    "chars": len(text), "tokens": tokens, "usage": usage,
                }
                msg.update(extra)
                self.sig_message.emit(msg)
            if self._stop.is_set():
                return
            self.sig_batch_done.emit(self.run_id)


REVIEW_LABEL = {"gpt": "ChatGPT 评审", "ds": "DeepSeek 评审"}
REVIEW_SIDE_NAME = {"gpt": "ChatGPT", "ds": "DeepSeek"}
REVIEW_METHOD = {"gpt": "codex CLI", "ds": "DeepSeek API"}


def blank_review(side):
    """一份评审的初始状态（waiting / running / done / failed）。"""
    return {
        "side": side, "status": "waiting", "text": "", "error": "",
        "model": "", "time": "", "elapsed": 0.0,
        "tokens": 0, "usage": {}, "path": "", "save_error": "",
    }


def write_atomic(path, text):
    """先写临时文件再原子替换，避免写到一半留下残缺文件。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


class ReviewWorker(QThread):
    """一次独立评审调用的后台线程。

    只接收一场辩论的冻结快照（辩题 / 双方立场 / 原始记录文本）：
    ChatGPT 评审与 DeepSeek 评审各起一个线程、各自独立的上下文，
    互相看不到对方的评审，也看不到 UI 上的任何后续状态。
    """

    sig_done = Signal(dict)      # {"side","run_id","ok","text"/"error","tokens","usage","elapsed"}

    def __init__(self, *, side, run_id, topic, stance_gpt, stance_ds, record_text,
                 model, workdir=None, fn=None, parent=None):
        super().__init__(parent)
        self.side = side
        self.run_id = run_id
        self.topic = topic
        self.stance_gpt = stance_gpt
        self.stance_ds = stance_ds
        self.record_text = record_text
        self.model = model
        self.workdir = workdir
        self._fn = fn
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        t0 = time.time()
        side = self.side
        try:
            if self._stop.is_set():
                raise engine.DebateCancelled()
            fn = self._fn
            if fn is None:
                fn = engine.gpt_review_request if side == "gpt" else engine.ds_review_request
            res = fn(
                self.topic, self.stance_gpt, self.stance_ds, self.record_text,
                self.model, self.workdir, should_stop=self._stop.is_set,
            )
            res = res or {}
            text = (res.get("text") or "").strip()
            if not text:
                raise RuntimeError("评审返回空内容")
            usage = dict(res.get("usage") or {})
            tokens = int(res.get("tokens") or 0)
            if not tokens and usage:
                # DeepSeek 官方 usage 里的 total_tokens（ChatGPT 评审则由 codex 自报）
                tokens = int(usage.get("total_tokens") or 0)
            self.sig_done.emit({
                "side": side, "run_id": self.run_id, "ok": True, "text": text,
                "tokens": tokens,
                "usage": usage,
                "elapsed": time.time() - t0,
            })
        except engine.DebateCancelled:
            self.sig_done.emit({
                "side": side, "run_id": self.run_id, "ok": False,
                "error": "评审已取消", "elapsed": time.time() - t0,
            })
        except Exception as e:  # noqa: BLE001
            self.sig_done.emit({
                "side": side, "run_id": self.run_id, "ok": False,
                "error": str(e) or type(e).__name__, "elapsed": time.time() - t0,
            })


class DebaterPanel(QFrame):
    """一侧辩手的发言窗口。"""

    def __init__(self, side, name, role, accent, letter, subtitle, placeholder, parent=None):
        super().__init__(parent)
        self.side = side
        self.accent = accent
        self.placeholder = placeholder
        self._count = 0
        self.setObjectName("panel")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(10)
        self.avatar = QLabel(letter)
        self.avatar.setObjectName("avatar")
        self.avatar.setProperty("accent", side)
        self.avatar.setFixedSize(38, 38)
        self.avatar.setAlignment(Qt.AlignCenter)
        head.addWidget(self.avatar)

        name_col = QVBoxLayout()
        name_col.setSpacing(1)
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        self.name_label = QLabel(name)
        self.name_label.setObjectName("debaterName")
        self.role_label = QLabel(role)
        self.role_label.setObjectName("roleChip")
        self.role_label.setProperty("accent", side)
        name_row.addWidget(self.name_label)
        name_row.addWidget(self.role_label)
        name_row.addStretch(1)
        name_col.addLayout(name_row)
        self.model_label = QLabel(subtitle)
        self.model_label.setObjectName("modelLabel")
        name_col.addWidget(self.model_label)
        head.addLayout(name_col, 1)

        self.thinking_label = QLabel("● 正在思考…")
        self.thinking_label.setObjectName("thinkingLabel")
        self.thinking_label.setProperty("accent", side)
        self.thinking_label.setVisible(False)
        head.addWidget(self.thinking_label)
        root.addLayout(head)

        line = QFrame()
        line.setObjectName("panelLine")
        line.setFixedHeight(1)
        line.setStyleSheet("background-color: #1b2942; border: none;")
        root.addWidget(line)

        self.chat = QTextBrowser()
        self.chat.setObjectName("chat")
        self.chat.setOpenExternalLinks(False)
        self.chat.setReadOnly(True)
        self.chat.setFrameShape(QFrame.NoFrame)
        self.chat.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.chat.setHtml(placeholder)
        root.addWidget(self.chat, 1)

    def set_model(self, text):
        self.model_label.setText(text)

    def set_thinking(self, on):
        self.thinking_label.setVisible(bool(on))

    def set_placeholder(self, html):
        """换掉空状态引导文案（辩论模式/聊天模式各不一样）。"""
        self.placeholder = html
        if self._count == 0:
            self.chat.setHtml(html)

    def add_message(self, kind, round_no, text, ts, elapsed=None, chars=None, tokens=None,
                    chat=False):
        if self._count == 0:
            self.chat.clear()
        self._count += 1
        safe = htmlmod.escape(text).replace("\n", "<br>")
        if kind == "host":
            label = "主持人" if chat else "主持人插话"
            meta = "%s · %s" % (label, htmlmod.escape(ts))
            bg, border, color, fs = "#2a2416", C_HOST, "#f3e7ce", "13px"
        else:
            parts = ([] if chat else ["第 %d 轮" % round_no]) + [ts]
            if elapsed is not None:
                parts.append("%.1fs" % elapsed)
            if chars is not None:
                parts.append("%d 字" % chars)
            parts.append(("tokens %s" % fmt_int(tokens)) if tokens else "tokens —")
            meta = " · ".join(htmlmod.escape(p) for p in parts)
            bg, border, color, fs = "#18243a", self.accent, C_TEXT, "14px"
        block = (
            '<table width="100%%" cellspacing="0" cellpadding="0" style="margin-top:10px;"><tr><td>'
            '<div style="color:%s; font-size:11px; margin-bottom:4px;">%s</div>'
            '<div style="background-color:%s; border-left:3px solid %s; padding:9px 12px; '
            'color:%s; font-size:%s;">%s</div>'
            '</td></tr></table>'
        ) % (C_MUTED, meta, bg, border, color, fs, safe)
        self.chat.append(block)
        sb = self.chat.verticalScrollBar()
        QTimer.singleShot(0, lambda: sb.setValue(sb.maximum()))

    def add_error(self, message, title="调用失败 · 本场已停止"):
        if self._count == 0:
            self.chat.clear()
        self._count += 1
        safe = htmlmod.escape(message).replace("\n", "<br>")
        block = (
            '<table width="100%%" cellspacing="0" cellpadding="0" style="margin-top:10px;"><tr><td>'
            '<div style="color:#ff8a8a; font-size:11px; margin-bottom:4px;">%s</div>'
            '<div style="background-color:#331a1c; border-left:3px solid #ff6b6b; padding:9px 12px; '
            'color:#ffd9d9; font-size:12px;">%s</div>'
            '</td></tr></table>'
        ) % (htmlmod.escape(title), safe)
        self.chat.append(block)
        sb = self.chat.verticalScrollBar()
        QTimer.singleShot(0, lambda: sb.setValue(sb.maximum()))

    def reset(self):
        self._count = 0
        self.chat.clear()
        self.chat.setHtml(self.placeholder)
        self.set_thinking(False)
        self.chat.verticalScrollBar().setValue(0)


QSS = """
QMainWindow { background-color: #0a0f1c; }
QWidget#root { background-color: #0a0f1c; }
QLabel { color: #dfe6f3; font-size: 13px; }
QLabel#title { font-size: 26px; font-weight: 700; color: #f4f7fd; }
QLabel#subtitle { color: #64718c; font-size: 10px; font-weight: 600; }
QLabel#badge { padding: 5px 14px; border-radius: 13px; font-size: 12px; font-weight: 600;
               background-color: #1a2234; color: #93a1ba; }
QLabel#badge[state="running"] { background-color: #0f352b; color: #36d39a; }
QLabel#badge[state="paused"] { background-color: #3a2c12; color: #f0b443; }
QLabel#badge[state="ended"] { background-color: #16294a; color: #7fb2ff; }
QLabel#badge[state="error"] { background-color: #3b1717; color: #ff8080; }
QLabel#badge[state="review"] { background-color: #2a1f4d; color: #c3a6ff; }
QLabel#roundLabel, QLabel#timerLabel { color: #cfd8e8; font-size: 13px; font-weight: 600;
               padding: 5px 10px; background-color: #121a2c; border-radius: 8px; }
QFrame#panel { background-color: #101728; border: 1px solid #1d2940; border-radius: 14px; }
QLabel#avatar { border-radius: 19px; font-size: 17px; font-weight: 800; }
QLabel#avatar[accent="gpt"] { background-color: #0d5c49; color: #d9fff3; border: 1px solid #1ec998; }
QLabel#avatar[accent="ds"] { background-color: #1b2f6b; color: #dbe5ff; border: 1px solid #5b8cff; }
QLabel#debaterName { font-size: 17px; font-weight: 700; color: #f1f5fc; }
QLabel#roleChip { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 8px; }
QLabel#roleChip[accent="gpt"] { background-color: #0f3a30; color: #3fe0b0; }
QLabel#roleChip[accent="ds"] { background-color: #182a5c; color: #8db1ff; }
QLabel#modelLabel { font-size: 11px; color: #72809b; }
QLabel#thinkingLabel { font-size: 12px; color: #9fb2d4; }
QLabel#thinkingLabel[accent="gpt"] { color: #3fe0b0; }
QLabel#thinkingLabel[accent="ds"] { color: #8db1ff; }
QTextBrowser#chat { background-color: #0b1120; border: 1px solid #182338; border-radius: 10px;
               padding: 4px 8px; font-size: 14px; }
QFrame#control { background-color: #101728; border: 1px solid #1d2940; border-radius: 14px; }
QLineEdit, QPlainTextEdit, QSpinBox, QComboBox {
    background-color: #0d1424; color: #e8edf6; border: 1px solid #24314d; border-radius: 8px;
    padding: 5px 8px; font-size: 13px; selection-background-color: #2d5bd0;
    selection-color: #ffffff;
}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus { border: 1px solid #4d7cff; }
QLineEdit:disabled, QPlainTextEdit:disabled, QSpinBox:disabled, QComboBox:disabled {
    color: #586481; background-color: #0b111e; border-color: #1a2438; }
QPlainTextEdit { font-size: 12px; }
QComboBox QLineEdit { border: none; padding: 0px; background-color: transparent; }
QComboBox QAbstractItemView { background-color: #101728; color: #e8edf6;
    selection-background-color: #23345a; border: 1px solid #24314d; }
QPushButton { background-color: #1a2439; color: #dfe7f5; border: 1px solid #2b3a57;
    border-radius: 8px; padding: 7px 16px; font-size: 13px; font-weight: 600; }
QPushButton:hover { background-color: #22304a; }
QPushButton:pressed { background-color: #182238; }
QPushButton:disabled { background-color: #111827; color: #49546d; border-color: #1a2438; }
QPushButton#startBtn { background-color: #2f6bff; border-color: #2f6bff; color: #ffffff; padding: 8px 22px; }
QPushButton#startBtn:hover { background-color: #4a80ff; }
QPushButton#startBtn:disabled { background-color: #16233f; border-color: #1c2c4e; color: #4c5d84; }
QPushButton#pauseBtn { background-color: #2a2113; border-color: #4a3a1c; color: #f0b443; }
QPushButton#pauseBtn:hover { background-color: #3a2d16; }
QPushButton#pauseBtn:disabled { background-color: #111827; border-color: #1a2438; color: #49546d; }
QPushButton#stopBtn { background-color: transparent; border-color: #4a2626; color: #ff8080; }
QPushButton#stopBtn:hover { background-color: #2c1717; }
QPushButton#stopBtn:disabled { background-color: #111827; border-color: #1a2438; color: #49546d; }
QPushButton#hostSendBtn { background-color: #e0a83e; border-color: #e0a83e; color: #1a1406; }
QPushButton#hostSendBtn:hover { background-color: #f0bd57; }
QPushButton#hostSendBtn:disabled { background-color: #1a1a1a; border-color: #262626; color: #4c4c4c; }
QPushButton#modeBtn { background-color: #0f1626; color: #7f8da8; border: 1px solid #223050;
    border-radius: 9px; padding: 6px 14px; font-size: 13px; font-weight: 600; }
QPushButton#modeBtn:hover { background-color: #172033; color: #b9c7e0; }
QPushButton#modeBtn:checked { background-color: #1f3a6b; color: #dbe8ff; border: 1px solid #4b78e0; }
QPushButton#modeBtn:disabled { background-color: #0c1322; color: #45506a; border-color: #1a2438; }
QLabel#hostChip { color: #e0a83e; font-weight: 700; font-size: 13px; }
QLabel#fieldLabel { color: #7f8ca6; font-size: 12px; }
QLabel#metricsLabel { color: #9fb0cc; font-size: 12px; }
QLabel#costLabel { color: #7f8ca6; font-size: 12px; }
QLabel#noticeLabel { color: #ff9a8a; font-size: 12px; }
QLabel#reviewChip { color: #b9a7ff; font-weight: 700; font-size: 13px; }
QPushButton#reviewGptBtn { background-color: #12261f; border-color: #1f6b52; color: #7fe6c2; }
QPushButton#reviewGptBtn:hover { background-color: #183528; }
QPushButton#reviewGptBtn:disabled { background-color: #111827; border-color: #1a2438; color: #49546d; }
QPushButton#reviewDsBtn { background-color: #131d33; border-color: #2c4a8a; color: #9db8ff; }
QPushButton#reviewDsBtn:hover { background-color: #1a2947; }
QPushButton#reviewDsBtn:disabled { background-color: #111827; border-color: #1a2438; color: #49546d; }
QPushButton#reviewViewBtn { background-color: transparent; border-color: #2a3a5c; color: #b9c7e0; }
QPushButton#reviewViewBtn:hover { background-color: #172033; }
QPushButton#reviewViewBtn:disabled { background-color: #0f1727; border-color: #1a2438; color: #49546d; }
QPushButton#exportBtn { background-color: #2a2113; border-color: #7a5a1f; color: #f0b443; }
QPushButton#exportBtn:hover { background-color: #3a2d16; }
QPushButton#exportBtn:disabled { background-color: #111827; border-color: #1a2438; color: #49546d; }
QLabel#reviewStatus[state="waiting"] { color: #6f7c95; }
QLabel#reviewStatus[state="running"] { color: #f0b443; }
QLabel#reviewStatus[state="done"] { color: #3fe0b0; }
QLabel#reviewStatus[state="failed"] { color: #ff8a8a; }
QLabel#reviewStatus[state="off"] { color: #49546d; }
QTextBrowser#reviewDialogText { background-color: #0b1322; color: #e8ecf4; border: 1px solid #223050;
    border-radius: 10px; padding: 12px; font-size: 13px; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 0px; }
QScrollBar::handle:vertical { background: #26344f; border-radius: 4px; min-height: 24px; }
QScrollBar::handle:vertical:hover { background: #34466a; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""


def review_status_text(rv):
    st = rv.get("status")
    if st == "running":
        return "◌ 评审中…"
    if st == "done":
        if int(rv.get("tokens") or 0):
            return "✓ 已完成 · %s tokens" % fmt_int(int(rv["tokens"]))
        return "✓ 已完成"
    if st == "failed":
        return "✗ 失败 · 可重试"
    return "○ 待评审"


def review_token_line(side, rv):
    """评审的 token 信息（评审独立计，不混进辩论的 Token 行）。"""
    if side == "ds":
        usage = rv.get("usage") or {}
        if usage:
            return "Token：输入 %s / 输出 %s / 合计 %s（DeepSeek 官方 usage）" % (
                fmt_int(usage.get("prompt_tokens", 0)),
                fmt_int(usage.get("completion_tokens", 0)),
                fmt_int(usage.get("total_tokens", rv.get("tokens", 0))),
            )
        return "Token：%s（DeepSeek 官方 usage）" % fmt_int(int(rv.get("tokens") or 0))
    return "Token：%s（codex 自报 tokens used，拿不到时为 0）" % fmt_int(int(rv.get("tokens") or 0))


def build_review_md(side, rv):
    """单份评审的独立存档文本（Markdown）。原始辩论记录不包含在内，也不被改动。"""
    name = REVIEW_SIDE_NAME[side]
    lines = [
        "# %s 评审 · 独立评审" % name,
        "",
        "- 评审者：%s（%s）" % (name, REVIEW_METHOD[side]),
        "- 模型：%s" % (rv.get("model") or "—"),
        "- 评审时间：%s" % (rv.get("time") or "—"),
        "- 用时：%.1fs" % float(rv.get("elapsed") or 0.0),
        "- " + review_token_line(side, rv),
        "- 评审范围：仅依据本场辩论的原始记录与双方立场；未参考另一位评审的意见。",
    ]
    return "\n".join(lines) + "\n\n---\n\n" + (rv.get("text") or "").rstrip() + "\n"


def build_review_view(reviews):
    """「查看评审」对话框里显示的文本：已完成的评审全文 + 未完成方的状态。"""
    blocks = []
    for side in ("gpt", "ds"):
        rv = reviews[side]
        title = "【%s】" % REVIEW_LABEL[side]
        if rv.get("status") == "done":
            head = "%s　模型：%s　用时：%.1fs　Token：%s" % (
                title, rv.get("model") or "—", float(rv.get("elapsed") or 0.0),
                fmt_int(int(rv.get("tokens") or 0)),
            )
            blocks.append(head + "\n\n" + (rv.get("text") or "").rstrip())
        elif rv.get("status") == "failed":
            blocks.append("%s　评审失败：%s" % (title, rv.get("error") or "未知错误"))
        elif rv.get("status") == "running":
            blocks.append("%s　评审中…" % title)
        else:
            blocks.append("%s　尚未评审" % title)
    return "\n\n" + ("\n\n" + "─" * 72 + "\n\n").join(blocks) + "\n"


def build_full_report(frozen, reviews, original_text, exported_at=None):
    """导出用完整报告：原始记录全文 + ChatGPT 独立评审 + DeepSeek 独立评审，三段清楚分隔。"""
    exported_at = exported_at or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stem = frozen.get("session_stem") or "debate"
    out = [
        "# 双 AI 辩论室 · 完整报告\n\n"
        "- 场次：%s\n- 导出时间：%s\n- 辩题：%s\n"
        "- 正方：ChatGPT（codex CLI · %s）\n- 反方：DeepSeek（API · %s）\n\n"
        "> 本报告分三部分：一、原始辩论记录（全文未改动）；二、ChatGPT 独立评审；三、DeepSeek 独立评审。\n"
        "> 两份评审各自独立生成：输入只有原始记录与双方立场，互不可见，也不参与对方评审。"
        % (stem, exported_at, frozen.get("topic", ""),
           frozen.get("gpt_model") or "—", frozen.get("ds_model") or "—"),
        "---\n\n## 一、原始辩论记录\n\n> 以下为原始记录全文（未改动）。\n\n"
        + (original_text or "").rstrip("\n"),
    ]
    cn = ["一", "二", "三"]
    for n, side in ((1, "gpt"), (2, "ds")):
        rv = reviews[side]
        title = "---\n\n## %s、%s（独立评审）\n\n" % (cn[n], REVIEW_LABEL[side])
        if rv.get("status") == "done":
            head = (
                "- 状态：已完成\n- 模型：%s\n- 评审时间：%s\n- 用时：%.1fs\n- %s\n"
                % (rv.get("model") or "—", rv.get("time") or "—",
                   float(rv.get("elapsed") or 0.0), review_token_line(side, rv))
            )
            body = "\n" + (rv.get("text") or "").rstrip()
        elif rv.get("status") == "failed":
            head = "- 状态：未完成（评审失败：%s）\n" % (rv.get("error") or "未知错误")
            body = "\n（这位评审没有给出结果，未做任何补写或替代。）"
        elif rv.get("status") == "running":
            head = "- 状态：未完成（导出时评审仍在进行中）\n"
            body = "\n（尚未产出评审结果。）"
        else:
            head = "- 状态：未完成（尚未评审）\n"
            body = "\n（尚未产出评审结果。）"
        out.append(title + head + body)
    return "\n\n".join(p.rstrip("\n") for p in out) + "\n"


class MainWindow(QMainWindow):
    def __init__(self, *, gpt_fn=None, ds_fn=None, balance_fn=None, records_dir=None,
                 review_gpt_fn=None, review_ds_fn=None):
        super().__init__()
        self.setWindowTitle("双 AI 辩论室 · DUAL AI DEBATE LAB")
        self.resize(1360, 930)
        self.setMinimumSize(1180, 780)

        # 可注入的请求函数（测试用）；默认就是 debate_ai 里现有的调用方式。
        self._gpt_fn = gpt_fn
        self._ds_fn = ds_fn
        self._balance_fn = balance_fn
        self._review_gpt_fn = review_gpt_fn
        self._review_ds_fn = review_ds_fn
        self.records_dir = records_dir or RECORDS_DIR
        self.workdir = os.path.join(engine.TMP, "codex_work")

        # 运行状态
        self.mode = "debate"           # debate（辩论模式）/ chat（自由聊天模式）
        self.state = "idle"            # idle / running / paused / ended / error
        self.run_id = 0
        self.worker = None
        self._zombies = []
        self.session_path = None
        self.session_meta = {}
        self.metrics = {"gpt_tokens": 0, "ds_prompt": 0, "ds_completion": 0, "ds_total": 0}
        self.balance_start = None
        self.balance_current = None
        self.balance_currency = "CNY"
        self.elapsed = 0.0
        self._last_tick = time.monotonic()
        self.thinking_side = None
        self._badge_text = "● 待机"
        # 独立评审：只在辩论正常结束、主持人手动点击后才运行
        self.transcript = []              # 逐条发言（评审用的原始记录来源）
        self._frozen = None               # 辩论正常完成时冻结的快照；两份评审共用同一份
        self.reviews = {"gpt": blank_review("gpt"), "ds": blank_review("ds")}
        self.review_workers = {}          # side -> ReviewWorker（进行中）

        self._build_ui()
        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        self._apply_mode_ui()
        self._clear_session_ui()
        self._set_state("idle")

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        central = QWidget()
        central.setObjectName("root")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(20, 16, 20, 14)
        root.setSpacing(12)

        # ---- 顶栏 ----
        head = QHBoxLayout()
        head.setSpacing(10)
        logo = QLabel("⚖")
        logo.setFixedSize(44, 44)
        logo.setAlignment(Qt.AlignCenter)
        logo.setStyleSheet("font-size: 26px; color: #8fb0ff; background-color: #13203a;"
                           "border: 1px solid #24365c; border-radius: 12px;")
        head.addWidget(logo)
        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        title = QLabel("双 AI 辩论室")
        title.setObjectName("title")
        subtitle = QLabel("D U A L   A I   D E B A T E   L A B")
        subtitle.setObjectName("subtitle")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        head.addLayout(title_col)
        head.addStretch(1)
        # 模式切换：辩论模式 ↔ 聊天模式
        self.mode_debate_btn = QPushButton("辩论模式")
        self.mode_chat_btn = QPushButton("聊天模式")
        for b in (self.mode_debate_btn, self.mode_chat_btn):
            b.setObjectName("modeBtn")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            head.addWidget(b)
        self.mode_debate_btn.setToolTip("辩论模式：设置辩题 → 点「开始辩论」→ ChatGPT 与 DeepSeek 轮流攻防，主持人可随时插话")
        self.mode_chat_btn.setToolTip("聊天模式：自由聊天——你说一句，ChatGPT 和 DeepSeek 都会看到并回应你")
        self.badge = QLabel("● 待机")
        self.badge.setObjectName("badge")
        self.badge.setProperty("state", "idle")
        head.addWidget(self.badge)
        self.round_label = QLabel("第 0 / 3 轮")
        self.round_label.setObjectName("roundLabel")
        head.addWidget(self.round_label)
        self.timer_label = QLabel("00:00")
        self.timer_label.setObjectName("timerLabel")
        head.addWidget(self.timer_label)
        root.addLayout(head)

        # ---- 左右辩手栏 ----
        body = QHBoxLayout()
        body.setSpacing(12)
        self.gpt_panel = DebaterPanel(
            "gpt", "ChatGPT", "正方", C_GPT, "G", "Codex CLI · GPT", PLACEHOLDER_GPT,
        )
        self.ds_panel = DebaterPanel(
            "ds", "DeepSeek", "反方", C_DS, "D", "DeepSeek API", PLACEHOLDER_DS,
        )
        body.addWidget(self.gpt_panel, 1)
        body.addWidget(self.ds_panel, 1)
        root.addLayout(body, 1)

        # ---- 控制面板 ----
        control = QFrame()
        control.setObjectName("control")
        cl = QVBoxLayout(control)
        cl.setContentsMargins(16, 12, 16, 12)
        cl.setSpacing(9)

        # 辩题
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.topic_label = QLabel("辩题")
        self.topic_label.setObjectName("fieldLabel")
        self.topic_label.setFixedWidth(40)
        row1.addWidget(self.topic_label)
        self.topic_edit = QLineEdit(engine.TOPIC)
        self.topic_edit.setPlaceholderText("输入本场辩论的题目…")
        self.topic_edit.setStyleSheet("font-size: 14px; font-weight: 600; padding: 7px 10px;")
        row1.addWidget(self.topic_edit, 1)
        cl.addLayout(row1)

        # 双方立场
        self.stance_box = QWidget()
        row2 = QHBoxLayout(self.stance_box)
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(12)
        for side, label, default, attr in (
            ("gpt", "正方立场", engine.STANCE["gpt"], "gpt_stance_edit"),
            ("ds", "反方立场", engine.STANCE["ds"], "ds_stance_edit"),
        ):
            col = QVBoxLayout()
            col.setSpacing(3)
            l = QLabel(label)
            l.setObjectName("fieldLabel")
            col.addWidget(l)
            ed = QPlainTextEdit(default)
            ed.setFixedHeight(70)
            if side == "gpt":
                ed.setPlaceholderText("请填写正方（ChatGPT）的立场：主张什么、依据是什么。改辩题后需要为新辩题填写立场")
            else:
                ed.setPlaceholderText("请填写反方（DeepSeek）的立场：主张什么、依据是什么。改辩题后需要为新辩题填写立场")
            col.addWidget(ed)
            row2.addLayout(col, 1)
            setattr(self, attr, ed)
        cl.addWidget(self.stance_box)

        # 设置 + 按钮
        row3 = QHBoxLayout()
        row3.setSpacing(6)
        def flabel(text):
            l = QLabel(text)
            l.setObjectName("fieldLabel")
            return l

        self.rounds_label = flabel("最大轮数")
        row3.addWidget(self.rounds_label)
        self.rounds_spin = QSpinBox()
        self.rounds_spin.setRange(1, 20)
        self.rounds_spin.setValue(3)
        self.rounds_spin.setFixedWidth(62)
        row3.addWidget(self.rounds_spin)
        row3.addSpacing(6)
        row3.addWidget(flabel("每次字数"))
        self.limit_spin = QSpinBox()
        self.limit_spin.setRange(60, 800)
        self.limit_spin.setSingleStep(20)
        self.limit_spin.setValue(280)
        self.limit_spin.setFixedWidth(76)
        row3.addWidget(self.limit_spin)
        row3.addSpacing(6)
        row3.addWidget(flabel("GPT 模型"))
        self.gpt_model_combo = QComboBox()
        self.gpt_model_combo.setEditable(True)
        self.gpt_model_combo.addItems(["gpt-6-luna", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-reserve"])
        self.gpt_model_combo.setFixedWidth(150)
        row3.addWidget(self.gpt_model_combo)
        row3.addSpacing(6)
        row3.addWidget(flabel("DeepSeek 模型"))
        self.ds_model_combo = QComboBox()
        self.ds_model_combo.addItems(["deepseek-flash", "deepseek-v4-pro"])
        self.ds_model_combo.setFixedWidth(172)
        row3.addWidget(self.ds_model_combo)
        row3.addStretch(1)

        self.new_btn = QPushButton("新建辩论")
        self.new_btn.setToolTip("清空当前界面，开始准备一场新的独立辩论（不影响已保存的存档）")
        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setObjectName("pauseBtn")
        self.pause_btn.setToolTip("暂停：不再发起新的请求；继续后接着当前轮次")
        self.stop_btn = QPushButton("终止")
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setToolTip("终止：不再进入下一轮，当前记录保留")
        self.start_btn = QPushButton("开始辩论")
        self.start_btn.setObjectName("startBtn")
        self.start_btn.setToolTip("点击后才开始调用双方模型；打开软件不会消耗 Token")
        row3.addWidget(self.new_btn)
        row3.addWidget(self.pause_btn)
        row3.addWidget(self.stop_btn)
        row3.addWidget(self.start_btn)
        cl.addLayout(row3)

        # 主持人插话
        row4 = QHBoxLayout()
        row4.setSpacing(8)
        self.host_chip = QLabel("主持人插话")
        self.host_chip.setObjectName("hostChip")
        row4.addWidget(self.host_chip)
        self.host_edit = QLineEdit()
        self.host_edit.setMaxLength(500)
        self.host_edit.setPlaceholderText("随时加入讨论——你的话会写进共享上下文，双方下一轮都能看到（Enter 发送）")
        self.host_edit.returnPressed.connect(self._on_host_send)
        row4.addWidget(self.host_edit, 1)
        self.host_send_btn = QPushButton("发送插话")
        self.host_send_btn.setObjectName("hostSendBtn")
        self.host_send_btn.clicked.connect(self._on_host_send)
        row4.addWidget(self.host_send_btn)
        cl.addLayout(row4)

        # 独立评审（仅辩论模式显示；只有辩论正常结束后、手动点击才可用）
        self.review_box = QWidget()
        row5 = QHBoxLayout(self.review_box)
        row5.setContentsMargins(0, 0, 0, 0)
        row5.setSpacing(8)
        self.review_chip = QLabel("独立评审")
        self.review_chip.setObjectName("reviewChip")
        row5.addWidget(self.review_chip)
        self.review_gpt_btn = QPushButton("ChatGPT 评审")
        self.review_gpt_btn.setObjectName("reviewGptBtn")
        self.review_gpt_btn.setToolTip(
            "辩论正常结束后可用：让 ChatGPT（codex CLI）独立评审整场辩论——只看原始记录与双方立场，看不到 DeepSeek 的评审")
        self.review_gpt_status = QLabel("○ 待评审")
        self.review_gpt_status.setObjectName("reviewStatus")
        self.review_gpt_status.setProperty("state", "waiting")
        row5.addWidget(self.review_gpt_btn)
        row5.addWidget(self.review_gpt_status)
        row5.addSpacing(10)
        self.review_ds_btn = QPushButton("DeepSeek 评审")
        self.review_ds_btn.setObjectName("reviewDsBtn")
        self.review_ds_btn.setToolTip(
            "辩论正常结束后可用：让 DeepSeek（API）独立评审整场辩论——只看原始记录与双方立场，看不到 ChatGPT 的评审")
        self.review_ds_status = QLabel("○ 待评审")
        self.review_ds_status.setObjectName("reviewStatus")
        self.review_ds_status.setProperty("state", "waiting")
        row5.addWidget(self.review_ds_btn)
        row5.addWidget(self.review_ds_status)
        row5.addStretch(1)
        self.view_review_btn = QPushButton("查看评审")
        self.view_review_btn.setObjectName("reviewViewBtn")
        self.view_review_btn.setToolTip("查看已完成的评审全文")
        row5.addWidget(self.view_review_btn)
        self.export_btn = QPushButton("导出完整报告")
        self.export_btn.setObjectName("exportBtn")
        self.export_btn.setToolTip("导出完整报告（Markdown 或 TXT）：原始辩论记录 + ChatGPT 独立评审 + DeepSeek 独立评审")
        row5.addWidget(self.export_btn)
        cl.addWidget(self.review_box)

        # 信息行
        self.tokens_label = QLabel()
        self.tokens_label.setObjectName("metricsLabel")
        self.tokens_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        cl.addWidget(self.tokens_label)
        self.cost_label = QLabel()
        self.cost_label.setObjectName("costLabel")
        cl.addWidget(self.cost_label)
        self.notice_label = QLabel("")
        self.notice_label.setObjectName("noticeLabel")
        self.notice_label.setWordWrap(True)
        cl.addWidget(self.notice_label)

        root.addWidget(control)

        self.start_btn.clicked.connect(self._on_start)
        self.pause_btn.clicked.connect(self._on_pause_toggle)
        self.stop_btn.clicked.connect(self._on_stop)
        self.new_btn.clicked.connect(self._on_new)
        self.mode_debate_btn.clicked.connect(lambda *_: self._switch_mode("debate"))
        self.mode_chat_btn.clicked.connect(lambda *_: self._switch_mode("chat"))
        self.review_gpt_btn.clicked.connect(lambda *_: self._on_review("gpt"))
        self.review_ds_btn.clicked.connect(lambda *_: self._on_review("ds"))
        self.view_review_btn.clicked.connect(self._on_view_reviews)
        self.export_btn.clicked.connect(self._on_export)

        self.setStyleSheet(QSS)
        self._update_metrics()
        self.gpt_model_combo.currentTextChanged.connect(self._on_settings_changed)
        self.ds_model_combo.currentTextChanged.connect(self._on_settings_changed)
        self.rounds_spin.valueChanged.connect(self._on_rounds_changed)
        self.topic_edit.textChanged.connect(self._on_topic_changed)

    def _on_settings_changed(self, *_):
        if self.state in ("idle", "ended", "error"):
            g = self.gpt_model_combo.currentText().strip() or "gpt-6-luna"
            d = self.ds_model_combo.currentText().strip() or "deepseek-flash"
            self.gpt_panel.set_model("Codex CLI · " + g)
            self.ds_panel.set_model("DeepSeek API · " + d)

    def _on_rounds_changed(self, value):
        if self.state in ("idle", "ended", "error"):
            self.round_label.setText("第 0 / %d 轮" % value)

    def _on_topic_changed(self, text):
        """辩题换了，原来那套默认立场文字就不适用了：自动清空，避免把旧辩题立场带进新辩题。"""
        if self.mode != "debate":
            return
        if self.state in ("running", "paused"):
            return
        if text.strip() != engine.TOPIC:
            cleared = False
            if self.gpt_stance_edit.toPlainText().strip() == engine.STANCE["gpt"]:
                self.gpt_stance_edit.clear()
                cleared = True
            if self.ds_stance_edit.toPlainText().strip() == engine.STANCE["ds"]:
                self.ds_stance_edit.clear()
                cleared = True
            if cleared:
                self._notice("辩题已更换：原来的默认立场属于原辩题，已清空——请为双方填写新立场。", "info")

    # -------------------------------------------------------------- 状态/显示
    def _set_state(self, state, badge_text=None):
        self.state = state
        defaults = {
            "idle": "● 待机", "running": "● 辩论中", "paused": "● 已暂停",
            "ended": "● 已结束 · 待机", "error": "● 调用失败 · 已停止",
        }
        self._badge_text = badge_text or defaults.get(state, state)
        self._refresh_badge()
        self._refresh_thinking_ui()
        self._refresh_controls()
        self._refresh_review_ui()

    def _refresh_badge(self):
        if self.mode == "chat":
            if self.thinking_side == "gpt":
                text, st = "● 聊天中 · ChatGPT 正在输入…", "running"
            elif self.thinking_side == "ds":
                text, st = "● 聊天中 · DeepSeek 正在输入…", "running"
            else:
                text, st = "● 聊天模式 · 待命", "idle"
            self.badge.setText(text)
            self.badge.setProperty("state", st)
            _repolish(self.badge)
            return
        text = self._badge_text
        st = self.state
        if self.state == "running" and self.thinking_side == "gpt":
            text = "● 辩论中 · 正方思考中…"
        elif self.state == "running" and self.thinking_side == "ds":
            text = "● 辩论中 · 反方思考中…"
        elif self.state == "ended" and any(
                rv.get("status") == "running" for rv in self.reviews.values()):
            # 辩论已结束但独立评审在跑：徽章跟着变，避免看起来像在待机
            text, st = "● 独立评审中…", "review"
        self.badge.setText(text)
        self.badge.setProperty("state", st)
        _repolish(self.badge)

    def _refresh_thinking_ui(self):
        if self.mode == "chat":
            self.gpt_panel.set_thinking(self.thinking_side == "gpt")
            self.ds_panel.set_thinking(self.thinking_side == "ds")
            return
        show = self.state == "running"
        self.gpt_panel.set_thinking(show and self.thinking_side == "gpt")
        self.ds_panel.set_thinking(show and self.thinking_side == "ds")

    def _refresh_controls(self):
        if self.mode == "chat":
            # 聊天模式：输入框始终可用（生成中也能继续说，消息会排队）；没有开始/暂停/终止
            self.start_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)
            self.stop_btn.setEnabled(False)
            self.new_btn.setEnabled(True)
            self.host_edit.setEnabled(True)
            self.host_send_btn.setEnabled(True)
            for w in (self.topic_edit, self.limit_spin, self.gpt_model_combo, self.ds_model_combo):
                w.setEnabled(True)
            self.rounds_spin.setEnabled(False)
            self.gpt_stance_edit.setEnabled(False)
            self.ds_stance_edit.setEnabled(False)
            self._refresh_mode_buttons()
            return
        active = self.state in ("running", "paused")
        editable = not active
        self.start_btn.setEnabled(not active)
        self.new_btn.setEnabled(not active)
        self.pause_btn.setEnabled(active)
        self.pause_btn.setText("继续" if self.state == "paused" else "暂停")
        self.stop_btn.setEnabled(active)
        self.host_edit.setEnabled(active)
        self.host_send_btn.setEnabled(active)
        for w in (self.topic_edit, self.gpt_stance_edit, self.ds_stance_edit,
                  self.rounds_spin, self.limit_spin, self.gpt_model_combo, self.ds_model_combo):
            w.setEnabled(editable)
        self._refresh_mode_buttons()

    def _refresh_mode_buttons(self):
        # 辩论进行中/暂停中不能切模式（先终止或等结束）；聊天模式随时可以切回（会结束当前聊天）
        # 评审进行中也不能切（评审线程绑定当前这场辩论）
        can_switch = (self.mode == "chat" or self.state not in ("running", "paused")) and not self.review_workers
        self.mode_debate_btn.setEnabled(can_switch)
        self.mode_chat_btn.setEnabled(can_switch)

    def _tick(self):
        now = time.monotonic()
        if self.state == "running":
            self.elapsed += now - self._last_tick
            self.timer_label.setText(fmt_time(self.elapsed))
        self._last_tick = now

    def _notice(self, text, level="info"):
        colors = {"info": "#7f8ca6", "good": "#3fe0b0", "warn": "#f0b443", "error": "#ff8a8a"}
        self.notice_label.setStyleSheet("color: %s;" % colors.get(level, colors["info"]))
        self.notice_label.setText(text)

    def _update_metrics(self):
        m = self.metrics
        gpt = m["gpt_tokens"]
        ds_in, ds_out, ds_tot = m["ds_prompt"], m["ds_completion"], m["ds_total"]
        self.tokens_label.setText(
            "Token 消耗　正方 ChatGPT：%s（codex 自报）　·　反方 DeepSeek：输入 %s / 输出 %s / 合计 %s　·　全场 %s"
            % (fmt_int(gpt), fmt_int(ds_in), fmt_int(ds_out), fmt_int(ds_tot), fmt_int(gpt + ds_tot))
        )
        cur = self.balance_current
        if cur:
            sym = "¥" if cur.get("currency", "CNY") == "CNY" else (cur.get("currency", "") + " ")
            fee = "DeepSeek 余额 %s%.2f" % (sym, cur.get("total", 0.0))
            if self.balance_start and self.balance_start.get("currency") == cur.get("currency"):
                diff = max(0.0, self.balance_start.get("total", 0.0) - cur.get("total", 0.0))
                fee += "　本场账户差额 ≈ ¥%.4f" % diff
            else:
                fee += "　本场账户差额 —"
            fee += "（参考）"
        else:
            fee = "DeepSeek 余额 —"
        fee += "　|　ChatGPT 走订阅，无单次费用"
        self.cost_label.setText("费用信息　" + fee)

    # ------------------------------------------------------------ 模式切换
    def _apply_mode_ui(self):
        """按当前 self.mode 调整控件文案/可见性（只动界面，不动会话数据）。"""
        chat = self.mode == "chat"
        self.mode_debate_btn.setChecked(not chat)
        self.mode_chat_btn.setChecked(chat)
        if chat:
            self.topic_label.setText("话题")
            self.topic_edit.setPlaceholderText("（可选）今天想聊点什么？留空也能聊…")
            self.stance_box.setVisible(False)
            self.review_box.setVisible(False)
            self.rounds_label.setVisible(False)
            self.rounds_spin.setVisible(False)
            self.round_label.setVisible(False)
            self.new_btn.setText("新建对话")
            self.new_btn.setToolTip("结束当前聊天，开一段新的独立聊天（已保存的存档不受影响）")
            self.pause_btn.setVisible(False)
            self.stop_btn.setVisible(False)
            self.start_btn.setVisible(False)
            self.host_chip.setText("你说话")
            self.host_edit.setPlaceholderText("随便说一句——ChatGPT 和 DeepSeek 都会看到并回复你（Enter 发送）")
            self.host_send_btn.setText("发送")
            self.timer_label.setText("—")
            self.gpt_panel.set_placeholder(PLACEHOLDER_CHAT_GPT)
            self.ds_panel.set_placeholder(PLACEHOLDER_CHAT_DS)
        else:
            self.topic_label.setText("辩题")
            self.topic_edit.setPlaceholderText("输入本场辩论的题目…")
            self.stance_box.setVisible(True)
            self.review_box.setVisible(True)
            self.rounds_label.setVisible(True)
            self.rounds_spin.setVisible(True)
            self.round_label.setVisible(True)
            self.new_btn.setText("新建辩论")
            self.new_btn.setToolTip("清空当前界面，开始准备一场新的独立辩论（不影响已保存的存档）")
            self.pause_btn.setVisible(True)
            self.stop_btn.setVisible(True)
            self.start_btn.setVisible(True)
            self.host_chip.setText("主持人插话")
            self.host_edit.setPlaceholderText("随时加入讨论——你的话会写进共享上下文，双方下一轮都能看到（Enter 发送）")
            self.host_send_btn.setText("发送插话")
            self.gpt_panel.set_placeholder(PLACEHOLDER_GPT)
            self.ds_panel.set_placeholder(PLACEHOLDER_DS)

    def _stop_worker(self, final_note=None):
        """停止当前 worker（辩论结束态或聊天中），并可选地在存档里写一行结束说明。"""
        w = self.worker
        self.worker = None
        if w is not None:
            try:
                w.stop()
                if w.isRunning():
                    self._zombies.append(w)
            except RuntimeError:
                pass
        self.thinking_side = None
        if final_note and self.session_path:
            self._save(final_note)

    def _switch_mode(self, mode):
        """辩论模式 ↔ 聊天模式。切换会结束当前会话并清屏，已保存的存档不受影响。"""
        if mode not in ("debate", "chat"):
            return
        if mode == self.mode:
            self._apply_mode_ui()      # 再点当前模式：恢复选中态
            return
        if self.state in ("running", "paused"):
            self._apply_mode_ui()      # 辩论进行中/暂停中不允许切
            return
        if self.review_workers:
            self._apply_mode_ui()
            self._notice("评审进行中，等评审完成后再切换模式。", "warn")
            return
        note = None
        if self.mode == "chat":
            note = "\n[%s] ==== 主持人结束聊天，切换模式 ====\n" % datetime.datetime.now().strftime("%H:%M:%S")
        self._stop_worker(note)
        self.run_id += 1               # 让旧 worker 的残留信号失效
        self.mode = mode
        self.session_path = None
        self.session_meta = {}
        self._apply_mode_ui()
        self._clear_session_ui()
        self._set_state("idle")
        if mode == "chat":
            self._notice("聊天模式：在下面说一句，ChatGPT 和 DeepSeek 都会看到并回复你。"
                         "点「辩论模式」可以切回去。")
        else:
            self._notice("已切回辩论模式：填好辩题、双方立场和轮数后，点「开始辩论」。")

    # ------------------------------------------------------------ 开始/新建
    def _clear_session_ui(self):
        self.gpt_panel.reset()
        self.ds_panel.reset()
        self.metrics = {"gpt_tokens": 0, "ds_prompt": 0, "ds_completion": 0, "ds_total": 0}
        self.balance_start = None
        self.balance_current = None
        self.elapsed = 0.0
        self._last_tick = time.monotonic()
        self.thinking_side = None
        self.transcript = []
        self._frozen = None
        self.reviews = {"gpt": blank_review("gpt"), "ds": blank_review("ds")}
        self.timer_label.setText("—" if self.mode == "chat" else "00:00")
        self.round_label.setText("第 0 / %d 轮" % self.rounds_spin.value())
        self.host_edit.clear()
        self._notice("")
        self._update_metrics()
        g = self.gpt_model_combo.currentText().strip() or "gpt-6-luna"
        d = self.ds_model_combo.currentText().strip() or "deepseek-flash"
        self.gpt_panel.set_model("Codex CLI · " + g)
        self.ds_panel.set_model("DeepSeek API · " + d)

    def _new_session_path(self, prefix="debate"):
        os.makedirs(self.records_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        base = "%s-%s" % (prefix, stamp)
        path = os.path.join(self.records_dir, base + ".txt")
        i = 2
        while os.path.exists(path):
            path = os.path.join(self.records_dir, "%s-%d.txt" % (base, i))
            i += 1
        return path

    def _save(self, text):
        """追加落盘；每次打开-写入-关闭，保证每轮都真正写进磁盘。"""
        if not self.session_path:
            return
        try:
            with open(self.session_path, "a", encoding="utf-8") as f:
                f.write(text + "\n")
        except OSError as e:
            self._notice("存档写入失败：%s" % e)

    def _on_start(self):
        if self.mode != "debate":
            return
        if self.state in ("running", "paused"):
            return
        if self.review_workers:
            self._notice("评审进行中，等评审完成后再开始新的辩论。", "warn")
            return
        topic = self.topic_edit.text().strip()
        sg = self.gpt_stance_edit.toPlainText().strip()
        sd = self.ds_stance_edit.toPlainText().strip()
        if not topic:
            self._notice("请先填写辩题。", "error")
            return
        if not sg or not sd:
            self._notice("请先填写正方立场和反方立场（改了辩题就需要填新辩题对应的立场）。", "error")
            return
        rounds = int(self.rounds_spin.value())
        limit = int(self.limit_spin.value())
        gpt_model = self.gpt_model_combo.currentText().strip() or "gpt-6-luna"
        ds_model = self.ds_model_combo.currentText().strip() or "deepseek-flash"

        self._clear_session_ui()
        self.run_id += 1
        rid = self.run_id
        try:
            self.session_path = self._new_session_path()
            os.makedirs(self.workdir, exist_ok=True)
        except OSError as e:
            self.session_path = None
            self._notice("无法创建记录或工作目录：%s" % e, "error")
            return
        now = datetime.datetime.now()
        self.session_meta = {
            "topic": topic, "stance_gpt": sg, "stance_ds": sd, "rounds": rounds,
            "limit": limit, "gpt_model": gpt_model, "ds_model": ds_model,
            "started": now,
        }
        self.round_label.setText("第 0 / %d 轮" % rounds)
        header = (
            "双 AI 辩论室 · 辩论记录\n"
            "场次：%s\n"
            "开始时间：%s\n"
            "辩题：%s\n"
            "正方：ChatGPT（codex CLI · %s）\n正方立场：%s\n"
            "反方：DeepSeek（API · %s）\n反方立场：%s\n"
            "最大轮数：%d　每次发言字数：%d\n"
            "%s\n"
        ) % (
            os.path.splitext(os.path.basename(self.session_path))[0],
            now.strftime("%Y-%m-%d %H:%M:%S"), topic, gpt_model, sg,
            ds_model, sd, rounds, limit, "=" * 64,
        )
        self._save(header)

        w = DebateWorker(
            run_id=rid, topic=topic, stance_gpt=sg, stance_ds=sd, rounds=rounds,
            limit=limit, gpt_model=gpt_model, ds_model=ds_model,
            gpt_fn=self._gpt_fn, ds_fn=self._ds_fn, balance_fn=self._balance_fn,
            workdir=self.workdir,
        )
        w.sig_thinking.connect(lambda r, s, rid=rid: self._on_thinking(rid, r, s))
        w.sig_message.connect(lambda d, rid=rid: self._on_message(rid, d))
        w.sig_metrics.connect(lambda m, rid=rid: self._on_metrics(rid, m))
        w.sig_error.connect(lambda d, rid=rid: self._on_error(rid, d))
        w.sig_done.connect(lambda reason, rid=rid: self._on_finished(rid, reason))
        w.finished.connect(lambda w=w: self._reap(w))
        self.worker = w
        self._set_state("running")
        self._notice("辩论进行中…　每轮发言自动保存到 debate_records/")
        w.start()

    def _reap(self, w):
        try:
            self._zombies.remove(w)
        except ValueError:
            pass
        if self.worker is w:
            self.worker = None

    def _on_new(self):
        if self.review_workers:
            self._notice("评审进行中，等评审完成后再新建。", "warn")
            return
        if self.mode == "chat":
            self._new_chat()
            return
        if self.state in ("running", "paused"):
            return
        self.run_id += 1        # 让可能残留的旧信号失效
        self.session_path = None
        self._clear_session_ui()
        self._set_state("idle")
        self._notice("已新建一场辩论：填好辩题与轮数后，点「开始辩论」。")

    def _new_chat(self):
        self.run_id += 1
        note = None
        if self.session_path:
            note = "\n[%s] ==== 主持人新建对话，上一段聊天结束 ====\n" % datetime.datetime.now().strftime("%H:%M:%S")
        self._stop_worker(note)
        self.session_path = None
        self.session_meta = {}
        self._clear_session_ui()
        self._set_state("idle")
        self._notice("已新建一段聊天：在下面随便说一句，两位都会回你。", "info")

    # --------------------------------------------------------- 暂停/继续/终止
    def _on_pause_toggle(self):
        if self.state == "running":
            self._tick()
            if self.worker:
                self.worker.request_pause()
            self._set_state("paused", "● 已暂停 · 等待继续")
            self._notice("已暂停：不再发起新的请求；点「继续」接着打。", "warn")
        elif self.state == "paused":
            if self.worker:
                self.worker.request_resume()
            self._last_tick = time.monotonic()
            self._set_state("running")
            self._notice("继续辩论…")

    def _on_stop(self):
        if self.state not in ("running", "paused"):
            return
        w = self.worker
        self.worker = None
        self.run_id += 1        # 旧 worker 之后的信号一律忽略
        if w is not None:
            w.stop()
            self._zombies.append(w)
        self._save("\n[%s] ==== 主持人终止辩论：不再进入下一轮 ===="
                   % datetime.datetime.now().strftime("%H:%M:%S"))
        self.thinking_side = None
        self._set_state("ended", "● 已终止 · 待机")
        self._notice("已终止：后续轮次不再发起。已保存到 %s" % (self.session_path or "—"), "warn")

    # ------------------------------------------------------------- 信号处理
    def _on_thinking(self, rid, round_no, side):
        if rid != self.run_id:
            return
        self.round_label.setText("第 %d / %d 轮" % (round_no, int(self.session_meta.get("rounds", 0))))
        self.thinking_side = side
        self._refresh_thinking_ui()
        self._refresh_badge()

    def _on_metrics(self, rid, m):
        if rid != self.run_id:
            return
        if "balance_start" in m:
            self.balance_start = m["balance_start"]
            self._update_metrics()

    def _on_message(self, rid, d):
        if rid != self.run_id:
            return
        side = d.get("side")
        tokens = int(d.get("tokens") or 0)
        text = d.get("text") or ""
        if side == "gpt":
            self.metrics["gpt_tokens"] += tokens
            self.gpt_panel.add_message(
                "gpt", d["round"], text, d["time"], elapsed=d.get("elapsed"),
                chars=d.get("chars"), tokens=tokens,
            )
            log = "[%s] 【第 %d 轮 · 正方 ChatGPT】\n%s\n（用时 %.1fs · %d 字 · tokens %s）\n" % (
                d["time"], d["round"], text, d.get("elapsed", 0.0), d.get("chars", len(text)),
                fmt_int(tokens) if tokens else "—",
            )
        elif side == "ds":
            usage = d.get("usage") or {}
            self.metrics["ds_prompt"] += int(usage.get("prompt_tokens") or 0)
            self.metrics["ds_completion"] += int(usage.get("completion_tokens") or 0)
            self.metrics["ds_total"] += int(usage.get("total_tokens") or tokens)
            self.ds_panel.add_message(
                "ds", d["round"], text, d["time"], elapsed=d.get("elapsed"),
                chars=d.get("chars"), tokens=tokens,
            )
            log = "[%s] 【第 %d 轮 · 反方 DeepSeek】\n%s\n（用时 %.1fs · %d 字 · tokens 输入 %s / 输出 %s / 合计 %s）\n" % (
                d["time"], d["round"], text, d.get("elapsed", 0.0), d.get("chars", len(text)),
                fmt_int(usage.get("prompt_tokens", 0)), fmt_int(usage.get("completion_tokens", 0)),
                fmt_int(usage.get("total_tokens", tokens)),
            )
            bal = d.get("balance")
            if bal:
                self.balance_current = bal
                self.balance_currency = bal.get("currency", "CNY")
        else:
            return
        self.transcript.append({
            "round": d["round"], "side": side, "text": text, "time": d["time"],
        })
        self._save(log)
        self.thinking_side = None
        self._refresh_thinking_ui()
        self._refresh_badge()
        self._update_metrics()

    def _on_host_send(self):
        if self.mode == "chat":
            self._on_chat_send()
            return
        if self.state not in ("running", "paused") or self.worker is None:
            return
        text = self.host_edit.text().strip()
        if not text:
            return
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.worker.add_host_message(text)
        self.gpt_panel.add_message("host", 0, text, ts)
        self.ds_panel.add_message("host", 0, text, ts)
        self._save("\n[%s] 【主持人插话】\n%s\n" % (ts, text))
        self.transcript.append({"round": 0, "side": "host", "text": text, "time": ts})
        self.host_edit.clear()

    # --------------------------------------------------------- 独立评审
    def _refresh_review_ui(self):
        """按模式 / 状态 / 评审进度刷新评审区按钮与状态标签。只改控件，不发起任何请求。"""
        debate = self.mode == "debate"
        self.review_box.setVisible(debate)
        frozen_ok = debate and self.state == "ended" and self._frozen is not None
        for side in ("gpt", "ds"):
            rv = self.reviews[side]
            btn = self.review_gpt_btn if side == "gpt" else self.review_ds_btn
            lbl = self.review_gpt_status if side == "gpt" else self.review_ds_status
            st = rv.get("status")
            prop = {"running": "running", "done": "done", "failed": "failed"}.get(st, "waiting")
            text = review_status_text(rv)
            if debate and self.state == "ended" and self._frozen is None and st == "waiting":
                text, prop = "— 未完成全部轮次，不可评审", "off"
            lbl.setText(text)
            lbl.setProperty("state", prop)
            _repolish(lbl)
            btn.setEnabled(frozen_ok and st in ("waiting", "failed") and side not in self.review_workers)
        any_done = any(self.reviews[s].get("status") == "done" for s in ("gpt", "ds"))
        self.view_review_btn.setEnabled(debate and any_done)
        self.export_btn.setEnabled(frozen_ok and self.session_path is not None)
        if self.review_workers:
            # 评审线程运行中：不能新建/重开辩论，避免把正在评审的这场覆盖掉
            self.new_btn.setEnabled(False)
            self.start_btn.setEnabled(False)
        self._refresh_mode_buttons()
        if debate:
            self._refresh_badge()

    def _freeze_record(self):
        """辩论正常完成时冻结文本快照。两位评审都只读这一份，互不共享结果。"""
        if self.session_path:
            stem = os.path.splitext(os.path.basename(self.session_path))[0]
        else:
            stem = "debate"
        meta = self.session_meta
        self._frozen = {
            "topic": meta.get("topic", ""),
            "stance_gpt": meta.get("stance_gpt", ""),
            "stance_ds": meta.get("stance_ds", ""),
            "gpt_model": meta.get("gpt_model", ""),
            "ds_model": meta.get("ds_model", ""),
            "record_text": engine.render_transcript(self.transcript),
            "session_path": self.session_path,
            "session_stem": stem,
        }

    def _review_path(self, side):
        frozen = self._frozen or {}
        stem = frozen.get("session_stem") or (
            os.path.splitext(os.path.basename(self.session_path))[0] if self.session_path else "debate")
        return os.path.join(self.records_dir, "%s.review-%s.md" % (stem, side))

    def _on_review(self, side):
        """主持人手动点击「ChatGPT 评审」或「DeepSeek 评审」才启动对应后台线程。"""
        if self.mode != "debate" or self.state != "ended" or self._frozen is None:
            return
        if side in self.review_workers:
            return
        rv = self.reviews[side]
        if rv.get("status") in ("running", "done"):
            return
        f = self._frozen
        fn = self._review_gpt_fn if side == "gpt" else self._review_ds_fn
        if fn is None:
            fn = engine.gpt_review_request if side == "gpt" else engine.ds_review_request
        model = f.get("gpt_model", "") if side == "gpt" else f.get("ds_model", "")
        rv.update(blank_review(side))
        rv["status"] = "running"
        rv["model"] = model
        w = ReviewWorker(
            side=side, run_id=self.run_id, topic=f.get("topic", ""),
            stance_gpt=f.get("stance_gpt", ""), stance_ds=f.get("stance_ds", ""),
            record_text=f.get("record_text", ""), model=model, workdir=self.workdir, fn=fn,
        )
        w.sig_done.connect(lambda d, rid=self.run_id, sd=side: self._on_review_done(rid, sd, d))
        w.finished.connect(lambda w=w: self._reap_review(w))
        self.review_workers[side] = w
        self._refresh_review_ui()
        self._notice("%s 开始独立评审（只看原始记录与双方立场，看不到另一方评审）…" % REVIEW_LABEL[side], "info")
        w.start()

    def _reap_review(self, w):
        changed = False
        for s, ww in list(self.review_workers.items()):
            if ww is w:
                del self.review_workers[s]
                changed = True
        if changed:
            self._refresh_controls()
            self._refresh_review_ui()

    def _on_review_done(self, rid, side, d):
        if rid != self.run_id:
            return
        rv = self.reviews[side]
        rv["elapsed"] = float(d.get("elapsed") or 0.0)
        rv["time"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if d.get("ok"):
            rv["text"] = d.get("text") or ""
            rv["tokens"] = int(d.get("tokens") or 0)
            rv["usage"] = dict(d.get("usage") or {})
            rv["error"] = ""
            rv["status"] = "done"
            try:
                path = self._review_path(side)
                os.makedirs(self.records_dir, exist_ok=True)
                write_atomic(path, build_review_md(side, rv))
                rv["path"] = path
                rv["save_error"] = ""
            except OSError as e:
                rv["save_error"] = str(e)
                rv["path"] = ""
            if rv["save_error"]:
                self._notice("%s 已完成，但评审存档写入失败：%s（结果仍在内存里，可以查看或导出）"
                             % (REVIEW_LABEL[side], rv["save_error"]), "warn")
            else:
                self._notice("%s 已完成，已单独保存：%s" % (REVIEW_LABEL[side], rv["path"]), "good")
        else:
            rv["status"] = "failed"
            rv["error"] = d.get("error") or "未知错误"
            rv["text"] = ""
            rv["tokens"] = 0
            rv["usage"] = {}
            one = " ".join(str(rv["error"]).split())
            if len(one) > 160:
                one = one[:160] + "…"
            self._notice("%s 评审失败：%s（可以单独重试，不影响另一方的评审）" % (REVIEW_LABEL[side], one), "error")
        self._refresh_review_ui()

    def _on_view_reviews(self):
        if self.mode != "debate":
            return
        if not any(self.reviews[s].get("status") == "done" for s in ("gpt", "ds")):
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("独立评审 · ChatGPT / DeepSeek")
        dlg.resize(980, 740)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)
        title = QLabel("独立评审结果　·　双方只依据同一份原始记录独立判断")
        title.setStyleSheet("color: #b9a7ff; font-size: 14px; font-weight: 700;")
        lay.addWidget(title)
        view = QTextBrowser()
        view.setObjectName("reviewDialogText")
        # 评审正文是 Markdown：渲染成富文本，标题/加粗/列表更易读
        view.setMarkdown(build_review_view(self.reviews))
        lay.addWidget(view, 1)
        close_row = QHBoxLayout()
        close_row.addStretch(1)
        ok = QPushButton("关闭")
        ok.setObjectName("modeBtn")
        ok.clicked.connect(dlg.accept)
        close_row.addWidget(ok)
        lay.addLayout(close_row)
        dlg.exec()

    def _on_export(self):
        """导出完整报告：选路径 + 未完成评审时确认。测试直接调 _export_report(path)。"""
        if self.mode != "debate" or self.state != "ended" or self._frozen is None or not self.session_path:
            return
        pending = [REVIEW_LABEL[s] for s in ("gpt", "ds") if self.reviews[s].get("status") != "done"]
        if pending:
            ret = QMessageBox.question(
                self, "还有评审未完成",
                "以下评审尚未完成：%s\n\n导出的报告会把它们明确标注为「未完成」，不会编造内容。仍要导出吗？"
                % "、".join(pending),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if ret != QMessageBox.Yes:
                return
        default_path = os.path.splitext(self.session_path)[0] + "-完整报告.md"
        path, selected = QFileDialog.getSaveFileName(
            self, "导出完整报告", default_path,
            "Markdown 文件 (*.md);;文本文件 (*.txt);;所有文件 (*)")
        if not path:
            return
        if not path.lower().endswith((".md", ".txt")):
            path += ".txt" if "txt" in (selected or "").lower() else ".md"
        res = self._export_report(path)
        if res:
            self._notice("完整报告已导出：%s" % res, "good")

    def _original_record_text(self):
        """导出时取原始辩论记录全文（来自未改动的原始 TXT）。"""
        if self.session_path:
            try:
                with open(self.session_path, "r", encoding="utf-8") as f:
                    return f.read()
            except OSError:
                pass
        rec = (self._frozen or {}).get("record_text") or ""
        return "（原始记录文件读取失败，以下为内存中的发言记录）\n\n" + rec

    def _export_report(self, path):
        """把完整报告原子写入 path。成功返回 path，失败返回 None。"""
        if self._frozen is None:
            return None
        try:
            write_atomic(path, build_full_report(self._frozen, self.reviews, self._original_record_text()))
            return path
        except OSError as e:
            self._notice("报告导出失败：%s" % e, "error")
            return None

    # --------------------------------------------------------- 聊天模式
    def _ensure_chat_worker(self, rid):
        """首次发言时才创建常驻聊天线程（创建线程本身不调用任何接口）。"""
        if self.worker is not None:
            return self.worker
        g = self.gpt_model_combo.currentText().strip() or "gpt-6-luna"
        d = self.ds_model_combo.currentText().strip() or "deepseek-flash"
        w = ChatWorker(
            run_id=rid, topic=self.topic_edit.text().strip(), limit=int(self.limit_spin.value()),
            gpt_model=g, ds_model=d, gpt_fn=self._gpt_fn, ds_fn=self._ds_fn,
            balance_fn=self._balance_fn, workdir=self.workdir,
        )
        w.sig_thinking.connect(lambda r, s, rid=rid: self._on_chat_thinking(rid, s))
        w.sig_message.connect(lambda d, rid=rid: self._on_chat_message(rid, d))
        w.sig_metrics.connect(lambda m, rid=rid: self._on_chat_metrics(rid, m))
        w.sig_error.connect(lambda d, rid=rid: self._on_chat_error(rid, d))
        w.sig_batch_done.connect(lambda r, rid=rid: self._on_chat_batch_done(rid))
        w.finished.connect(lambda w=w: self._reap(w))
        self.worker = w
        w.start()
        return w

    def _on_chat_send(self):
        if self.mode != "chat":
            return
        text = self.host_edit.text().strip()
        if not text:
            return
        g = self.gpt_model_combo.currentText().strip() or "gpt-6-luna"
        d = self.ds_model_combo.currentText().strip() or "deepseek-flash"
        topic = self.topic_edit.text().strip()
        limit = int(self.limit_spin.value())
        now = datetime.datetime.now()
        ts = now.strftime("%H:%M:%S")
        try:
            os.makedirs(self.records_dir, exist_ok=True)
            os.makedirs(self.workdir, exist_ok=True)
        except OSError as e:
            self._notice("无法创建记录或工作目录：%s" % e, "error")
            return
        if self.session_path is None:
            path = self._new_session_path(prefix="chat")
            self.session_path = path
            self.session_meta = {"started": now, "topic": topic}
            header = (
                "双 AI 辩论室 · 聊天记录\n"
                "场次：%s\n"
                "开始时间：%s\n"
                "话题：%s\n"
                "每次回复字数：%d\n"
                "ChatGPT（codex CLI · %s）\n"
                "DeepSeek（API · %s）\n"
                "模式：自由聊天（主持人说一句，两位依次回应；共享完整对话上下文）\n"
                "%s\n"
            ) % (
                os.path.splitext(os.path.basename(path))[0], now.strftime("%Y-%m-%d %H:%M:%S"),
                topic or "（未设话题）", limit, g, d, "=" * 64,
            )
            self._save(header)
        rid = self.run_id
        w = self._ensure_chat_worker(rid)
        w.enqueue_host(text, topic=topic, limit=limit, gpt_model=g, ds_model=d)
        self.gpt_panel.add_message("host", 0, text, ts, chat=True)
        self.ds_panel.add_message("host", 0, text, ts, chat=True)
        self._save("\n[%s] 【主持人】\n%s\n" % (ts, text))
        self.host_edit.clear()
        self._notice("已发送给两位——ChatGPT 和 DeepSeek 会依次回复。记录自动保存：%s" % self.session_path)

    def _on_chat_thinking(self, rid, side):
        if rid != self.run_id:
            return
        self.thinking_side = side
        self._refresh_thinking_ui()
        self._refresh_badge()

    def _on_chat_metrics(self, rid, m):
        if rid != self.run_id:
            return
        if "balance_start" in m:
            self.balance_start = m["balance_start"]
            self._update_metrics()

    def _on_chat_message(self, rid, d):
        if rid != self.run_id:
            return
        side = d.get("side")
        tokens = int(d.get("tokens") or 0)
        text = d.get("text") or ""
        if side == "gpt":
            self.metrics["gpt_tokens"] += tokens
            self.gpt_panel.add_message(
                "gpt", 0, text, d["time"], elapsed=d.get("elapsed"),
                chars=d.get("chars"), tokens=tokens, chat=True,
            )
            log = "[%s] 【ChatGPT】\n%s\n（用时 %.1fs · %d 字 · tokens %s）\n" % (
                d["time"], text, d.get("elapsed", 0.0), d.get("chars", len(text)),
                fmt_int(tokens) if tokens else "—",
            )
        elif side == "ds":
            usage = d.get("usage") or {}
            self.metrics["ds_prompt"] += int(usage.get("prompt_tokens") or 0)
            self.metrics["ds_completion"] += int(usage.get("completion_tokens") or 0)
            self.metrics["ds_total"] += int(usage.get("total_tokens") or tokens)
            self.ds_panel.add_message(
                "ds", 0, text, d["time"], elapsed=d.get("elapsed"),
                chars=d.get("chars"), tokens=tokens, chat=True,
            )
            log = "[%s] 【DeepSeek】\n%s\n（用时 %.1fs · %d 字 · tokens 输入 %s / 输出 %s / 合计 %s）\n" % (
                d["time"], text, d.get("elapsed", 0.0), d.get("chars", len(text)),
                fmt_int(usage.get("prompt_tokens", 0)), fmt_int(usage.get("completion_tokens", 0)),
                fmt_int(usage.get("total_tokens", tokens)),
            )
            bal = d.get("balance")
            if bal:
                self.balance_current = bal
                self.balance_currency = bal.get("currency", "CNY")
        else:
            return
        self._save(log)
        self.thinking_side = None
        self._refresh_thinking_ui()
        self._refresh_badge()
        self._update_metrics()

    def _on_chat_error(self, rid, d):
        if rid != self.run_id:
            return
        msg = d.get("message") or "未知错误"
        side = d.get("side")
        name = engine.CHAT_NAME.get(side, "模型")
        self._save("\n[%s] [错误] %s 回复失败：%s\n" % (
            datetime.datetime.now().strftime("%H:%M:%S"), name, msg,
        ))
        panel = self.gpt_panel if side == "gpt" else (self.ds_panel if side == "ds" else None)
        if panel is not None:
            panel.add_error(msg, title="调用失败 · 这一条没回上")
        self.thinking_side = None
        self._refresh_thinking_ui()
        self._refresh_badge()
        one_line = " ".join(msg.split())
        if len(one_line) > 240:
            one_line = one_line[:240] + "…"
        self._notice("%s 这一条没回上：%s（可以再发一句试试）" % (name, one_line), "error")

    def _on_chat_batch_done(self, rid):
        if rid != self.run_id:
            return
        self.thinking_side = None
        self._refresh_thinking_ui()
        self._refresh_badge()

    def _on_error(self, rid, d):
        if rid != self.run_id:
            return
        msg = d.get("message") or "未知错误"
        side = d.get("side")
        self._save("\n[%s] [错误] %s 调用失败，辩论中断：%s\n" % (
            datetime.datetime.now().strftime("%H:%M:%S"),
            {"gpt": "正方 ChatGPT", "ds": "反方 DeepSeek"}.get(side, "模型"), msg,
        ))
        panel = self.gpt_panel if side == "gpt" else (self.ds_panel if side == "ds" else None)
        if panel is not None:
            panel.add_error(msg)
        self.thinking_side = None
        self._refresh_thinking_ui()
        self._set_state("error")
        one_line = " ".join(msg.split())
        if len(one_line) > 240:
            one_line = one_line[:240] + "…"
        self._notice("调用失败，已停止：%s" % one_line, "error")

    def _on_finished(self, rid, reason):
        if rid != self.run_id:
            return
        if reason == "completed":
            m = self.metrics
            now = datetime.datetime.now()
            started = self.session_meta.get("started") or now
            used = (now - started).total_seconds()
            lines = [
                "",
                "[%s] ==== 辩论结束（完成全部 %d 轮） ====" % (
                    now.strftime("%H:%M:%S"), int(self.session_meta.get("rounds", 0))),
                "结束时间：%s　总用时：%s" % (now.strftime("%Y-%m-%d %H:%M:%S"), fmt_time(used)),
                "Token：ChatGPT（codex 自报）%s　·　DeepSeek 输入 %s / 输出 %s / 合计 %s　·　全场 %s" % (
                    fmt_int(m["gpt_tokens"]), fmt_int(m["ds_prompt"]), fmt_int(m["ds_completion"]),
                    fmt_int(m["ds_total"]), fmt_int(m["gpt_tokens"] + m["ds_total"])),
            ]
            if self.balance_current:
                fee = "DeepSeek 余额 %s %.2f" % (
                    self.balance_current.get("currency", "CNY"), self.balance_current.get("total", 0.0))
                if self.balance_start and self.balance_start.get("currency") == self.balance_current.get("currency"):
                    diff = max(0.0, self.balance_start.get("total", 0.0) - self.balance_current.get("total", 0.0))
                    fee += "　本场账户差额 ≈ ¥%.4f（参考）" % diff
                lines.append("费用参考：" + fee + "　|　ChatGPT 走订阅，无单次费用")
            lines.append("记录文件：%s" % self.session_path)
            self._save("\n".join(lines) + "\n")
            self._freeze_record()
            self.thinking_side = None
            self._tick()
            self._set_state("ended", "● 已结束 · 待机")
            self._notice("辩论结束，已回到待机。记录已保存：%s　｜　需要的话可点下方「ChatGPT 评审 / DeepSeek 评审」（不会自动调用）"
                         % self.session_path, "good")
        elif reason == "error":
            # _on_error 已处理状态与提示；这里只确保控件回到可重开的状态
            self._tick()
            self._set_state("error")
        elif reason == "stopped":
            # 通常已被 _on_stop 用新 run_id 拦截；这里兜底
            self._tick()
            self.thinking_side = None
            self._set_state("ended", "● 已终止 · 待机")

    # --------------------------------------------------------------- 关闭
    def closeEvent(self, event):
        workers = [w for w in ([self.worker] if self.worker is not None else []) + self._zombies]
        for rw in list(self.review_workers.values()):
            if rw not in workers:
                workers.append(rw)
        for w in workers:
            try:
                w.stop()
            except RuntimeError:
                pass
        deadline = time.monotonic() + 3.0
        for w in workers:
            try:
                if w.isRunning():
                    w.wait(max(100, int((deadline - time.monotonic()) * 1000)))
            except RuntimeError:
                pass
        for w in workers:
            try:
                if w.isRunning():
                    w.terminate()
                    w.wait(600)
            except RuntimeError:
                pass
        if self.mode == "chat" and self.session_path:
            self._save("\n[%s] ==== 关闭窗口，聊天结束 ====\n"
                       % datetime.datetime.now().strftime("%H:%M:%S"))
        elif self.state in ("running", "paused") and self.session_path:
            self._save("\n[%s] ==== 关闭窗口，辩论中止 ===="
                       % datetime.datetime.now().strftime("%H:%M:%S"))
        super().closeEvent(event)


def build_app_icon():
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#101a33"))
    p.drawRoundedRect(2, 2, 60, 60, 14, 14)
    p.setBrush(QColor(C_GPT))
    p.drawEllipse(10, 16, 26, 32)
    p.setBrush(QColor(C_DS))
    p.drawEllipse(28, 16, 26, 32)
    p.setBrush(QColor("#101a33"))
    p.drawEllipse(33, 22, 16, 20)
    p.end()
    return QIcon(pm)


def main():
    if hasattr(Qt, "AA_EnableHighDpiScaling"):
        pass
    app = QApplication(sys.argv)
    app.setApplicationName("双 AI 辩论室")
    app.setApplicationDisplayName("双 AI 辩论室")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setWindowIcon(build_app_icon())
    win = MainWindow()
    win.setWindowIcon(build_app_icon())
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
