# -*- coding: utf-8 -*-
"""Geçici doğrulama: otomatik/çoklu modun İşlemler & Medya planını test eder."""
import sys
import types
import json

import xpost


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


class FakeApp:
    def __init__(self, post, link, link_url, reply, quote, like, repost, bookmark, text="MERHABA"):
        self.var_post = Var(post)
        self.var_link = Var(link)
        self.link_entry = types.SimpleNamespace(get=lambda: link_url)
        self.var_reply = Var(reply)
        self.var_quote = Var(quote)
        self.var_like = Var(like)
        self.var_repost = Var(repost)
        self.var_bookmark = Var(bookmark)
        self._text = text
        self.var_auto = Var(True)
        self.var_auto_cloud = Var(False)
        self.busy = False
        self._auto_token = 1
        self._auto_cycle_token = 1
        self._auto_phase = "generating"
        self._batch_active = True
        self._batch_token = 1
        self._batch_cycle_token = 1
        self._batch_done = 0
        self._batch_total = 2
        self._batch_phase = "generating"
        self.calls = []
        self.status = []
        self.finished = []
        self._ops_check = lambda: xpost.XPoster._ops_check(self)
        self._generated_plan_needs_text = lambda: xpost.XPoster._generated_plan_needs_text(self)
        self._build_generated_plan = lambda: xpost.XPoster._build_generated_plan(self)
        self._auto_send_post = lambda: xpost.XPoster._auto_send_post(self)
        self._batch_send_post = lambda: xpost.XPoster._batch_send_post(self)

    def build_styled_runs(self):
        return [(self._text, False, False)] if self._text else []

    def build_final(self):
        return self._text

    def _dispatch_send_plan(self, plan, sig="", status_msg=""):
        self.calls.append(("dispatch", plan, sig, status_msg))

    def _sync_auto_ui(self):
        pass

    def _sync_batch_ui(self):
        pass

    def _schedule_auto_next(self):
        self.calls.append(("auto_next",))

    def set_status(self, msg, error=False):
        self.status.append((msg, error))

    def _finish_batch(self, ok=True, msg=""):
        self.finished.append((ok, msg))


def plan_of(app):
    return xpost.XPoster._build_generated_plan(app)


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else " :: " + str(detail)))
    if not cond:
        raise AssertionError(name + " " + str(detail))


LINK = "https://x.com/kullanici/status/1234567890123456789?s=20"

# 1) Yalnız Yeni Gönderi (eski davranış korunuyor)
a = FakeApp(True, False, "", True, False, False, False, False)
p, sig, err = plan_of(a)
check("1 post_new plan", p and p["post_new"] and not p["do_link"] and p["text"] == "MERHABA" and not err, (p, sig, err))
check("1 needs text", a._generated_plan_needs_text())

# 2) Yalnız Link + Reply/Quote/Like/Repost/Bookmark
a = FakeApp(False, True, LINK, True, True, True, True, True)
p, sig, err = plan_of(a)
check("2 link-only plan", (p and not p["post_new"] and p["do_link"] and p["reply"] and p["quote"]
                            and p["like"] and p["repost"] and p["bookmark"] and p["text"] == "MERHABA"), (p, sig, err))
check("2 link in plan", p["link"] == LINK)
check("2 sig contains link", LINK in sig, sig)

# 3) İkisi birlikte
a = FakeApp(True, True, LINK, True, False, True, False, False)
p, sig, err = plan_of(a)
check("3 both", p["post_new"] and p["do_link"] and p["reply"] and p["like"] and not p["quote"], (p, err))

# 4) Pasif işlemler: metin gerekmiyor
a = FakeApp(False, True, LINK, False, False, True, True, True)
p, sig, err = plan_of(a)
check("4 passive-only plan", p and not a._generated_plan_needs_text() and p["text"] == "" and p["like"] and p["repost"] and p["bookmark"], (p, err))

# 5) Doğrulama hataları
for name, app_kwargs in [
    ("5a no ops", dict(post=False, link=False, link_url="", reply=True, quote=False, like=False, repost=False, bookmark=False)),
    ("5b link no url", dict(post=False, link=True, link_url="", reply=True, quote=False, like=False, repost=False, bookmark=False)),
    ("5c bad url", dict(post=False, link=True, link_url="https://x.com/home", reply=True, quote=False, like=False, repost=False, bookmark=False)),
    ("5d no chips", dict(post=False, link=True, link_url=LINK, reply=False, quote=False, like=False, repost=False, bookmark=False)),
]:
    a = FakeApp(**app_kwargs)
    p, sig, err = plan_of(a)
    check(name, p is None and bool(err), (p, err))

# 6) Otomatik gönderim yöntemi planı doğru üretiyor mu?
a = FakeApp(False, True, LINK, False, False, True, False, True)
ok = xpost.XPoster._auto_send_post(a)
p = a.calls[0][1]
check("6 auto dispatch", ok and not p["post_new"] and p["like"] and p["bookmark"] and "link" in a.calls[0][3], a.calls)

# 7) Çoklu gönderim yöntemi planı doğru üretiyor mu?
a = FakeApp(False, True, LINK, True, False, False, False, False)
ok = xpost.XPoster._batch_send_post(a)
p = a.calls[0][1]
check("7 batch dispatch", ok and p["reply"] and "1/2" in a.calls[0][3], a.calls)

# 8) Gerçek send_plan: link planı yalnızca link işlemlerini çağırıyor mu?
calls = []
xpost.ensure_chrome = lambda log: True
xpost.sync_playwright = lambda: FakePW()
xpost.is_logged_in = lambda page, timeout=3000: True
xpost._human_pause = lambda *a, **k: None
xpost._note_action_burst = lambda log: None
xpost.track_counter = lambda *a, **k: None
xpost.do_send = lambda *a, **k: calls.append("post_new")
xpost.do_link_actions = lambda page, plan, log: calls.append(
    "link:" + ",".join(k for k in ("reply", "quote", "like", "repost", "bookmark") if plan.get(k))
)
result = []
xpost.send_plan({"post_new": False, "text": "", "styled_runs": [], "plain_text": "", "image": None,
                 "do_link": True, "link": LINK, "reply": False, "quote": False,
                 "like": True, "repost": True, "bookmark": True},
                lambda *a, **k: None, lambda ok: result.append(ok))
check("8 dispatch to link actions", result == [True] and calls == ["link:like,repost,bookmark"], (result, calls))

calls.clear()
xpost.send_plan({"post_new": True, "text": "MERHABA", "styled_runs": [], "plain_text": "MERHABA", "image": None,
                 "do_link": False, "link": "", "reply": False, "quote": False,
                 "like": False, "repost": False, "bookmark": False},
                lambda *a, **k: None, lambda ok: result.append(ok))
check("9 dispatch to new post", result[-1] is True and calls == ["post_new"], (result, calls))

calls.clear()
xpost.send_plan({"post_new": True, "text": "MERHABA", "styled_runs": [], "plain_text": "MERHABA", "image": None,
                 "do_link": True, "link": LINK, "reply": True, "quote": False,
                 "like": False, "repost": False, "bookmark": False},
                lambda *a, **k: None, lambda ok: result.append(ok))
check("10 both in order", result[-1] is True and calls == ["post_new", "link:reply"], (result, calls))

# 11) Otomatik döngü: pasif işlemlerde metin üretimi atlanıyor mu?
a = FakeApp(False, True, LINK, False, False, True, True, False)
a.topic = types.SimpleNamespace(get=lambda *args: "fon mağdurları")
a.gen_busy = False
a._batch_active = False
a._auto_next_at = None
a.gen_calls = []
a._start_auto_gen_job = lambda *args, **kwargs: a.gen_calls.append((args, kwargs)) or True
a._arm_auto_tick = lambda: None
a._cancel_auto_timer = lambda: None
xpost.XPoster._start_auto_cycle(a)
check("11 auto skips generation", a.gen_calls == [] and a.calls and
      a.calls[-1][1]["like"] and not a.calls[-1][1]["post_new"], (a.gen_calls, a.calls))

# 12) Çoklu adım: pasif işlemlerde metin üretimi atlanıyor mu?
a = FakeApp(False, True, LINK, False, False, False, False, True)
a.topic = types.SimpleNamespace(get=lambda *args: "fon mağdurları")
a.gen_busy = False
a.gen_calls = []
a._start_auto_gen_job = lambda *args, **kwargs: a.gen_calls.append((args, kwargs)) or True
xpost.XPoster._start_batch_step(a)
check("12 batch skips generation", a.gen_calls == [] and a.calls and
      a.calls[-1][1]["bookmark"] and not a.calls[-1][1]["post_new"], (a.gen_calls, a.calls))

# 13) Açılış doğrulaması: geçersiz seçim otomasyonu başlatmıyor
class FakeToggle(FakeApp):
    def __init__(self, post, link, link_url, chips):
        super().__init__(post, link, link_url, *chips)
        self.var_auto = Var(False)
        self.var_batch = Var(False)
        self.var_auto_cloud = Var(False)
        self.var_auto_min = Var("2")
        self.var_batch_count = Var("2")
        self._auto_phase = "idle"
        self._batch_active = False
        self.gen_busy = False
        self._auto_next_at = None
        self.topic = types.SimpleNamespace(get=lambda *args: "konu")
        self._parse_auto_minutes = lambda: 2
        self._parse_batch_count = lambda: 2
        self._cloud_msg_config = lambda: (1, 1, 1)
        self._save_state = lambda: None
        self._cancel_auto_timer = lambda: None
        self._arm_auto_tick = lambda: None
        self.started_auto = []
        self.started_batch = []
        self._start_auto_cycle = lambda: self.started_auto.append(1)
        self._start_batch_step = lambda: self.started_batch.append(1)

a = FakeToggle(False, True, LINK, (False, False, False, False, False))
a.var_auto.set(True)
xpost.XPoster.toggle_auto(a)
check("13a auto blocked on no chips", not a.var_auto.get() and not a.started_auto and a.status[-1][1], a.status)

a = FakeToggle(False, True, LINK, (False, False, False, False, False))
a.var_batch.set(True)
xpost.XPoster.toggle_batch(a)
check("13b batch blocked on no chips", not a.var_batch.get() and not a.started_batch and a.status[-1][1], a.status)

a = FakeToggle(False, True, LINK, (False, False, True, False, False))
a.var_auto.set(True)
xpost.XPoster.toggle_auto(a)
check("13c auto starts for passive link", a.var_auto.get() and a.started_auto == [1], (a.status, a.started_auto))

print("\nTUM TESTLER GECTI")
