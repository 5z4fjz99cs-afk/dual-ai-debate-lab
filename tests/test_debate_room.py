# -*- coding: utf-8 -*-
"""双 AI 辩论室（debate_room.py + debate_ai.py）的离屏自动化测试。

运行：
    python -m unittest tests.test_debate_room -v

后端函数全部用假的注入（FakeBackend），不消耗 Token、不发起真实网络请求。
"""
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import json
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.path.isdir(r"C:\Windows\Fonts"):
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtWidgets import QApplication  # noqa: E402

import debate_ai as engine  # noqa: E402
import debate_room as dr  # noqa: E402

app = QApplication.instance() or QApplication([])

ZERO_CALLS = {"gpt": 0, "ds": 0, "balance": 0}


def pump(until=None, timeout=10.0, seconds=0.0):
    """跑事件循环：until 为 None 时等 seconds；否则最多 timeout 秒直到 until() 为真。"""
    budget = timeout if until is not None else seconds
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if until is not None and until():
            app.processEvents()
            return True
        time.sleep(0.008)
    app.processEvents()
    return True if until is None else bool(until())


class FakeBackend:
    """假后端：节流由 delay 决定，记录每次调用时的历史快照，用于验证共享上下文。"""

    def __init__(self, delay=0.06):
        self.delay = delay
        self.lock = threading.Lock()
        self.calls = {"gpt": 0, "ds": 0, "balance": 0}
        self.events = []          # 每次请求开始时的快照
        self.error_side = None
        self.error_message = "模拟网络超时"

    def _begin(self, side, history, model, stance, mode="debate"):
        with self.lock:
            self.calls[side] += 1
            n = self.calls[side]
            self.events.append({
                "side": side, "n": n, "model": model, "stance": stance, "mode": mode,
                "history": [tuple(x) for x in history],
            })
        return n

    def gpt(self, topic, history, limit, model, workdir, stance=None, should_stop=None, mode="debate"):
        n = self._begin("gpt", history, model, stance, mode)
        if self.error_side == "gpt":
            raise RuntimeError(self.error_message)
        time.sleep(self.delay)
        prev = history[-1][2] if history else "还没有人发言"
        if mode == "chat":
            return {"text": "GPT聊天第%d句，回你：%s。" % (n, prev[:20]), "tokens": 100 * n}
        return {"text": "正方第%d次发言，回应前面的内容：%s。" % (n, prev[:20]), "tokens": 100 * n}

    def ds(self, topic, history, limit, model, stance=None, should_stop=None, mode="debate"):
        n = self._begin("ds", history, model, stance, mode)
        if self.error_side == "ds":
            raise RuntimeError(self.error_message)
        time.sleep(self.delay)
        prev = history[-1][2] if history else "还没有人发言"
        text = ("DS聊天第%d句，接话：%s。" if mode == "chat" else "反方第%d次发言，接着说：%s。")
        return {
            "text": text % (n, prev[:20]),
            "usage": {"prompt_tokens": 50 * n, "completion_tokens": 20 * n, "total_tokens": 70 * n},
        }

    def balance(self):
        with self.lock:
            self.calls["balance"] += 1
            n = self.calls["balance"]
        return {"currency": "CNY", "total": 31.0 - n}

    def events_of(self, side):
        with self.lock:
            return [e for e in self.events if e["side"] == side]


class DebateRoomTestBase(unittest.TestCase):
    delay = 0.06

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="debate_room_test_")
        self.fake = FakeBackend(delay=self.delay)
        self.win = dr.MainWindow(
            gpt_fn=self.fake.gpt, ds_fn=self.fake.ds,
            balance_fn=self.fake.balance, records_dir=self.tmp,
        )
        app.processEvents()

    def tearDown(self):
        try:
            w = self.win
            if w.state in ("running", "paused"):
                w._on_stop()
            for worker in list(w._zombies):
                worker.wait(5000)
            if w.worker is not None:
                w.worker.stop()
                w.worker.wait(5000)
            w._timer.stop()
            w.close()
        finally:
            app.processEvents()
            pump(seconds=0.1)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def read_session(self, path=None):
        path = path or self.win.session_path
        with open(path, "r", encoding="utf-8") as f:
            return f.read()


class IdleTest(DebateRoomTestBase):
    def test_idle_opens_without_calling_anything(self):
        w, fk = self.win, self.fake
        pump(seconds=0.5)
        self.assertEqual(w.state, "idle")
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertEqual(fk.events, [])
        self.assertTrue(w.start_btn.isEnabled())
        self.assertTrue(w.new_btn.isEnabled())
        self.assertFalse(w.pause_btn.isEnabled())
        self.assertFalse(w.stop_btn.isEnabled())
        self.assertFalse(w.host_edit.isEnabled())
        self.assertFalse(w.host_send_btn.isEnabled())
        self.assertTrue(w.topic_edit.isEnabled())  # 待机时可编辑
        self.assertIsNone(w.session_path)
        self.assertEqual(os.listdir(self.tmp), [])
        self.assertIn("待机", w.badge.text())
        self.assertIn("第 0 / 3 轮", w.round_label.text())
        self.assertEqual(w.timer_label.text(), "00:00")
        self.assertEqual(w.metrics, {"gpt_tokens": 0, "ds_prompt": 0, "ds_completion": 0, "ds_total": 0})

    def test_typing_settings_does_not_trigger_calls(self):
        w, fk = self.win, self.fake
        w.topic_edit.setText("随便改个辩题会不会自动开始")
        w.rounds_spin.setValue(5)
        w.limit_spin.setValue(120)
        w.host_edit.setText("待机时打一行字")
        pump(seconds=0.3)
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertEqual(w.state, "idle")
        self.assertIn("第 0 / 5 轮", w.round_label.text())


class FullDebateTest(DebateRoomTestBase):
    def test_two_rounds_share_context_and_archive(self):
        w, fk = self.win, self.fake
        w.rounds_spin.setValue(2)
        w.start_btn.click()
        self.assertEqual(w.state, "running")
        self.assertFalse(w.start_btn.isEnabled())
        self.assertFalse(w.topic_edit.isEnabled())
        self.assertTrue(w.pause_btn.isEnabled() and w.stop_btn.isEnabled())
        self.assertTrue(w.host_edit.isEnabled() and w.host_send_btn.isEnabled())

        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=15), "2 轮辩论应在超时前结束")
        self.assertEqual([e["side"] for e in fk.events], ["gpt", "ds", "gpt", "ds"])
        self.assertEqual(fk.calls["gpt"], 2)
        self.assertEqual(fk.calls["ds"], 2)

        g1, d1, g2, d2 = fk.events
        # 共享上下文：发请求前的 history 依次增长，包含此前全部发言
        self.assertEqual(len(g1["history"]), 0)
        self.assertEqual(len(d1["history"]), 1)
        self.assertEqual(len(g2["history"]), 2)
        self.assertEqual(len(d2["history"]), 3)
        gpt1_text = d1["history"][0][2]
        ds1_text = g2["history"][1][2]
        gpt2_text = d2["history"][2][2]
        self.assertTrue(gpt1_text.startswith("正方第1次发言"))
        self.assertTrue(ds1_text.startswith("反方第1次发言"))
        self.assertTrue(gpt2_text.startswith("正方第2次发言"))
        # 正方第二次发言前读到了反方第一次发言
        self.assertEqual([h[0] for h in g2["history"]], ["gpt", "ds"])
        self.assertEqual(g2["history"][1][2], ds1_text)
        # 反方第二次发言前读到了正方第二次发言（且历史里还留着第一轮）
        self.assertEqual([h[0] for h in d2["history"]], ["gpt", "ds", "gpt"])
        self.assertEqual(d2["history"][2][2], gpt2_text)
        self.assertIn(ds1_text[:20], gpt2_text)  # 正方第二次发言引用了反方第一次的内容

        # 两栏各自显示自己的全部发言
        gpt_panel_text = w.gpt_panel.chat.toPlainText()
        ds_panel_text = w.ds_panel.chat.toPlainText()
        self.assertEqual((w.gpt_panel._count, w.ds_panel._count), (2, 2))
        self.assertIn(gpt1_text, gpt_panel_text)
        self.assertIn(gpt2_text, gpt_panel_text)
        self.assertIn(ds1_text, ds_panel_text)
        self.assertIn("反方第2次发言", ds_panel_text)

        # 模型与立场原样传给后端
        self.assertEqual(g1["model"], "gpt-6-luna")
        self.assertEqual(d1["model"], "deepseek-flash")
        self.assertEqual(g1["stance"], w.gpt_stance_edit.toPlainText().strip())
        self.assertEqual(d1["stance"], w.ds_stance_edit.toPlainText().strip())

        # Token 统计：GPT 100+200=300；DS 输入 50+100=150，输出 20+40=60，合计 210；全场 510
        self.assertEqual(w.metrics, {"gpt_tokens": 300, "ds_prompt": 150, "ds_completion": 60, "ds_total": 210})
        tl = w.tokens_label.text()
        for s in ("300", "150", "60", "210", "510"):
            self.assertIn(s, tl)
        # 费用：余额 30.00 → 28.00，账户差额 ≈ 2.0000
        cl = w.cost_label.text()
        self.assertIn("¥28.00", cl)
        self.assertIn("¥2.0000", cl)
        self.assertIn("订阅", cl)
        self.assertEqual(fk.calls["balance"], 3)  # 开场 1 次 + 每次 DeepSeek 发言后各 1 次

        # 存档
        path = w.session_path
        self.assertTrue(path and os.path.isfile(path))
        self.assertEqual(os.path.dirname(os.path.abspath(path)), os.path.abspath(self.tmp))
        content = self.read_session()
        for s in (engine.TOPIC,
                  "【第 1 轮 · 正方 ChatGPT】", "【第 1 轮 · 反方 DeepSeek】",
                  "【第 2 轮 · 正方 ChatGPT】", "【第 2 轮 · 反方 DeepSeek】",
                  "（用时 ", "tokens 输入", "==== 辩论结束（完成全部 2 轮） ====", "记录文件："):
            self.assertIn(s, content)
        for t in (gpt1_text, ds1_text, gpt2_text):
            self.assertIn(t, content)
        self.assertIn("反方第2次发言", content)
        # 密钥绝不出现在界面与存档里
        try:
            key = engine.load_ds_key()
        except Exception:
            key = ""
        if key:
            self.assertTrue(key not in content, "存档里不应出现 API Key")
            self.assertTrue(key not in gpt_panel_text and key not in ds_panel_text, "界面里不应出现 API Key")

        # 结束 → 回到待机态；不自动开下一场
        self.assertEqual(w.badge.text(), "● 已结束 · 待机")
        self.assertEqual(w.state, "ended")
        self.assertEqual(w.round_label.text(), "第 2 / 2 轮")
        self.assertTrue(w.start_btn.isEnabled() and w.new_btn.isEnabled() and w.topic_edit.isEnabled())
        self.assertFalse(w.pause_btn.isEnabled() or w.stop_btn.isEnabled() or w.host_send_btn.isEnabled())
        calls_before = dict(fk.calls)
        pump(seconds=0.5)
        self.assertEqual(fk.calls, calls_before)
        self.assertEqual(w.state, "ended")


class HostInterjectionTest(DebateRoomTestBase):
    delay = 0.25

    def test_host_interjection_goes_into_context_and_archive(self):
        w, fk = self.win, self.fake
        w.rounds_spin.setValue(2)
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.gpt_panel._count >= 1, timeout=6))

        # 每条发言后立刻落盘：正方第一条已写进 TXT，反方第一条还没返回
        content = self.read_session()
        self.assertIn("【第 1 轮 · 正方 ChatGPT】", content)
        self.assertNotIn("【第 1 轮 · 反方 DeepSeek】", content)

        cg, cd = w.gpt_panel._count, w.ds_panel._count
        msg = "主持人插话：请双方各举一个身边的具体例子。"
        w.host_edit.setText(msg)
        w.host_send_btn.click()
        self.assertEqual(w.host_edit.text(), "")
        self.assertEqual(w.gpt_panel._count, cg + 1)
        self.assertEqual(w.ds_panel._count, cd + 1)
        self.assertIn(msg, w.gpt_panel.chat.toPlainText())
        self.assertIn(msg, w.ds_panel.chat.toPlainText())
        content = self.read_session()
        self.assertIn("【主持人插话】", content)
        self.assertIn(msg, content)

        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=20))
        gpt_calls = fk.events_of("gpt")
        ds_calls = fk.events_of("ds")
        self.assertEqual(len(gpt_calls), 2)
        self.assertEqual(len(ds_calls), 2)
        # 下一轮请求的上下文里双方都拿到了主持人那句话
        self.assertIn(("host", "主持人", msg), gpt_calls[1]["history"])
        self.assertIn(("host", "主持人", msg), ds_calls[1]["history"])
        self.assertIn("反方第2次发言", self.read_session())


class PauseResumeTest(DebateRoomTestBase):
    delay = 0.30

    def test_pause_blocks_new_requests_resume_finishes(self):
        w, fk = self.win, self.fake
        w.rounds_spin.setValue(3)
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.ds_panel._count >= 1, timeout=10))

        w.pause_btn.click()
        self.assertEqual(w.state, "paused")
        self.assertEqual(w.pause_btn.text(), "继续")
        self.assertIn("已暂停", w.badge.text())
        self.assertFalse(w.start_btn.isEnabled())
        self.assertFalse(w.topic_edit.isEnabled())
        self.assertTrue(w.stop_btn.isEnabled())
        self.assertTrue(w.host_edit.isEnabled() and w.host_send_btn.isEnabled())

        # 等在途请求返回；之后不应再发起任何新请求
        pump(seconds=0.9)
        snapshot = dict(fk.calls)
        self.assertEqual(snapshot["ds"], 1)
        self.assertLessEqual(snapshot["gpt"], 2)
        pump(seconds=0.9)
        self.assertEqual(fk.calls, snapshot, "暂停后不应再发起新请求")
        self.assertEqual(w.state, "paused")
        self.assertEqual(w.round_label.text(), "第 2 / 3 轮")

        # 暂停期间计时不走
        e1 = w.elapsed
        pump(seconds=0.35)
        self.assertEqual(w.elapsed, e1)

        # 暂停时也能插话，恢复后双方都能看到
        msg = "主持人补一句：回答请给出具体数字。"
        w.host_edit.setText(msg)
        w.host_send_btn.click()
        self.assertIn(msg, self.read_session())
        self.assertIn(msg, w.gpt_panel.chat.toPlainText())
        self.assertIn(msg, w.ds_panel.chat.toPlainText())

        w.pause_btn.click()
        self.assertEqual(w.state, "running")
        self.assertEqual(w.pause_btn.text(), "暂停")
        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=20))
        self.assertEqual(fk.calls["gpt"], 3)
        self.assertEqual(fk.calls["ds"], 3)
        gpt_calls = fk.events_of("gpt")
        ds_calls = fk.events_of("ds")
        self.assertTrue(any(("host", "主持人", msg) in c["history"] for c in gpt_calls),
                        "恢复后的正方请求应带上暂停期间的插话")
        self.assertTrue(any(("host", "主持人", msg) in c["history"] for c in ds_calls),
                        "恢复后的反方请求应带上暂停期间的插话")
        self.assertIn("==== 辩论结束（完成全部 3 轮） ====", self.read_session())
        self.assertEqual(w.badge.text(), "● 已结束 · 待机")


class StopTest(DebateRoomTestBase):
    delay = 0.30

    def test_stop_halts_future_rounds_and_discards_inflight(self):
        w, fk = self.win, self.fake
        w.rounds_spin.setValue(5)
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.ds_panel._count >= 1 and w.gpt_panel._count >= 1, timeout=10))

        w.stop_btn.click()
        self.assertEqual(w.state, "ended")
        self.assertIn("已终止", w.badge.text())
        self.assertTrue(w.start_btn.isEnabled() and w.new_btn.isEnabled() and w.topic_edit.isEnabled())
        self.assertFalse(w.pause_btn.isEnabled() or w.stop_btn.isEnabled() or w.host_send_btn.isEnabled())
        counts = (w.gpt_panel._count, w.ds_panel._count)

        pump(seconds=0.8)      # 允许在途请求返回（应被丢弃）
        snap = dict(fk.calls)
        pump(seconds=0.9)
        self.assertEqual(fk.calls, snap, "终止后不应再发起新请求")
        self.assertLessEqual(snap["gpt"], 2)
        self.assertEqual(snap["ds"], 1)
        self.assertEqual((w.gpt_panel._count, w.ds_panel._count), counts, "在途结果不应再写进界面")
        self.assertEqual(w.state, "ended")
        self.assertEqual(w.round_label.text(), "第 2 / 5 轮")
        content = self.read_session()
        self.assertIn("主持人终止辩论", content)
        self.assertNotIn("辩论结束（完成全部", content)
        self.assertIn("【第 1 轮 · 正方 ChatGPT】", content)
        self.assertIn("【第 1 轮 · 反方 DeepSeek】", content)

        # 轮到 3 也没再继续
        pump(seconds=0.5)
        self.assertEqual(fk.calls, snap)


class MultiSessionTest(DebateRoomTestBase):
    def test_new_debate_resets_and_sessions_get_independent_archives(self):
        w, fk = self.win, self.fake
        w.rounds_spin.setValue(1)
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=10))
        p1 = w.session_path
        c1 = self.read_session(p1)
        self.assertIn(engine.TOPIC, c1)

        # 新建辩论：回到待机，清空界面，不触发任何请求
        calls = dict(fk.calls)
        w.new_btn.click()
        self.assertEqual(w.state, "idle")
        self.assertIn("待机", w.badge.text())
        self.assertIsNone(w.session_path)
        self.assertEqual((w.gpt_panel._count, w.ds_panel._count), (0, 0))
        self.assertEqual(w.metrics, {"gpt_tokens": 0, "ds_prompt": 0, "ds_completion": 0, "ds_total": 0})
        self.assertIn("第 0 / 1 轮", w.round_label.text())
        self.assertEqual(w.timer_label.text(), "00:00")
        self.assertTrue(w.start_btn.isEnabled() and w.topic_edit.isEnabled())
        self.assertFalse(w.pause_btn.isEnabled() or w.stop_btn.isEnabled() or w.host_send_btn.isEnabled())
        pump(seconds=0.3)
        self.assertEqual(fk.calls, calls)

        # 第二场：换辩题
        new_topic = "猫和狗，谁更通人性？"
        w.topic_edit.setText(new_topic)
        # 换了辩题，原来那套默认立场不再适用（自动清空），需要为这把辩题填新立场
        self.assertEqual(w.gpt_stance_edit.toPlainText().strip(), "")
        self.assertEqual(w.ds_stance_edit.toPlainText().strip(), "")
        w.gpt_stance_edit.setPlainText("正方：猫更通人性，会主动蹭你。")
        w.ds_stance_edit.setPlainText("反方：狗更通人性，会看家护主。")
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=10))
        p2 = w.session_path
        self.assertNotEqual(p1, p2)
        self.assertTrue(os.path.isfile(p1) and os.path.isfile(p2))
        self.assertEqual(self.read_session(p1), c1, "旧场次存档不应被改动")
        self.assertIn(new_topic, self.read_session(p2))
        self.assertIn("正方：猫更通人性", self.read_session(p2))
        self.assertIn("反方：狗更通人性", self.read_session(p2))
        self.assertNotIn(new_topic, self.read_session(p1))

        # 第三场：不点新建直接再开始，也必须独立存档
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=10))
        p3 = w.session_path
        self.assertNotIn(p3, (p1, p2))
        self.assertEqual(len(os.listdir(self.tmp)), 3)
        self.assertIn(new_topic, self.read_session(p3))


class ErrorHandlingTest(DebateRoomTestBase):
    delay = 0.05

    def test_backend_failure_stops_cleanly_and_can_restart(self):
        w, fk = self.win, self.fake
        fk.error_side = "ds"
        fk.error_message = "模拟网络超时，请稍后再试"
        w.rounds_spin.setValue(2)
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "error", timeout=10))
        self.assertIn("调用失败", w.badge.text())
        self.assertIn("模拟网络超时", w.notice_label.text())
        self.assertEqual(fk.calls["gpt"], 1)
        self.assertEqual(fk.calls["ds"], 1)
        self.assertFalse(w.pause_btn.isEnabled() or w.stop_btn.isEnabled() or w.host_send_btn.isEnabled())
        self.assertTrue(w.start_btn.isEnabled() and w.new_btn.isEnabled())
        p1 = w.session_path
        content = self.read_session(p1)
        self.assertIn("[错误]", content)
        self.assertIn("模拟网络超时", content)
        self.assertIn("【第 1 轮 · 正方 ChatGPT】", content)
        self.assertNotIn("反方第1次发言", content)  # 失败的消息不写
        pump(seconds=0.5)
        self.assertEqual(fk.calls, {"gpt": 1, "ds": 1, "balance": 1})
        self.assertEqual(w.state, "error")

        # 修好后重新开始，能完整走完；旧场次保留
        fk.error_side = None
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=12))
        self.assertEqual(fk.calls["gpt"], 3)
        self.assertEqual(fk.calls["ds"], 3)
        self.assertNotEqual(w.session_path, p1)
        self.assertIn("[错误]", self.read_session(p1))
        self.assertNotIn("[错误]", self.read_session(w.session_path))
        self.assertEqual(len(os.listdir(self.tmp)), 2)

    def test_gpt_failure_reported_on_left_panel(self):
        w, fk = self.win, self.fake
        fk.error_side = "gpt"
        fk.error_message = "codex 调用失败：模拟进程异常退出"
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "error", timeout=10))
        self.assertEqual(fk.calls["gpt"], 1)
        self.assertEqual(fk.calls["ds"], 0)
        self.assertIn("codex 调用失败", w.gpt_panel.chat.toPlainText())
        self.assertIn("调用失败", w.notice_label.text())
        self.assertIn("[错误]", self.read_session())
        pump(seconds=0.4)
        self.assertEqual(fk.calls["ds"], 0)


class ValidationTest(DebateRoomTestBase):
    def test_empty_topic_or_stance_does_not_start(self):
        w, fk = self.win, self.fake
        w.topic_edit.setText("   ")
        w.start_btn.click()
        self.assertEqual(w.state, "idle")
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertIn("辩题", w.notice_label.text())
        self.assertIsNone(w.session_path)
        self.assertEqual(os.listdir(self.tmp), [])

        w.topic_edit.setText("一个正常的辩题")
        w.ds_stance_edit.setPlainText("   ")
        w.start_btn.click()
        self.assertEqual(w.state, "idle")
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertIn("立场", w.notice_label.text())
        self.assertIsNone(w.session_path)
        pump(seconds=0.2)
        self.assertEqual(os.listdir(self.tmp), [])


class TopicChangeTest(DebateRoomTestBase):
    def test_changing_topic_clears_default_stances_and_refuses_start(self):
        w, fk = self.win, self.fake
        self.assertNotEqual(w.gpt_stance_edit.toPlainText().strip(), "")
        self.assertNotEqual(w.ds_stance_edit.toPlainText().strip(), "")

        w.topic_edit.setText("远程办公会不会取代大部分办公室工作？")
        # 默认立场属于默认辩题，不能张冠李戴带到新辩题里
        self.assertEqual(w.gpt_stance_edit.toPlainText().strip(), "")
        self.assertEqual(w.ds_stance_edit.toPlainText().strip(), "")
        self.assertIn("立场", w.notice_label.text())
        self.assertEqual(w.state, "idle")

        # 没填新立场就点开始：不调用任何 API，不发请求，不建档
        w.start_btn.click()
        self.assertEqual(w.state, "idle")
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertIn("立场", w.notice_label.text())
        self.assertIsNone(w.session_path)
        pump(seconds=0.2)
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertEqual(os.listdir(self.tmp), [])

        # 只填一方也不行
        w.gpt_stance_edit.setPlainText("正方立场：远程办公不会取代大部分办公室工作，现场协作与带新人无法被屏幕替代。")
        w.start_btn.click()
        self.assertEqual(w.state, "idle")
        self.assertEqual(fk.calls, ZERO_CALLS)

        # 两边都填好后就能开始，而且新立场真的传到了两个后端
        w.ds_stance_edit.setPlainText("反方立场：远程办公会取代大部分办公室工作，作品与交付记录才是新的信任凭证。")
        w.rounds_spin.setValue(1)
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=10))
        self.assertEqual(len(fk.events), 2)
        self.assertIn("远程办公不会取代", fk.events[0]["stance"])
        self.assertIn("远程办公会取代", fk.events[1]["stance"])
        self.assertNotIn("学会用 AI", fk.events[0]["stance"])

    def test_custom_stance_survives_topic_change_but_default_is_cleared(self):
        w, fk = self.win, self.fake
        w.gpt_stance_edit.setPlainText("正方自定义立场：这是我专门为新辩题写的，不要清掉。")
        w.topic_edit.setText("换一个辩题")
        # 自定义立场是用户自己写的，保留；反方还是默认立场 → 清空
        self.assertEqual(w.gpt_stance_edit.toPlainText().strip(), "正方自定义立场：这是我专门为新辩题写的，不要清掉。")
        self.assertEqual(w.ds_stance_edit.toPlainText().strip(), "")
        self.assertEqual(w.state, "idle")
        self.assertEqual(fk.calls, ZERO_CALLS)

    def test_topic_change_while_running_is_not_possible(self):
        w, fk = self.win, self.fake
        w.rounds_spin.setValue(1)
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "running", timeout=3))
        self.assertFalse(w.topic_edit.isEnabled())
        pump(until=lambda: w.state == "ended", timeout=10)
        self.assertTrue(w.topic_edit.isEnabled())  # 结束后又可编辑


class ChatModeTest(DebateRoomTestBase):
    """自由聊天模式：模式切换、共享上下文、存档、错误隔离。"""

    def enter_chat(self):
        w = self.win
        w.mode_chat_btn.click()
        app.processEvents()
        self.assertEqual(w.mode, "chat")
        return w

    def send(self, w, text):
        w.host_edit.setText(text)
        w.host_send_btn.click()
        app.processEvents()

    def test_switch_ui_does_not_call_anything(self):
        w, fk = self.win, self.fake
        pump(seconds=0.3)
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.enter_chat()
        pump(seconds=0.4)
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertIsNone(w.worker)
        self.assertIsNone(w.session_path)
        self.assertEqual(w.state, "idle")
        self.assertTrue(w.mode_chat_btn.isChecked())
        self.assertFalse(w.mode_debate_btn.isChecked())
        for hidden in (w.stance_box, w.rounds_spin, w.round_label, w.pause_btn, w.stop_btn, w.start_btn):
            self.assertTrue(hidden.isHidden(), "%s 在聊天模式下应隐藏" % hidden)
        self.assertEqual(w.new_btn.text(), "新建对话")
        self.assertEqual(w.topic_label.text(), "话题")
        self.assertEqual(w.host_chip.text(), "你说话")
        self.assertEqual(w.host_send_btn.text(), "发送")
        self.assertIn("聊天模式", w.badge.text())
        self.assertEqual(w.timer_label.text(), "—")
        self.assertTrue(w.host_edit.isEnabled() and w.host_send_btn.isEnabled())
        self.assertTrue(w.topic_edit.isEnabled() and w.limit_spin.isEnabled())
        self.assertIsNone(os.listdir(self.tmp) or None)
        # 切回辩论模式：界面复原，同样不调用任何接口
        w.mode_debate_btn.click()
        app.processEvents()
        self.assertEqual(w.mode, "debate")
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertFalse(w.stance_box.isHidden())
        self.assertFalse(w.rounds_spin.isHidden())
        self.assertFalse(w.round_label.isHidden())
        self.assertFalse(w.start_btn.isHidden())
        self.assertEqual(w.new_btn.text(), "新建辩论")
        self.assertEqual(w.host_chip.text(), "主持人插话")
        self.assertEqual(w.timer_label.text(), "00:00")
        self.assertIn("待机", w.badge.text())

    def test_chat_shared_context_metrics_and_archive(self):
        w, fk = self.enter_chat(), self.fake
        w.topic_edit.setText("周末怎么过")
        self.send(w, "你们好")
        # 发送即显示：两栏都出现主持人这句；存档立刻落盘
        self.assertEqual((w.gpt_panel._count, w.ds_panel._count), (1, 1))
        self.assertIn("你们好", w.gpt_panel.chat.toPlainText())
        self.assertIn("你们好", w.ds_panel.chat.toPlainText())
        self.assertTrue(w.session_path and os.path.basename(w.session_path).startswith("chat-"))
        first_content = self.read_session()
        for s in ("双 AI 辩论室 · 聊天记录", "话题：周末怎么过", "模式：自由聊天", "【主持人】", "你们好"):
            self.assertIn(s, first_content)

        # 双方实时回复
        self.assertTrue(pump(until=lambda: w.gpt_panel._count == 2 and w.ds_panel._count == 2, timeout=10),
                        "聊天模式应收到两位的回复")
        self.assertTrue(pump(until=lambda: w.thinking_side is None, timeout=5))
        self.assertEqual([e["side"] for e in fk.events], ["gpt", "ds"])
        g1, d1 = fk.events
        self.assertEqual((g1["mode"], d1["mode"]), ("chat", "chat"))
        self.assertIsNone(g1["stance"])
        self.assertIsNone(d1["stance"])
        # 共享上下文：GPT 看到主持人；DS 看到主持人和 GPT 刚说的
        self.assertEqual([h[0] for h in g1["history"]], ["host"])
        self.assertEqual(g1["history"][0][2], "你们好")
        self.assertEqual([h[0] for h in d1["history"]], ["host", "gpt"])
        gpt1_text = "GPT聊天第1句，回你：你们好。"
        self.assertEqual(d1["history"][1][2], gpt1_text)
        ds1_text = "DS聊天第1句，接话：%s。" % gpt1_text[:20]
        self.assertIn(gpt1_text, w.gpt_panel.chat.toPlainText())
        self.assertIn(ds1_text, w.ds_panel.chat.toPlainText())
        self.assertEqual(w.state, "idle")  # 聊天模式不会进入辩论的结束态
        self.assertIn("聊天模式", w.badge.text())

        # Token 统计照常累计
        self.assertEqual(w.metrics, {"gpt_tokens": 100, "ds_prompt": 50, "ds_completion": 20, "ds_total": 70})
        tl = w.tokens_label.text()
        for s in ("100", "50", "20", "70", "170"):
            self.assertIn(s, tl)

        content = self.read_session()
        for s in ("【ChatGPT】", "【DeepSeek】", gpt1_text, ds1_text, "用时 "):
            self.assertIn(s, content)
        # 密钥绝不出现在界面与存档里
        try:
            key = engine.load_ds_key()
        except Exception:
            key = ""
        if key:
            self.assertNotIn(key, content)
            self.assertNotIn(key, w.gpt_panel.chat.toPlainText() + w.ds_panel.chat.toPlainText())

        # 第二轮：GPT 能看到上一轮 DS 的回复 + 新的问题
        self.send(w, "再说具体点")
        self.assertTrue(pump(until=lambda: w.gpt_panel._count == 3 and w.ds_panel._count == 3, timeout=10))
        self.assertTrue(pump(until=lambda: w.thinking_side is None, timeout=5))
        g2, d2 = fk.events[2], fk.events[3]
        self.assertEqual([h[0] for h in g2["history"]], ["host", "gpt", "ds", "host"])
        self.assertEqual(g2["history"][1][2], gpt1_text)
        self.assertEqual(g2["history"][2][2], ds1_text)
        self.assertEqual(g2["history"][3][2], "再说具体点")
        self.assertEqual([h[0] for h in d2["history"]], ["host", "gpt", "ds", "host", "gpt"])
        gpt2_text = d2["history"][4][2]
        self.assertEqual(gpt2_text, "GPT聊天第2句，回你：再说具体点。")
        self.assertIn(gpt2_text, w.gpt_panel.chat.toPlainText())
        self.assertIn("DS聊天第2句", w.ds_panel.chat.toPlainText())
        content = self.read_session()
        self.assertEqual(content.count("【主持人】"), 2)
        self.assertEqual(content.count("【ChatGPT】"), 2)
        self.assertEqual(content.count("【DeepSeek】"), 2)
        self.assertIn("GPT聊天第2句", content)
        self.assertIn("DS聊天第2句", content)

    def test_new_chat_gets_independent_archive_and_context(self):
        w, fk = self.enter_chat(), self.fake
        self.send(w, "第一段")
        self.assertTrue(pump(until=lambda: w.gpt_panel._count == 2 and w.ds_panel._count == 2, timeout=10))
        self.assertTrue(pump(until=lambda: w.thinking_side is None, timeout=5))
        old_path = w.session_path
        self.assertIn("第一段", self.read_session(old_path))

        w.new_btn.click()
        app.processEvents()
        self.assertIsNone(w.session_path)
        self.assertEqual((w.gpt_panel._count, w.ds_panel._count), (0, 0))
        self.assertEqual(w.mode, "chat")
        self.assertIn("已新建一段聊天", w.notice_label.text())
        self.assertEqual(fk.calls["gpt"], 1)
        self.assertEqual(fk.calls["ds"], 1)
        old_content = self.read_session(old_path)
        self.assertIn("第一段", old_content)
        self.assertIn("新建对话", old_content)
        self.assertNotIn("第二段", old_content)

        self.send(w, "第二段")
        self.assertTrue(pump(until=lambda: w.gpt_panel._count == 2 and w.ds_panel._count == 2, timeout=10))
        self.assertTrue(pump(until=lambda: w.thinking_side is None, timeout=5))
        self.assertIsNotNone(w.session_path)
        self.assertNotEqual(w.session_path, old_path)
        new_content = self.read_session()
        self.assertIn("第二段", new_content)
        self.assertNotIn("第一段", new_content)
        # 新对话的上下文是全新的：只有第二段，没有第一段的残留
        self.assertEqual([h[0] for h in fk.events[-1]["history"]], ["host", "gpt"])
        self.assertEqual(fk.events[-1]["history"][0][2], "第二段")
        self.assertTrue(os.path.isfile(old_path))
        self.assertIn("第一段", self.read_session(old_path))

    def test_chat_failure_is_shown_and_thread_keeps_working(self):
        w, fk = self.enter_chat(), self.fake
        fk.error_side = "gpt"
        self.send(w, "第一问")
        self.assertTrue(pump(until=lambda: w.ds_panel._count == 2, timeout=10))
        self.assertTrue(pump(until=lambda: w.thinking_side is None, timeout=5))
        gpt_text = w.gpt_panel.chat.toPlainText()
        self.assertIn("调用失败 · 这一条没回上", gpt_text)
        self.assertIn("模拟网络超时", gpt_text)
        self.assertIn("ChatGPT", w.notice_label.text())
        self.assertIn("DS聊天第1句", w.ds_panel.chat.toPlainText())
        content = self.read_session()
        self.assertIn("[错误] ChatGPT 回复失败", content)
        self.assertIn("DS聊天第1句", content)
        # DS 这次看到的上下文里没有 GPT 的回复（因为 GPT 失败了），只有主持人
        self.assertEqual([h[0] for h in fk.events[-1]["history"]], ["host"])

        # 故障恢复后再发：线程还活着，两位都正常回复；失败那次不进入上下文
        fk.error_side = None
        self.send(w, "第二问")
        self.assertTrue(pump(until=lambda: w.gpt_panel._count == 4 and w.ds_panel._count == 4, timeout=10))
        self.assertTrue(pump(until=lambda: w.thinking_side is None, timeout=5))
        g_last = fk.events_of("gpt")[-1]
        self.assertEqual([h[0] for h in g_last["history"]], ["host", "ds", "host"])
        self.assertEqual(g_last["history"][0][2], "第一问")
        self.assertEqual(g_last["history"][2][2], "第二问")
        self.assertIn("GPT聊天第2句，回你：第二问。", w.gpt_panel.chat.toPlainText())
        self.assertIn("DS聊天第2句", w.ds_panel.chat.toPlainText())
        self.assertEqual(w.mode, "chat")

    def test_debate_running_cannot_switch_mode(self):
        w, fk = self.win, self.fake
        w.rounds_spin.setValue(1)
        w.start_btn.click()
        self.assertTrue(pump(until=lambda: w.state == "running", timeout=3))
        self.assertEqual(w.mode, "debate")
        w.mode_chat_btn.click()
        app.processEvents()
        self.assertEqual(w.mode, "debate")  # 辩论进行中不切换
        self.assertTrue(w.mode_debate_btn.isChecked())
        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=10))
        self.assertEqual(w.mode, "debate")
        # 结束后允许切到聊天
        w.mode_chat_btn.click()
        app.processEvents()
        self.assertEqual(w.mode, "chat")
        pump(seconds=0.3)
        self.assertEqual(fk.calls["gpt"], 1)   # 切换本身不发起任何请求
        self.assertEqual(fk.calls["ds"], 1)


class FakeReviewers:
    """假评审后端：记录每次调用拿到的入参（验证独立性），可模拟失败 / 空返回 / 挂起。"""

    def __init__(self, delay=0.04):
        self.delay = delay
        self.lock = threading.Lock()
        self.calls = []
        self.results = {}          # side -> "ok" / "fail" / "empty"
        self.hold = None           # threading.Event：未 set 时阻塞 hold_side
        self.hold_side = None
        self.gpt_text = "GPT评审正文：正方在论证结构上更完整。"
        self.ds_text = "DS评审正文：反方对主持人要求的例子回应更具体。"

    def _call(self, side, topic, stance_gpt, stance_ds, record_text, model, workdir=None, should_stop=None):
        with self.lock:
            self.calls.append({
                "side": side, "topic": topic, "stance_gpt": stance_gpt, "stance_ds": stance_ds,
                "record_text": record_text, "model": model, "workdir": workdir,
            })
        if self.hold is not None and self.hold_side in (None, side):
            self.hold.wait(5)
        mode = self.results.get(side, "ok")
        if mode == "fail":
            raise RuntimeError("模拟评审失败-" + side)
        if mode == "empty":
            return {"text": "", "tokens": 0}
        time.sleep(self.delay)
        if side == "gpt":
            return {"text": self.gpt_text, "tokens": 4321}
        return {"text": self.ds_text,
                "usage": {"prompt_tokens": 111, "completion_tokens": 222, "total_tokens": 333}}

    def gpt(self, *args, **kw):
        return self._call("gpt", *args, **kw)

    def ds(self, *args, **kw):
        return self._call("ds", *args, **kw)

    def calls_of(self, side):
        with self.lock:
            return [c for c in self.calls if c["side"] == side]


class ReviewTest(DebateRoomTestBase):
    """赛后独立评审：手动触发、互不可见、独立失败重试、报告导出与存档互不覆盖。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="debate_review_test_")
        self.fake = FakeBackend(delay=0.04)
        self.rev = FakeReviewers()
        self.win = dr.MainWindow(
            gpt_fn=self.fake.gpt, ds_fn=self.fake.ds,
            balance_fn=self.fake.balance, records_dir=self.tmp,
            review_gpt_fn=self.rev.gpt, review_ds_fn=self.rev.ds,
        )
        app.processEvents()

    def tearDown(self):
        try:
            for rw in list(self.win.review_workers.values()):
                try:
                    rw.stop()
                    rw.wait(5000)
                except RuntimeError:
                    pass
            pump(seconds=0.05)
        finally:
            super().tearDown()

    def run_debate(self, rounds=1, topic="远程办公会不会取代大部分办公室工作？"):
        w = self.win
        w.topic_edit.setText(topic)
        w.gpt_stance_edit.setPlainText("正方立场：不会取代办公室工作。")
        w.ds_stance_edit.setPlainText("反方立场：会取代大部分办公室工作。")
        w.rounds_spin.setValue(rounds)
        w.limit_spin.setValue(120)
        w.start_btn.click()
        app.processEvents()
        return w

    def finish_debate(self, rounds=1):
        w = self.run_debate(rounds)
        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=15), "辩论应在超时内正常结束")
        return w

    def wait_review(self, side, timeout=10):
        w = self.win
        ok = pump(until=lambda: w.reviews[side]["status"] in ("done", "failed")
                  and side not in w.review_workers, timeout=timeout)
        self.assertTrue(ok, "%s 评审应在超时内结束" % side)
        return w.reviews[side]

    def test_controls_and_no_review_before_manual_click(self):
        w, fk, rv = self.win, self.fake, self.rev
        pump(seconds=0.3)
        self.assertEqual(fk.calls, ZERO_CALLS)
        self.assertEqual(rv.calls, [])
        # 待机：评审相关按钮全部禁用，状态是待评审
        for b in (w.review_gpt_btn, w.review_ds_btn, w.view_review_btn, w.export_btn):
            self.assertFalse(b.isEnabled(), "%s 待机时应禁用" % b)
        self.assertEqual(w.review_gpt_status.text(), "○ 待评审")
        self.assertEqual(w.review_ds_status.text(), "○ 待评审")

        w = self.run_debate(rounds=2)
        self.assertEqual(w.state, "running")
        # 辩论进行中：不能评审
        for b in (w.review_gpt_btn, w.review_ds_btn, w.view_review_btn, w.export_btn):
            self.assertFalse(b.isEnabled())
        w._on_review("gpt")
        w._on_review("ds")
        self.assertEqual(rv.calls, [])

        self.assertTrue(pump(until=lambda: w.state == "ended", timeout=15))
        pump(seconds=0.3)
        # 辩完不自动评审：只有辩论本身的调用，评审调用为 0
        self.assertEqual(rv.calls, [])
        self.assertEqual((fk.calls["gpt"], fk.calls["ds"]), (2, 2))
        self.assertIsNotNone(w._frozen)
        self.assertTrue(w.review_gpt_btn.isEnabled())
        self.assertTrue(w.review_ds_btn.isEnabled())
        self.assertFalse(w.view_review_btn.isEnabled())
        self.assertTrue(w.export_btn.isEnabled())
        self.assertEqual(w.review_gpt_status.text(), "○ 待评审")
        self.assertEqual(w.review_ds_status.text(), "○ 待评审")
        self.assertIn("不会自动调用", w.notice_label.text())
        # 此时还没有任何评审文件：只有本场的辩论 TXT
        self.assertEqual(len(os.listdir(self.tmp)), 1)
        self.assertTrue(os.path.basename(w.session_path).startswith("debate-"))

    def test_two_independent_reviews_use_same_record_and_never_see_each_other(self):
        w, fk, rv = self.win, self.fake, self.rev
        w = self.finish_debate(rounds=1)
        orig = self.read_session()
        metrics_before = dict(w.metrics)
        topic = w._frozen["topic"]
        self.assertEqual(topic, "远程办公会不会取代大部分办公室工作？")
        self.assertEqual(w._frozen["stance_gpt"], "正方立场：不会取代办公室工作。")
        self.assertEqual(w._frozen["stance_ds"], "反方立场：会取代大部分办公室工作。")
        # 辩论的逐条发言都已进入 transcript（含双方各一条）
        self.assertEqual([x["side"] for x in w.transcript], ["gpt", "ds"])
        self.assertTrue(all(x["round"] == 1 and x["text"] for x in w.transcript))

        # 手动点 ChatGPT 评审
        w.review_gpt_btn.click()
        app.processEvents()
        self.assertEqual(w.reviews["gpt"]["status"], "running")
        self.assertIn("评审中", w.review_gpt_status.text())
        self.assertFalse(w.review_gpt_btn.isEnabled())      # 进行中不可重复点
        self.assertTrue(w.review_ds_btn.isEnabled())        # 另一方不受影响
        self.assertEqual(w.reviews["ds"]["status"], "waiting")
        g = self.wait_review("gpt")
        self.assertEqual(g["status"], "done")
        self.assertEqual(g["text"], rv.gpt_text)
        self.assertEqual(g["tokens"], 4321)
        self.assertEqual(g["model"], "gpt-6-luna")
        self.assertEqual(len(rv.calls), 1)
        call_g = rv.calls[0]
        self.assertEqual(call_g["side"], "gpt")

        # 先 DeepSeek 评审？这里按顺序：再点 DeepSeek 评审
        w.review_ds_btn.click()
        app.processEvents()
        self.assertEqual(w.reviews["ds"]["status"], "running")
        d = self.wait_review("ds")
        self.assertEqual(d["status"], "done")
        self.assertEqual(d["text"], rv.ds_text)
        self.assertEqual(d["tokens"], 333)
        self.assertEqual(d["usage"], {"prompt_tokens": 111, "completion_tokens": 222, "total_tokens": 333})
        self.assertEqual(d["model"], "deepseek-flash")
        self.assertEqual(len(rv.calls), 2)
        call_d = rv.calls[1]
        self.assertEqual(call_d["side"], "ds")

        # 两位评审拿到的原始材料逐字相同：同一辩题、立场、发言记录、工作目录
        for key in ("topic", "stance_gpt", "stance_ds", "record_text", "workdir"):
            self.assertEqual(call_g[key], call_d[key], "两位评审的 %s 应完全相同" % key)
        self.assertEqual(call_g["model"], "gpt-6-luna")
        self.assertEqual(call_d["model"], "deepseek-flash")
        rec = call_g["record_text"]
        self.assertIn("【第 1 轮 · 正方 ChatGPT】", rec)
        self.assertIn("【第 1 轮 · 反方 DeepSeek】", rec)
        for item in w.transcript:
            self.assertIn(item["text"], rec)
        # 独立性：双方评审的输入里都不含任何评审结果（先评的 GPT 也没被塞给 DS）
        for c in (call_g, call_d):
            blob = json.dumps(c, ensure_ascii=False)
            self.assertNotIn(rv.gpt_text, blob)
            self.assertNotIn(rv.ds_text, blob)
            self.assertNotIn("GPT评审正文", blob)
            self.assertNotIn("DS评审正文", blob)

        # 状态标签反映进度与 token
        self.assertEqual(w.review_gpt_status.text(), "✓ 已完成 · 4,321 tokens")
        self.assertEqual(w.review_ds_status.text(), "✓ 已完成 · 333 tokens")
        self.assertTrue(w.view_review_btn.isEnabled())
        self.assertFalse(w.review_gpt_btn.isEnabled())   # 已完成不重复调用
        self.assertFalse(w.review_ds_btn.isEnabled())
        # 查看评审文本：两位各自全文 + 标题
        view = dr.build_review_view(w.reviews)
        self.assertIn("【ChatGPT 评审】", view)
        self.assertIn("【DeepSeek 评审】", view)
        self.assertIn(rv.gpt_text, view)
        self.assertIn(rv.ds_text, view)

        # 评审不并入辩论的 Token 行；辩论 metrics 未变
        self.assertEqual(w.metrics, metrics_before)
        self.assertNotIn("4,321", w.tokens_label.text())
        self.assertNotIn("4321", w.tokens_label.text().replace(",", ""))

        # 独立评审文件：每份只含自己的结果；原始 TXT 不被评审覆盖
        stem = os.path.splitext(os.path.basename(w.session_path))[0]
        gpt_file = os.path.join(self.tmp, stem + ".review-gpt.md")
        ds_file = os.path.join(self.tmp, stem + ".review-ds.md")
        self.assertEqual(w.reviews["gpt"]["path"], gpt_file)
        self.assertEqual(w.reviews["ds"]["path"], ds_file)
        gpt_md = self.read_session(gpt_file)
        ds_md = self.read_session(ds_file)
        self.assertIn("# ChatGPT 评审 · 独立评审", gpt_md)
        self.assertIn(rv.gpt_text, gpt_md)
        self.assertNotIn(rv.ds_text, gpt_md)
        self.assertIn("# DeepSeek 评审 · 独立评审", ds_md)
        self.assertIn(rv.ds_text, ds_md)
        self.assertNotIn(rv.gpt_text, ds_md)
        self.assertEqual(self.read_session(), orig)

        # 已完成后再点（按钮已禁用 / 直接调方法）都不会重复消耗
        w.review_gpt_btn.click()
        w.review_ds_btn.click()
        w._on_review("gpt")
        w._on_review("ds")
        pump(seconds=0.25)
        self.assertEqual(len(rv.calls_of("gpt")), 1)
        self.assertEqual(len(rv.calls_of("ds")), 1)

    def test_one_side_failure_isolated_and_retry(self):
        w, rv = self.win, self.rev
        w = self.finish_debate(1)
        rv.results["gpt"] = "fail"
        w.review_gpt_btn.click()
        g = self.wait_review("gpt")
        self.assertEqual(g["status"], "failed")
        self.assertIn("模拟评审失败-gpt", g["error"])
        self.assertEqual(g["text"], "")
        self.assertEqual(g["tokens"], 0)
        self.assertEqual(w.review_gpt_status.text(), "✗ 失败 · 可重试")
        self.assertTrue(w.review_gpt_btn.isEnabled())       # 失败可单独重试
        self.assertFalse(w.view_review_btn.isEnabled())     # 还没有任何成功结果
        self.assertFalse(os.path.exists(w._review_path("gpt")))

        # DeepSeek 评审不受 ChatGPT 失败影响
        w.review_ds_btn.click()
        d = self.wait_review("ds")
        self.assertEqual(d["status"], "done")
        self.assertEqual(d["text"], rv.ds_text)
        self.assertEqual(w.reviews["gpt"]["status"], "failed")
        self.assertTrue(w.review_gpt_btn.isEnabled())
        self.assertTrue(w.view_review_btn.isEnabled())
        view = dr.build_review_view(w.reviews)
        self.assertIn("【ChatGPT 评审】", view)
        self.assertIn("评审失败：模拟评审失败-gpt", view)
        self.assertIn(rv.ds_text, view)

        # 重试 ChatGPT 成功
        rv.results["gpt"] = "ok"
        w.review_gpt_btn.click()
        g = self.wait_review("gpt")
        self.assertEqual(g["status"], "done")
        self.assertEqual(g["text"], rv.gpt_text)
        self.assertEqual(len(rv.calls_of("gpt")), 2)
        self.assertEqual(len(rv.calls_of("ds")), 1)
        self.assertTrue(os.path.exists(w._review_path("gpt")))
        self.assertEqual(w.review_gpt_status.text(), "✓ 已完成 · 4,321 tokens")

        # 新建一场：DS 返回空内容按失败处理、可重试，也不影响同场 GPT
        w.new_btn.click()
        app.processEvents()
        self.assertEqual(w.state, "idle")
        self.assertIsNone(w._frozen)
        self.assertEqual(w.reviews["gpt"]["status"], "waiting")
        self.assertEqual(w.reviews["ds"]["status"], "waiting")
        self.assertEqual(w.review_gpt_status.text(), "○ 待评审")
        self.assertFalse(w.review_gpt_btn.isEnabled())
        self.assertFalse(w.export_btn.isEnabled())

        self.finish_debate(1)
        rv.results["ds"] = "empty"
        w.review_ds_btn.click()
        d = self.wait_review("ds")
        self.assertEqual(d["status"], "failed")
        self.assertIn("评审返回空内容", d["error"])
        self.assertFalse(os.path.exists(w._review_path("ds")))
        rv.results["ds"] = "ok"
        w.review_gpt_btn.click()
        g = self.wait_review("gpt")
        self.assertEqual(g["status"], "done")
        self.assertEqual(w.reviews["ds"]["status"], "failed")
        self.assertTrue(w.review_ds_btn.isEnabled())
        w.review_ds_btn.click()
        d = self.wait_review("ds")
        self.assertEqual(d["status"], "done")
        self.assertEqual(d["text"], rv.ds_text)
        self.assertTrue(os.path.exists(w._review_path("ds")))

    def test_stopped_or_failed_debate_cannot_be_reviewed(self):
        w, fk, rv = self.win, self.fake, self.rev
        w = self.run_debate(rounds=3)
        self.assertEqual(w.state, "running")
        w._on_stop()
        app.processEvents()
        self.assertEqual(w.state, "ended")
        self.assertIsNone(w._frozen)
        for b in (w.review_gpt_btn, w.review_ds_btn, w.view_review_btn, w.export_btn):
            self.assertFalse(b.isEnabled())
        self.assertEqual(w.review_gpt_status.text(), "— 未完成全部轮次，不可评审")
        self.assertEqual(w.review_ds_status.text(), "— 未完成全部轮次，不可评审")
        w._on_review("gpt")
        w._on_review("ds")
        self.assertIsNone(w._export_report(os.path.join(self.tmp, "x.md")))
        pump(seconds=0.25)
        self.assertEqual(rv.calls, [])
        self.assertNotIn("review-", " ".join(os.listdir(self.tmp)))

        # 调用失败结束的辩论同样不可评审，直到主持人重新完整跑完一场
        fk.error_side = "gpt"
        fk.error_message = "模拟网络中断"
        w.new_btn.click()
        app.processEvents()
        self.run_debate(1)
        self.assertTrue(pump(until=lambda: w.state == "error", timeout=10))
        for b in (w.review_gpt_btn, w.review_ds_btn, w.view_review_btn, w.export_btn):
            self.assertFalse(b.isEnabled())
        w._on_review("gpt")
        pump(seconds=0.25)
        self.assertEqual(rv.calls, [])
        self.assertIsNone(w._frozen)

    def test_running_review_blocks_new_mode_and_start_then_reset_on_new(self):
        w, fk, rv = self.win, self.fake, self.rev
        w = self.finish_debate(1)
        calls_before = dict(fk.calls)
        first_session = w.session_path
        rv.hold = threading.Event()
        rv.hold_side = "gpt"
        w.review_gpt_btn.click()
        self.assertEqual(w.reviews["gpt"]["status"], "running")
        self.assertTrue(pump(until=lambda: len(rv.calls_of("gpt")) == 1, timeout=3))
        self.assertIn("独立评审中", w.badge.text())   # 徽章不能看起来像在待机

        # 评审线程运行中：新建/开始/切模式/重复评审都被挡住
        self.assertFalse(w.new_btn.isEnabled())
        self.assertFalse(w.start_btn.isEnabled())
        self.assertFalse(w.mode_chat_btn.isEnabled())
        self.assertFalse(w.mode_debate_btn.isEnabled())
        self.assertFalse(w.review_gpt_btn.isEnabled())
        self.assertTrue(w.review_ds_btn.isEnabled())   # 另一侧可并行评审
        self.assertEqual(w.state, "ended")
        w._on_new()
        w._switch_mode("chat")
        app.processEvents()
        self.assertEqual(w.mode, "debate")
        self.assertEqual(w.session_path, first_session)
        self.assertEqual(w.state, "ended")
        self.assertIn("评审进行中", w.notice_label.text())
        w._on_start()
        app.processEvents()
        self.assertEqual(w.state, "ended")
        self.assertEqual(fk.calls, calls_before)       # 没有发起新的辩论请求
        self.assertEqual(len(rv.calls_of("gpt")), 1)   # 也没有重复评审

        # 另一侧并行评审并可先完成；本次导出会把进行中的 GPT 明确标注为未完成
        w.review_ds_btn.click()
        d = self.wait_review("ds")
        self.assertEqual(d["status"], "done")
        self.assertEqual(w.reviews["gpt"]["status"], "running")
        self.assertIn("独立评审中", w.badge.text())   # 还有一方在评，仍是评审中
        self.assertFalse(w.new_btn.isEnabled())        # GPT 还在跑
        mid = w._export_report(os.path.join(self.tmp, "进行中导出.md"))
        self.assertEqual(mid, os.path.join(self.tmp, "进行中导出.md"))
        mid_text = self.read_session(mid)
        self.assertIn("导出时评审仍在进行中", mid_text)
        self.assertIn(rv.ds_text, mid_text)
        self.assertNotIn(rv.gpt_text, mid_text)

        # 放行 → GPT 完成，控件恢复
        rv.hold.set()
        g = self.wait_review("gpt")
        self.assertEqual(g["status"], "done")
        self.assertEqual(w.badge.text(), "● 已结束 · 待机")   # 评审全部结束回到待机徽章
        self.assertTrue(w.new_btn.isEnabled())
        self.assertTrue(w.start_btn.isEnabled())
        self.assertTrue(w.mode_chat_btn.isEnabled())
        self.assertTrue(w.mode_debate_btn.isEnabled())
        self.assertTrue(w.export_btn.isEnabled())
        stem = os.path.splitext(os.path.basename(first_session))[0]
        old_gpt = os.path.join(self.tmp, stem + ".review-gpt.md")
        old_ds = os.path.join(self.tmp, stem + ".review-ds.md")
        self.assertTrue(os.path.exists(old_gpt) and os.path.exists(old_ds))

        # 新建辩论：新场清空评审状态与逐条记录，但旧场评审文件保留
        w.new_btn.click()
        app.processEvents()
        self.assertEqual(w.state, "idle")
        self.assertEqual(w.transcript, [])
        self.assertEqual(w.reviews["gpt"]["status"], "waiting")
        self.assertEqual(w.reviews["ds"]["status"], "waiting")
        self.assertFalse(w.review_gpt_btn.isEnabled())
        self.assertFalse(w.export_btn.isEnabled())
        self.assertTrue(os.path.exists(old_gpt) and os.path.exists(old_ds))
        self.assertIn(rv.gpt_text, self.read_session(old_gpt))
        self.assertIn(rv.ds_text, self.read_session(old_ds))

        # 新场跑完、评审：用新的独立文件名，不复用旧场结果
        rv.hold = None
        w2 = self.finish_debate(1)
        self.assertNotEqual(w2.session_path, first_session)
        self.assertEqual(w2.reviews["gpt"]["text"], "")
        self.assertEqual(w2.review_gpt_status.text(), "○ 待评审")
        w2.review_gpt_btn.click()
        g2 = self.wait_review("gpt")
        self.assertEqual(g2["status"], "done")
        stem2 = os.path.splitext(os.path.basename(w2.session_path))[0]
        self.assertNotEqual(stem2, stem)
        self.assertEqual(g2["path"], os.path.join(self.tmp, stem2 + ".review-gpt.md"))
        self.assertIn(rv.gpt_text, self.read_session(g2["path"]))

    def test_export_full_report_md_and_txt_and_original_untouched(self):
        w, rv = self.win, self.rev
        w = self.finish_debate(1)
        orig = self.read_session()
        gpt_file, ds_file = w._review_path("gpt"), w._review_path("ds")

        w.review_gpt_btn.click()
        self.wait_review("gpt")
        gpt_md = self.read_session(gpt_file)
        md_path = os.path.join(self.tmp, "报告-一评.md")
        self.assertEqual(w._export_report(md_path), md_path)
        md = self.read_session(md_path)
        self.assertIn("# 双 AI 辩论室 · 完整报告", md)
        self.assertIn("## 一、原始辩论记录", md)
        self.assertIn("## 二、ChatGPT 评审（独立评审）", md)
        self.assertIn("## 三、DeepSeek 评审（独立评审）", md)
        self.assertIn(orig.strip(), md)
        self.assertIn(rv.gpt_text, md)
        self.assertIn("未完成（尚未评审）", md)
        self.assertNotIn(rv.ds_text, md)
        # 三段顺序：原始记录 → ChatGPT 评审 → DeepSeek 评审
        self.assertLess(md.index("## 一、原始辩论记录"), md.index("## 二、ChatGPT 评审"))
        self.assertLess(md.index("## 二、ChatGPT 评审"), md.index("## 三、DeepSeek 评审"))
        self.assertLess(md.index(orig.strip()), md.index(rv.gpt_text))
        self.assertEqual(self.read_session(gpt_file), gpt_md)   # 报告不会覆盖单份评审
        self.assertFalse(os.path.exists(ds_file))

        w.review_ds_btn.click()
        self.wait_review("ds")
        ds_md = self.read_session(ds_file)
        self.assertIn(rv.ds_text, ds_md)
        self.assertNotIn(rv.gpt_text, ds_md)
        txt_path = os.path.join(self.tmp, "报告-双评.txt")
        self.assertEqual(w._export_report(txt_path), txt_path)
        txt = self.read_session(txt_path)
        for s in (orig.strip(), rv.gpt_text, rv.ds_text, "## 一、原始辩论记录", "## 二、ChatGPT 评审（独立评审）",
                  "## 三、DeepSeek 评审（独立评审）", "状态：已完成"):
            self.assertIn(s, txt)
        self.assertNotIn("未完成（尚未评审）", txt)
        # 导出后：原始 TXT 与两份评审文件原样
        self.assertEqual(self.read_session(), orig)
        self.assertEqual(self.read_session(gpt_file), gpt_md)
        self.assertEqual(self.read_session(ds_file), ds_md)
        # 评审失败时导出的报告给出明确失败原因，不编造内容
        rv.results["gpt"] = "fail"
        w._on_new()
        w = self.finish_debate(1)
        w.review_gpt_btn.click()
        g = self.wait_review("gpt")
        self.assertEqual(g["status"], "failed")
        fail_path = os.path.join(self.tmp, "报告-失败.md")
        self.assertEqual(w._export_report(fail_path), fail_path)
        fail_md = self.read_session(fail_path)
        self.assertIn("未完成（评审失败：模拟评审失败-gpt）", fail_md)
        self.assertIn("未完成（尚未评审）", fail_md)
        self.assertNotIn(rv.gpt_text, fail_md)
        self.assertNotIn(rv.ds_text, fail_md)

    def test_export_dialog_flow_confirms_incomplete_and_fixes_suffix(self):
        w, rv = self.win, self.rev
        w = self.finish_debate(1)
        w.review_gpt_btn.click()
        self.wait_review("gpt")
        target = os.path.join(self.tmp, "对话框导出")
        with mock.patch.object(dr.QMessageBox, "question", return_value=dr.QMessageBox.No) as q:
            with mock.patch.object(dr.QFileDialog, "getSaveFileName",
                                   return_value=(target + ".md", "Markdown 文件 (*.md)")):
                w.export_btn.click()
                app.processEvents()
        self.assertEqual(q.call_count, 1)          # 有未完成评审：先确认
        self.assertIn("DeepSeek 评审", q.call_args[0][2])
        self.assertIn("未完成", q.call_args[0][2])
        self.assertFalse(os.path.exists(target + ".md"))
        with mock.patch.object(dr.QMessageBox, "question", return_value=dr.QMessageBox.Yes) as q2:
            with mock.patch.object(dr.QFileDialog, "getSaveFileName",
                                   return_value=(target, "文本文件 (*.txt)")):
                w.export_btn.click()
                app.processEvents()
        self.assertEqual(q2.call_count, 1)
        out = target + ".txt"                       # 没写后缀：按所选过滤器补 .txt
        self.assertTrue(os.path.exists(out))
        txt = self.read_session(out)
        self.assertIn("# 双 AI 辩论室 · 完整报告", txt)
        self.assertIn("未完成（尚未评审）", txt)
        self.assertIn("完整报告已导出", w.notice_label.text())
        self.assertIn(out, w.notice_label.text())
        # 两位评审都完成时导出不再弹未完成确认；取消保存则什么都不写
        w.review_ds_btn.click()
        self.wait_review("ds")
        with mock.patch.object(dr.QMessageBox, "question") as q3:
            with mock.patch.object(dr.QFileDialog, "getSaveFileName", return_value=("", "")):
                w.export_btn.click()
                app.processEvents()
        self.assertEqual(q3.call_count, 0)

    def test_build_full_report_marks_each_state(self):
        frozen = {"session_stem": "s1", "topic": "T", "gpt_model": "g", "ds_model": "d"}
        orig = "原始记录正文\n"
        reviews = {
            "gpt": dict(dr.blank_review("gpt"), status="done", text="GPT正文", model="g",
                        tokens=5, time="t", elapsed=1.2),
            "ds": dict(dr.blank_review("ds"), status="running"),
        }
        out = dr.build_full_report(frozen, reviews, orig, exported_at="2026-01-01 00:00:00")
        self.assertIn(orig.strip(), out)
        self.assertIn("GPT正文", out)
        self.assertIn("未完成（导出时评审仍在进行中）", out)
        self.assertIn("尚未产出评审结果", out)
        reviews["ds"] = dict(dr.blank_review("ds"), status="failed", error="boom")
        out = dr.build_full_report(frozen, reviews, orig)
        self.assertIn("未完成（评审失败：boom）", out)
        self.assertIn("（这位评审没有给出结果，未做任何补写或替代。）", out)
        reviews["ds"] = dict(dr.blank_review("ds"), status="waiting")
        out = dr.build_full_report(frozen, reviews, orig)
        self.assertIn("未完成（尚未评审）", out)
        self.assertEqual(dr.review_status_text(reviews["ds"]), "○ 待评审")


class EngineTest(unittest.TestCase):
    def test_build_system_and_history(self):
        sys_prompt = engine.build_system("ds", "测试辩题", 123, "反方自定义立场")
        self.assertIn("测试辩题", sys_prompt)
        self.assertIn("反方自定义立场", sys_prompt)
        self.assertIn("123", sys_prompt)
        self.assertIn("主持人", sys_prompt)
        self.assertNotIn("正方（ChatGPT）", sys_prompt)
        hist = [("gpt", "正方·ChatGPT", "甲方观点"), ("host", "主持人", "主持人提问"),
                ("ds", "反方·DeepSeek", "乙方观点")]
        lines = "\n".join(engine.history_lines("测试辩题", hist))
        self.assertIn("[正方·ChatGPT] 甲方观点", lines)
        self.assertIn("[主持人] 主持人提问", lines)
        self.assertIn("[反方·DeepSeek] 乙方观点", lines)
        self.assertIn("你先立论", "\n".join(engine.history_lines("测试辩题", [])))

    def test_default_stance_used_when_empty(self):
        sys_prompt = engine.build_system("gpt", "测试辩题", 200, "   ")
        self.assertIn(engine.STANCE["gpt"], sys_prompt)

    def test_chat_prompt_is_not_debate_prompt(self):
        for side, other in (("gpt", "DeepSeek"), ("ds", "ChatGPT")):
            sys_prompt = engine.build_system(side, "周末怎么过", 120, "反方立场不应该出现", mode="chat")
            self.assertIn("聊天模式", sys_prompt)
            self.assertIn("周末怎么过", sys_prompt)
            self.assertIn(other, sys_prompt)
            self.assertIn("不是辩论赛", sys_prompt)
            self.assertNotIn("反方立场不应该出现", sys_prompt)
            self.assertNotIn("你现在要", sys_prompt)
        lines = "\n".join(engine.history_lines("周末怎么过", [], mode="chat"))
        self.assertIn("还没有人说话", lines)
        self.assertNotIn("你先立论", lines)
        lines = "\n".join(engine.history_lines(
            "周末怎么过", [("host", "主持人", "你们好"), ("gpt", "ChatGPT", "你好呀")], mode="chat"))
        self.assertIn("[主持人] 你们好", lines)
        self.assertIn("[ChatGPT] 你好呀", lines)

    def test_chat_history_marks_peer_and_request_reminds_to_reply(self):
        """聊天模式：记录里分清「你」和「另一位 AI」，请求文本里单独点出对方最近的话。"""
        hist = [("host", "主持人", "你们互相认识一下"),
                ("gpt", "ChatGPT", "我暗号狐狸芒果"), ("ds", "DeepSeek", "我暗号蓝鲸海盐")]
        g = "\n".join(engine.history_lines("", hist, mode="chat", me="gpt"))
        self.assertIn("[ChatGPT（你）] 我暗号狐狸芒果", g)
        self.assertIn("[DeepSeek（另一位 AI）] 我暗号蓝鲸海盐", g)
        self.assertIn("[主持人] 你们互相认识一下", g)
        d = "\n".join(engine.history_lines("", hist, mode="chat", me="ds"))
        self.assertIn("[DeepSeek（你）] 我暗号蓝鲸海盐", d)
        self.assertIn("[ChatGPT（另一位 AI）] 我暗号狐狸芒果", d)
        # 辩论模式不出现「你 / 另一位 AI」标注
        deb = "\n".join(engine.history_lines("辩题", hist))
        self.assertNotIn("（你）", deb)
        self.assertNotIn("另一位 AI", deb)
        # _peer_reminder：只点对方最近一条；没有对方发言返回 None；超长截断
        note = engine._peer_reminder("gpt", hist)
        self.assertIn("DeepSeek", note)
        self.assertIn("蓝鲸海盐", note)
        self.assertNotIn("狐狸芒果", note)
        self.assertIsNone(engine._peer_reminder("gpt", [("host", "主持人", "你好")]))
        self.assertIsNone(engine._peer_reminder("ds", [("ds", "DeepSeek", "我自己")]))
        long_note = engine._peer_reminder("gpt", [("ds", "DeepSeek", "长" * 300)])
        self.assertIn("…", long_note)
        self.assertLess(len(long_note), 300)
        # 请求层：真正发给模型的文本里带上角色标注 + 接话提醒
        captured = {}

        def fake_ds(messages, model, **kw):
            captured["ds"] = messages
            return {"text": "ok", "usage": {"total_tokens": 1}}

        old = engine._deepseek_chat
        engine._deepseek_chat = fake_ds
        try:
            engine.ds_request("", hist, 120, "deepseek-flash", mode="chat")
        finally:
            engine._deepseek_chat = old
        user_msg = captured["ds"][1]["content"]
        self.assertIn("[ChatGPT（另一位 AI）] 我暗号狐狸芒果", user_msg)
        self.assertIn("另一位 AI（ChatGPT）最近一条发言是：「我暗号狐狸芒果」", user_msg)
        self.assertEqual(user_msg.rstrip().splitlines()[-1],
                         "现在轮到你（DeepSeek）在聊天里说话：像群聊里的朋友一样自然回应。只输出你要说的内容。")

        def fake_codex(prompt, model, workdir, **kw):
            captured["gpt"] = prompt
            return {"text": "ok", "tokens": 0}

        old = engine._codex_exec
        engine._codex_exec = fake_codex
        try:
            engine.gpt_request("", hist, 120, "gpt-6-luna", ".", mode="chat")
        finally:
            engine._codex_exec = old
        prompt = captured["gpt"]
        self.assertIn("[DeepSeek（另一位 AI）] 我暗号蓝鲸海盐", prompt)
        self.assertIn("另一位 AI（DeepSeek）最近一条发言是：「我暗号蓝鲸海盐」", prompt)
        self.assertIn("不要只回答主持人、假装没看见它", prompt)
        # 辩论模式请求里不带聊天提醒
        engine._codex_exec = fake_codex
        try:
            engine.gpt_request("辩题", hist, 120, "gpt-6-luna", ".", mode="debate")
        finally:
            engine._codex_exec = old
        self.assertNotIn("另一位 AI", captured["gpt"])
        self.assertNotIn("（你）", captured["gpt"])

    def test_parse_codex_tokens(self):
        self.assertEqual(engine.parse_codex_tokens("tokens used\n5,790\n"), 5790)
        self.assertEqual(engine.parse_codex_tokens("tokens used: 1234"), 1234)
        self.assertEqual(engine.parse_codex_tokens("nothing here"), 0)

    def test_clean_strips_prefix_and_wrapping_quotes(self):
        self.assertEqual(engine.clean("正方：这是发言"), "这是发言")
        self.assertEqual(engine.clean("反方（DeepSeek）: 就这样"), "就这样")
        self.assertEqual(engine.clean("「没有前缀」的正文"), "「没有前缀」的正文")
        self.assertEqual(engine.clean("“被引号包住的正文”"), "被引号包住的正文")
        # 正常正文以「正方/反方」开头时不能被当成身份前缀误删
        normal = "正方第1次发言，回应前面的内容：还没有人发言。"
        self.assertEqual(engine.clean(normal), normal)
        self.assertEqual(engine.clean("【正方】: 立场不变"), "立场不变")

    def test_no_hardcoded_key_in_source(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        srcs = ""
        for name in ("debate_room.py", "debate_ai.py"):
            with open(os.path.join(here, name), "r", encoding="utf-8") as f:
                srcs += f.read()
        self.assertIsNone(re.search(r"sk-[A-Za-z0-9]{20,}", srcs))
        self.assertIn("DEEPSEEK_API_KEY", srcs)  # 只引用配置名，不引用值
        try:
            key = engine.load_ds_key()
        except Exception:
            key = ""
        if key:
            self.assertTrue(key not in srcs, "源码里不应出现真实 API Key")


class ReviewEngineTest(unittest.TestCase):
    """评审引擎层：提示词独立且材料一致、调用参数、渲染与底层重试/取消。"""

    def test_prompts_share_user_content_and_only_differ_in_reviewer_identity(self):
        sg, ug = engine.build_review_prompt(
            "gpt", "辩题A", "正方立场文字", "反方立场文字", "【第 1 轮 · 正方 ChatGPT】\n发言一")
        sd, ud = engine.build_review_prompt(
            "ds", "辩题A", "正方立场文字", "反方立场文字", "【第 1 轮 · 正方 ChatGPT】\n发言一")
        self.assertEqual(ug, ud)                 # 两位评审拿到的材料逐字相同
        self.assertNotEqual(sg, sd)
        self.assertIn("ChatGPT", sg)
        self.assertNotIn("DeepSeek", sg)
        self.assertIn("DeepSeek", sd)
        self.assertNotIn("ChatGPT", sd)
        for s in ("独立评审", "不要为了显得中立而刻意判平", "看不到另一位评审"):
            self.assertIn(s, sg)
            self.assertIn(s, sd)
        for s in ("【辩题】\n辩题A", "【正方立场（ChatGPT）】\n正方立场文字",
                  "【反方立场（DeepSeek）】\n反方立场文字", "发言一", "【评审要求】"):
            self.assertIn(s, ug)
        self.assertEqual(len(engine.REVIEW_SECTIONS), 8)
        for i, sec in enumerate(engine.REVIEW_SECTIONS):
            self.assertIn("%d. %s" % (i + 1, sec), ug)
        for kw in ("逻辑漏洞", "偷换概念", "未经验证的推断", "质疑与攻击", "哪些判断有事实或现实依据",
                   "哪些只是推测", "最有说服力", "最明显的不足", "重来一次", "独立结论"):
            self.assertIn(kw, ug)

    def test_render_transcript(self):
        t = [
            {"round": 1, "side": "gpt", "text": "正方开篇", "time": "10:00:01"},
            {"round": 0, "side": "host", "text": "主持人补充要求", "time": "10:00:05"},
            {"round": 1, "side": "ds", "text": "反方回应", "time": "10:00:09"},
            {"round": 2, "side": "gpt", "text": "正方第二轮", "time": "10:00:15"},
        ]
        out = engine.render_transcript(t)
        self.assertIn("【第 1 轮 · 正方 ChatGPT】\n正方开篇", out)
        self.assertIn("【主持人插话 · 10:00:05】\n主持人补充要求", out)
        self.assertIn("【第 1 轮 · 反方 DeepSeek】\n反方回应", out)
        self.assertIn("【第 2 轮 · 正方 ChatGPT】\n正方第二轮", out)
        self.assertLess(out.index("正方开篇"), out.index("主持人补充要求"))
        self.assertLess(out.index("主持人补充要求"), out.index("反方回应"))
        self.assertLess(out.index("反方回应"), out.index("正方第二轮"))
        self.assertEqual(engine.render_transcript([]), "（没有发言记录）")
        self.assertEqual(engine.render_transcript(None), "（没有发言记录）")

    def test_review_requests_use_shared_user_prompt_and_expected_params(self):
        seen = {}

        def fake_codex(prompt, model, workdir, timeout=240, should_stop=None, retries=2, warn_name=None):
            seen["gpt"] = {"prompt": prompt, "model": model, "workdir": workdir, "timeout": timeout,
                           "retries": retries, "warn_name": warn_name}
            return {"text": "GPT评审结果", "tokens": 777}

        def fake_chat(messages, model, max_tokens=1200, temperature=0.85, timeout=90,
                      should_stop=None, retries=3):
            seen["ds"] = {"messages": [dict(m) for m in messages], "model": model,
                          "max_tokens": max_tokens, "temperature": temperature,
                          "timeout": timeout, "retries": retries}
            return {"text": "DS评审结果",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}}

        cb = threading.Event().is_set
        with mock.patch.object(engine, "_codex_exec", fake_codex), \
                mock.patch.object(engine, "_deepseek_chat", fake_chat):
            a = engine.gpt_review_request("辩题A", "正方立场", "反方立场", "原始记录X", "gpt-模型",
                                          r"D:\w", should_stop=cb)
            b = engine.ds_review_request("辩题A", "正方立场", "反方立场", "原始记录X", "ds-模型",
                                         r"D:\w", should_stop=cb)
        self.assertEqual(a, {"text": "GPT评审结果", "tokens": 777})
        self.assertEqual(b["text"], "DS评审结果")
        self.assertEqual(b["usage"]["total_tokens"], 30)
        g, d = seen["gpt"], seen["ds"]
        self.assertEqual((g["model"], g["workdir"], g["timeout"], g["retries"], g["warn_name"]),
                         ("gpt-模型", r"D:\w", 600, 2, "ChatGPT 评审"))
        self.assertEqual((d["model"], d["max_tokens"], d["temperature"], d["timeout"], d["retries"]),
                         ("ds-模型", 3000, 0.3, 300, 2))
        self.assertEqual([m["role"] for m in d["messages"]], ["system", "user"])
        sg, ug = engine.build_review_prompt("gpt", "辩题A", "正方立场", "反方立场", "原始记录X")
        sd, ud = engine.build_review_prompt("ds", "辩题A", "正方立场", "反方立场", "原始记录X")
        self.assertEqual(g["prompt"], sg + "\n\n" + ug)
        self.assertEqual(d["messages"][0]["content"], sd)
        self.assertEqual(d["messages"][1]["content"], ug)   # 两位评审的 user 相同
        self.assertNotIn("独立评审", g["prompt"].split("【原始发言记录】")[1])  # 记录里没有任何评审内容

    def test_deepseek_chat_retry_cancel_and_error(self):
        class Resp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.payload).encode("utf-8")

        calls = {"n": 0}

        def flaky(req, timeout=0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("网络抖动")
            return Resp({"choices": [{"message": {"content": "恢复正常"}}],
                         "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}})

        with mock.patch.object(engine, "DS_OPENER", mock.Mock(open=flaky)), \
                mock.patch.object(engine, "_get_ds_key", lambda: "k"), \
                mock.patch.object(engine.time, "sleep", lambda s: None):
            out = engine._deepseek_chat([{"role": "user", "content": "hi"}], "m")
        self.assertEqual(out["text"], "恢复正常")
        self.assertEqual(out["usage"], {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7})
        self.assertEqual(calls["n"], 2)

        class Stop:
            def __init__(self):
                self.n = 0

            def __call__(self):
                self.n += 1
                return self.n >= 2

        sleeps = []
        with mock.patch.object(engine, "DS_OPENER", mock.Mock(open=mock.Mock(side_effect=OSError("挂了")))), \
                mock.patch.object(engine, "_get_ds_key", lambda: "k"), \
                mock.patch.object(engine.time, "sleep", lambda s: sleeps.append(s)):
            with self.assertRaises(engine.DebateCancelled):
                engine._deepseek_chat([{"role": "user", "content": "hi"}], "m", should_stop=Stop())
            with self.assertRaises(RuntimeError) as cm:
                engine._deepseek_chat([{"role": "user", "content": "hi"}], "m", retries=2)
        self.assertIn("DeepSeek 调用失败", str(cm.exception))
        self.assertIn("挂了", str(cm.exception))
        self.assertEqual(sleeps, [2])          # 重试 1 次（共 2 次尝试）只 sleep 一次

    def test_existing_debate_request_still_goes_through_shared_helper(self):
        seen = {}

        def fake_chat(messages, model, max_tokens=1200, temperature=0.85, timeout=90,
                      should_stop=None, retries=3):
            seen["ds"] = {"messages": messages, "model": model, "max_tokens": max_tokens,
                          "temperature": temperature, "timeout": timeout, "retries": retries}
            return {"text": "反方发言", "usage": {"total_tokens": 5}}

        def fake_codex(prompt, model, workdir, timeout=240, should_stop=None, retries=2, warn_name=None):
            seen["gpt"] = {"prompt": prompt, "model": model, "workdir": workdir, "timeout": timeout,
                           "retries": retries, "warn_name": warn_name}
            return {"text": "正方发言", "tokens": 9}

        hist = [("host", "主持人", "请开始")]
        with mock.patch.object(engine, "_deepseek_chat", fake_chat), \
                mock.patch.object(engine, "_codex_exec", fake_codex):
            d = engine.ds_request("辩题B", hist, 200, "deepseek-flash", stance="反方立场", timeout=88)
            g = engine.gpt_request("辩题B", hist, 200, "gpt-6-luna", r"D:\w", stance="正方立场", timeout=99)
        self.assertEqual(d["text"], "反方发言")
        self.assertEqual(g, {"text": "正方发言", "tokens": 9})
        ds_call, gpt_call = seen["ds"], seen["gpt"]
        self.assertEqual((ds_call["model"], ds_call["max_tokens"], ds_call["temperature"],
                          ds_call["timeout"], ds_call["retries"]),
                         ("deepseek-flash", 1200, 0.85, 88, 3))
        self.assertEqual([m["role"] for m in ds_call["messages"]], ["system", "user"])
        self.assertIn("反方立场", ds_call["messages"][0]["content"])
        self.assertIn("现在轮到你以「反方（DeepSeek）」身份发言", ds_call["messages"][1]["content"])
        self.assertEqual((gpt_call["model"], gpt_call["workdir"], gpt_call["timeout"],
                          gpt_call["retries"], gpt_call["warn_name"]),
                         ("gpt-6-luna", r"D:\w", 99, 2, "ChatGPT"))
        self.assertIn("正方立场", gpt_call["prompt"])
        self.assertIn("[主持人] 请开始", gpt_call["prompt"])
        self.assertIn("现在轮到你以「正方（ChatGPT）」身份发言", gpt_call["prompt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
