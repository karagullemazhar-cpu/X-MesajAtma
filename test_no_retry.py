# -*- coding: utf-8 -*-
"""Kritik düzeltme regresyon testi: doğrulanamayan gönderim otomatik tekrar edilmemeli."""
import types

import xpost

_REAL_DO_SEND = xpost.do_send


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else " :: " + str(detail)))
    if not cond:
        raise AssertionError(name + " " + str(detail))


class Var:
    def __init__(self, v):
        self.v = v
    def get(self):
        return self.v
    def set(self, v):
        self.v = v


class FakePage:
    url = "https://x.com/home"
    def is_closed(self):
        return False
    def bring_to_front(self):
        pass
    def goto(self, *a, **k):
        pass


class FakePW:
    chromium = types.SimpleNamespace(
        connect_over_cdp=lambda url: types.SimpleNamespace(
            contexts=[types.SimpleNamespace(pages=[FakePage()])],
            new_context=lambda: types.SimpleNamespace(pages=[FakePage()]),
        )
    )
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


PLAN = {"post_new": False, "text": "yanit", "styled_runs": [], "plain_text": "yanit", "image": None,
        "do_link": True, "link": "https://x.com/k/status/1234567890123456789",
        "reply": True, "quote": False, "like": False, "repost": False, "bookmark": False}


def run_send_plan(raise_what, calls, results, which="link"):
    xpost.ensure_chrome = lambda log: True
    xpost.sync_playwright = lambda: FakePW()
    xpost.is_logged_in = lambda page, timeout=3000: True
    xpost._human_pause = lambda *a, **k: None
    xpost._note_action_burst = lambda log: None
    xpost.track_counter = lambda *a, **k: None
    xpost.do_send = lambda *a, **k: (calls.append("post_new"), (_ for _ in ()).throw(raise_what))[1] if which == "post" else calls.append("post_new")
    xpost.do_link_actions = lambda page, plan, log: (calls.append("link"), (_ for _ in ()).throw(raise_what))[1] if which == "link" else calls.append("link")
    plan = dict(PLAN)
    if which == "post":
        plan.update(post_new=True, do_link=False)
    xpost.send_plan(plan, lambda *a, **k: None, lambda ok, no_retry=False: results.append((ok, no_retry)))


# 1) Link işlemiSubmitAttempted -> no_retry=True olarak iletiliyor
calls, results = [], []
run_send_plan(xpost.SubmitAttempted("dog-rulanamadi"), calls, results)
check("1 SubmitAttempted -> done(False, no_retry=True)",
      results == [(False, True)] and calls == ["link"], (results, calls))

# 2) Yeni gönderiSubmitAttempted -> aynı şekilde iletiliyor
calls, results = [], []
run_send_plan(xpost.SubmitAttempted("dog-rulanamadi"), calls, results, which="post")
check("2 post SubmitAttempted -> no_retry=True",
      results == [(False, True)] and calls == ["post_new"], (results, calls))

# 3) Sıradan hata eski davranış: no_retry=False
calls, results = [], []
run_send_plan(RuntimeError("cdp kesildi"), calls, results)
check("3 generic error -> no_retry=False", results == [(False, False)], results)

# 4) do_send artık SubmitAttempted'ı RuntimeError'a çevirmiyor
xpost._try_send = lambda *a, **k: (_ for _ in ()).throw(xpost.SubmitAttempted("denendi"))
try:
    _REAL_DO_SEND(FakePage(), "x", lambda *a, **k: None)
    raised = None
except Exception as e:
    raised = e
check("4 do_send preserves SubmitAttempted", isinstance(raised, xpost.SubmitAttempted), type(raised))

# 5) Quote doğrulama hatası SubmitAttempted üretiyor
xpost._prepare_and_submit = lambda *a, **k: ("posted", "modal_closed", "paste")
xpost._post_exists = lambda *a, **k: False
try:
    xpost._do_quote(FakePage(), object(), "123", "x", lambda *a, **k: None)
    raised = None
except Exception as e:
    raised = e
check("5 quote verification -> SubmitAttempted", isinstance(raised, xpost.SubmitAttempted), type(raised))


class FakeQueueApp:
    """_handle_queue_item için gerçek yöntemi çalıştıran sahte arayüz."""
    def __init__(self, auto=True, batch=False):
        self.theme = "light"
        self.status = types.SimpleNamespace(config=lambda **k: None)
        self.send_btn = types.SimpleNamespace(config=lambda **k: None)
        self.text = types.SimpleNamespace(delete=lambda *a: None)
        self._fmt_bold = self._fmt_italic = False
        self._login_done = types.SimpleNamespace(set=lambda: None)
        self._conn_state = "ready"
        self.q = types.SimpleNamespace(put=lambda *a: None)
        self.var_auto = Var(auto)
        self.var_batch = Var(batch)
        self._auto_phase = "sending"
        self._auto_cycle_token = self._auto_token = 7
        self._auto_next_at = 12345.0
        self._auto_sent_count = 0
        self._batch_active = batch
        self._batch_phase = "sending" if batch else "idle"
        self._batch_cycle_token = self._batch_token = 3
        self._batch_done = 0
        self._batch_total = 2
        self.events = []
        self._sync_fmt_buttons = lambda: None
        self._sync_conn_pill = lambda: None
        self._set_mark_buttons_state = lambda: None
        self.update_count = lambda: None
        self._save_state = lambda: None
        self._auto_mark_first_hashtag = lambda: self.events.append("mark")
        self._cancel_auto_timer = lambda: self.events.append("cancel_auto_timer")
        self._sync_auto_ui = lambda: None
        self._finish_batch = lambda ok=True, msg="": self.events.append(("finish_batch", ok, msg))
        self._schedule_batch_next = lambda: self.events.append("batch_next")
        self.set_status = lambda msg, error=False: self.events.append(("status", msg, error))

    def _schedule_auto_next(self):
        self.events.append("auto_next")


def handle(app, item):
    xpost.XPoster._handle_queue_item(app, item)


# 6) Otomatik mod + no_retry -> durur, asla yeniden zamanlamaz
a = FakeQueueApp()
handle(a, ("__done__", False, True))
check("6 auto no_retry stops mode",
      not a.var_auto.get() and "auto_next" not in a.events
      and "cancel_auto_timer" in a.events
      and any("DURDURULDU" in str(e) for e in a.events if isinstance(e, tuple)), a.events)
check("6b auto phase reset", a._auto_phase == "idle" and a._auto_cycle_token is None
      and a._auto_next_at is None, (a._auto_phase, a._auto_cycle_token, a._auto_next_at))

# 7) Eski 2'li kuyruk formatı / sıradan hata -> eskisi gibi yeniden dener
a = FakeQueueApp()
handle(a, ("__done__", False))
check("7 generic failure still reschedules", "auto_next" in a.events and a.var_auto.get(), a.events)

# 8) Başarılı gönderim -> sayaç artıyor, yeniden zamanlanıyor (regresyon yok)
a = FakeQueueApp()
handle(a, ("__done__", True))
check("8 success path unchanged", a._auto_sent_count == 1 and "auto_next" in a.events, a.events)

# 9) Çoklu mod + no_retry -> durur ve nedeni açıklanır
a = FakeQueueApp(batch=True)
handle(a, ("__done__", False, True))
fin = [e for e in a.events if isinstance(e, tuple) and e[0] == "finish_batch"]
check("9 batch no_retry stops with reason", len(fin) == 1 and fin[0][1] is False
      and "TEKRAR gönderilmedi" in fin[0][2], fin)

print("\nTUM NO-RETRY TESTLERI GECTI")
