"""اختبارات بدون إنترنت: تيليجرام و Claude وهميين."""
import json
import re

import pytest
from datetime import timedelta

import agent


@pytest.fixture(autouse=True)
def tmp_state(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "STATE_FILE", str(tmp_path / "state.enc"))
    monkeypatch.setattr(agent, "LEGACY_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(agent, "RETRY_WAIT", 0)
    monkeypatch.setattr(agent, "CHANNELS", [])  # الاختبارات ما تتصل بتيليجرام
    monkeypatch.setattr(agent, "SESSION_IDLE", timedelta(0))  # الاختبارات ما تنتظر جلسة
    monkeypatch.setattr(agent, "OPEN_ACCESS", False)
    agent._OFFERS_CACHE.clear()  # الاختبارات القديمة تفترض الموافقة اليدوية


class FakeTG:
    def __init__(self, updates, chat_id="111"):
        self.updates = updates
        self.chat_id = chat_id
        self.sent = []
        self.sent_to = []
        self.acked = []

    def get_updates(self, offset=None, wait=0):
        out, self.updates = self.updates, []
        return out

    def download(self, file_id):
        return b"img"

    def ack(self, uid):
        self.acked.append(uid)

    def send(self, text, chat_id=None, buttons=None):
        self.sent.append(text)
        self.buttons = buttons
        self.sent_to.append((str(chat_id or self.chat_id), text))


SAMPLE = {
    "summary": "الأسعار بين 449 و 900",
    "recommendation": "الخيار الأول",
    "options": [
        {"name": "B", "price_sar": 900, "url": "https://b"},
        {"name": "A", "price_sar": 449, "vat": "شامل", "coupon": "SAVE10", "url": "https://a"},
        {"name": "C", "price_sar": None},
    ],
    "warnings": ["تأكد من المخزون"],
}


def upd(uid, chat, text):
    return {"update_id": uid, "message": {"chat": {"id": int(chat)}, "text": text}}


def test_parse_result_json_tag():
    text = "بحثت...\n<json>" + json.dumps(SAMPLE, ensure_ascii=False) + "</json>"
    assert agent.parse_result(text)["options"][0]["name"] == "B"


def test_parse_result_fallback():
    r = agent.parse_result("نص بدون json")
    assert r["options"] == [] and r["raw"] == "نص بدون json"


def test_report_sorted_cheapest_first_no_recommendation():
    data = dict(SAMPLE)
    data["options"] = [dict(o, opinion="سعره ممتاز") for o in SAMPLE["options"]]
    rep = agent.format_report("فلتر", data)
    assert rep.index("1️⃣ A") < rep.index("2️⃣ B")
    assert "449 ريال" in rep and "SAVE10" in rep and "3️⃣" not in rep  # بدون سعر ينحذف
    assert "🏆 الأرخص" in rep and "راقب 1" in rep
    assert "💬 سعره ممتاز" in rep
    assert "التوصية" not in rep and "تنبيهات" not in rep and "الخيار الأول" not in rep


def test_split_message():
    text = "\n".join(["x" * 100] * 100)  # ~10k حرف
    parts = agent.split_message(text)
    assert all(len(p) <= agent.TG_LIMIT for p in parts)
    assert "".join(parts).replace("\n", "") == text.replace("\n", "")


def test_run_ignores_strangers_and_acks_all():
    tg = FakeTG([upd(1, "999", "فلتر"), upd(2, "111", "/start"), upd(9, "111", "1"), upd(3, "111", "فلتر جامبو")])
    calls = []
    handled = agent.run(tg, research_fn=lambda t, **k: calls.append(t) or SAMPLE)
    assert handled == 1 and calls == ["فلتر جامبو"]  # الغريب ما ينفذ بحث
    assert tg.acked == [1, 2, 9, 3]
    assert ("111", agent.HELP_TEXT) in tg.sent_to
    assert any(c == "111" and "يبي يستخدم" in m for c, m in tg.sent_to)
    assert any(c == "999" and "أرسلت طلبك" in m for c, m in tg.sent_to)


def test_run_survives_research_error():
    tg = FakeTG([upd(1, "111", "1"), upd(5, "111", "طلب"), upd(2, "111", "1"), upd(6, "111", "طلب2")])

    def boom(_, **k):
        raise ValueError("x")

    agent.run(tg, research_fn=boom)
    assert tg.acked == [1, 5, 2, 6]
    assert sum("صار خطأ" in s for s in tg.sent) == 2
    assert sum("خطأ تقني" in s for s in tg.sent) == 2


def test_research_pipeline_dedup_and_prompt():
    calls = []

    def fake_llm(prompt, system=""):
        calls.append((prompt, system))
        if not system:
            return json.dumps({"ar": "فلتر", "en": "filter"})
        return json.dumps(SAMPLE, ensure_ascii=False)

    def fake_search(q, domains=None):
        tag = (domains or ["local"])[0]
        extra = [{"title": "a", "url": "https://a", "content": "x"}, {"title": "b", "url": "https://b", "content": "x"}] \
            if domains is None else []  # الروابط اللي يرجعها Gemini لازم تكون من نتائج البحث
        return [{"title": "t", "url": "https://same", "content": "449 ريال"},
                {"title": q, "url": f"https://{tag}", "content": "x"}] + extra

    result = agent.research("فلتر", llm=fake_llm, search=fake_search,
                            extract=lambda urls: {"https://noon.com": "فلتر جامبو كامل السعر 496 ر.س شامل الضريبة",
                                                  "https://ebay.com": "Jumbo filter Place bid now"},
                            fetch=lambda u: {"price": 100.0, "currency": "SAR"}
                            if u in ("https://noon.com", "https://a", "https://b") else {})
    # noon.com مباشرة من بيانات الصفحة، و A و B من Gemini، و C بدون رابط = ينحذف
    assert sorted(o["url"] for o in result["options"]) == ["https://a", "https://b", "https://noon.com"]
    final_prompt = [p for p, s in calls if s][0]
    assert final_prompt.count("https://same") == 1 and "https://noon.com" in final_prompt
    assert "496 ر.س" in final_prompt
    assert "https://ebay.com" not in final_prompt  # مزاد ينحذف


def test_research_no_results():
    r = agent.research("x", llm=lambda p, s="": '{"ar":"a","en":"a"}', search=lambda q, d=None: [], extract=lambda u: {}, fetch=lambda u: {})
    assert r["options"] == [] and "ما رجع" in r["raw"]


def test_plan_covers_all_sources_both_languages():
    plan = agent.plan_queries("طلب", llm=lambda p, s="": '{"ar":"فلتر","en":"filter"}')
    names = {n for n, _, _ in plan}
    assert len(names) == 10 and len(plan) == 16
    assert ("أمازون", "فلتر سعر", ["amazon.sa"]) in plan
    assert any(n == "علي بابا" and "filter" in q for n, q, _ in plan)


def test_terms_fallback_on_bad_json():
    plan = agent.plan_queries("طلب", llm=lambda p, s="": "not json")
    assert all(q.startswith("طلب") for _, q, _ in plan)

def test_price_snippets_finds_prices():
    text = "فلتر جامبو ثلاث مراحل " + "كلام " * 300 + " السعر 496 ر.س شامل الضريبة " + "نص " * 300 + " SAR 1,299 قبل الخصم"
    snip = agent.price_snippets(text)
    assert "496 ر.س" in snip and "SAR 1,299" in snip and len(snip) < len(text)


def test_research_survives_extract_failure():
    def boom(urls):
        raise RuntimeError("x")
    r = agent.research("x", llm=lambda p, s="": '{"ar":"a","en":"a"}' if not s else '{"options":[]}',
                       search=lambda q, d=None: [{"url": "https://a", "title": "", "content": ""}], extract=boom,
                       fetch=lambda u: {})
    assert r["options"] == []


JSONLD = """<html><script type="application/ld+json">{"@context":"https://schema.org","@graph":[
{"@type":"BreadcrumbList"},{"@type":"Product","name":"Jumbo","offers":{"@type":"Offer","price":"1,200.00",
"priceCurrency":"SAR","availability":"https://schema.org/InStock"}}]}</script></html>"""


def test_parse_structured_price_jsonld():
    sd = agent.parse_structured_price(JSONLD)
    assert sd["price"] == 1200.0 and sd["currency"] == "SAR" and sd["available"] is True


def test_parse_structured_price_meta_and_oos():
    html = '<meta property="product:price:amount" content="399"><meta property="product:price:currency" content="SAR">'
    assert agent.parse_structured_price(html)["price"] == 399.0
    oos = JSONLD.replace("InStock", "OutOfStock")
    assert agent.parse_structured_price(oos)["available"] is False


def test_is_part():
    assert agent.is_part("طقم فلاتر الجامبو 20 إنش", "فلتر جامبو 3 مراحل")
    assert not agent.is_part("فلتر جامبو 3 مراحل مع ساعة", "فلتر جامبو 3 مراحل")
    assert not agent.is_part("طقم شمعات 20 انش", "ابي طقم شمعات 20 انش")


def test_verify_overrides_price_and_filters():
    opts = [
        {"name": "فلتر جامبو 3 مراحل", "price_sar": 211.98, "url": "https://trendyol"},
        {"name": "طقم فلاتر الجامبو", "price_sar": 399, "url": "https://nqa"},
        {"name": "فلتر جامبو مرحلتين", "price_sar": 300, "url": "https://two"},
        {"name": "فلتر جامبو نافد", "price_sar": 350, "url": "https://oos"},
    ]
    fetched = {"https://trendyol": {"price": 1200.0, "currency": "SAR", "available": True},
               "https://oos": {"price": 350.0, "currency": "SAR", "available": False}}
    llm = lambda p, s="": json.dumps({"checks": [{"i": 0, "complete": True, "matches": True},
                                                  {"i": 1, "complete": True, "matches": False}]})
    out = agent.verify_options("فلتر جامبو 3 مراحل", opts, {}, llm=llm, fetch=lambda u: fetched.get(u, {}))
    assert [o["name"] for o in out] == ["فلتر جامبو 3 مراحل"]
    assert out[0]["price_sar"] == 1200.0 and out[0]["price_verified"]


def test_verify_converts_currency():
    out = agent.verify_options("x", [{"name": "a", "url": "u", "price_sar": 1}], {},
                               llm=lambda p, s="": '{"checks":[{"i":0,"complete":true,"matches":true}]}',
                               fetch=lambda u: {"price": 100.0, "currency": "USD"})
    assert out[0]["price_sar"] == 375.0 and "USD" in out[0]["price_note"]


def test_foreign_storefront_filter():
    r = agent.FOREIGN_STOREFRONT_RE
    assert r.search("https://www.noon.com/oman-ar/jumbo/p")
    assert r.search("https://www.noon.com/uae-en/x/p")
    assert not r.search("https://www.noon.com/saudi-ar/x/p")
    assert not r.search("https://www.amazon.sa/dp/B0")
    assert not r.search("https://www.trendyol.com/ar/naqaa/x-p-1")


def _state_with_report():
    return {"last_report": [{"name": "فلتر A", "url": "https://a", "price_sar": 400},
                            {"name": "فلتر B", "url": "https://b", "price_sar": 500}],
            "watches": []}


def test_watch_add_list_remove():
    tg, st = FakeTG([]), _state_with_report()
    fetch = lambda u: {"price": 500.0, "currency": "SAR", "available": True}
    assert agent.handle_command(tg, st, "راقب ٢", fetch)
    assert st["watches"][0]["url"] == "https://b" and "500" in tg.sent[-1]
    agent.handle_command(tg, st, "راقب 2", fetch)
    assert "من قبل" in tg.sent[-1] and len(st["watches"]) == 1
    agent.handle_command(tg, st, "المراقبة", fetch)
    assert "فلتر B" in tg.sent[-1]
    agent.handle_command(tg, st, "الغ 1", fetch)
    assert st["watches"] == []
    assert not agent.handle_command(tg, st, "فلتر جامبو 3 مراحل", fetch)


def test_watch_rejects_unreadable_page():
    tg, st = FakeTG([]), _state_with_report()
    agent.handle_command(tg, st, "راقب 1", lambda u: {})
    assert st["watches"] == [] and "ما أقدر أراقب" in tg.sent[-1]


def test_check_watches_price_drop_and_restock():
    tg = FakeTG([])
    old = (agent._now() - timedelta(hours=25)).isoformat()
    st = {"last_report": [], "watches": [
        {"name": "A", "url": "https://a", "price_sar": 500.0, "available": True, "last_checked": old, "fails": 0},
        {"name": "B", "url": "https://b", "price_sar": 300.0, "available": False, "last_checked": old, "fails": 0},
        {"name": "C", "url": "https://c", "price_sar": 100.0, "available": True,
         "last_checked": agent._now().isoformat(), "fails": 0},
    ]}
    data = {"https://a": {"price": 450.0, "currency": "SAR", "available": True},
            "https://b": {"price": 300.0, "currency": "SAR", "available": True}}
    n = agent.check_watches(tg, st, fetch=lambda u: data.get(u, {}))
    assert n == 2  # C فُحص قريب
    assert any("نزل السعر" in m and "450" in m for m in tg.sent)
    assert any("رجع متوفر" in m for m in tg.sent)
    assert st["watches"][0]["price_sar"] == 450.0


def test_run_stores_last_report_and_persists():
    tg = FakeTG([upd(2, "111", "1"), upd(1, "111", "فلتر")])
    st = {"last_report": [], "watches": []}
    agent.run(tg, research_fn=lambda t, **k: SAMPLE, state=st, fetch=lambda u: {})
    user = st["users"]["111"]
    assert [r["url"] for r in user["last_report"]] == ["https://a", "https://b"]
    assert agent.load_state()["users"]["111"]["last_report"] == user["last_report"]


# ---------------------------------------------------------------- المحادثة بالأرقام

def _chat(state=None):
    tg = FakeTG([])
    calls = []
    def rf(t, **k):
        calls.append((t, k.get("sources")))
        return SAMPLE
    st = state or {"last_report": [], "watches": []}
    say = lambda text, **extra: agent.handle_message(tg, st, {"text": text, **extra}, rf,
                                                     fetch=lambda u: {"price": 400.0, "currency": "SAR", "name": "فلتر جامبو"},
                                                     llm=lambda *a, **k: '{"request": "فلتر جامبو 3 مراحل"}')
    return tg, st, calls, say


def test_menu_flow_search_watch_research_edit():
    tg, st, calls, say = _chat()
    assert not say("هلا")
    assert agent.MENU in tg.sent[-1] and calls == []
    say("1")
    assert st["mode"] == "new"
    assert say("فلتر جامبو 3 مراحل")
    assert tg.sent[-1] == agent.MENU and st["last_request"] == "فلتر جامبو 3 مراحل"
    say("٢")  # راقب
    assert st["mode"] == "watch_pick" and "أرسل رقمه" in tg.sent[-1]
    say("2")
    assert st["mode"] == "" and st["watches"][0]["url"] == "https://b"
    assert say("3")  # أعد البحث
    assert calls[-1][0] == "فلتر جامبو 3 مراحل"
    say("4")
    assert st["mode"] == "edit"
    assert say("الميزانية 700")
    assert calls[-1][0] == "فلتر جامبو 3 مراحل، مع التعديل: الميزانية 700"


def test_menu_sources_toggle_applies_to_search():
    tg, st, calls, say = _chat()
    say("5")
    assert st["mode"] == "sources" and "✅ أمازون" in tg.sent[-1]
    say("6 8")  # حراج وإيباي
    assert "❌ حراج" in tg.sent[-1] and "حراج" not in st["sources"]
    say("0")
    assert st["mode"] == ""
    say("1")
    say("شاشة 27")
    assert "حراج" not in calls[-1][1] and "أمازون" in calls[-1][1]


def test_sources_cannot_disable_all():
    tg, st, calls, say = _chat()
    say("5")
    say(" ".join(str(i) for i in range(1, len(agent.SOURCE_NAMES) + 1)))
    assert "لازم يبقى" in tg.sent[-1]


def test_menu_unwatch_and_no_report_guards():
    tg, st, calls, say = _chat()
    say("2")
    assert "ما فيه تقرير" in tg.sent[-1]
    say("3")
    assert "ما فيه طلب" in tg.sent[-1]
    st["watches"] = [{"name": "X", "url": "u", "price_sar": 1.0}]
    say("6")
    assert st["mode"] == "unwatch_pick"
    say("1")
    assert st["watches"] == []


def test_link_and_photo_requests():
    tg, st, calls, say = _chat()
    assert say("https://shop.sa/p/123 تحت 500")
    assert "سعره في الرابط: 400" in "\n".join(tg.sent)
    tg2, st2, calls2, say2 = _chat()
    agent.handle_message(tg2, st2, {"photo": [{"file_id": "a"}, {"file_id": "b"}]},
                         lambda t, **k: calls2.append(t) or SAMPLE,
                         llm=lambda *a, **k: '{"request": "خلاط كهربائي"}')
    assert calls2 == ["خلاط كهربائي"]


def test_session_keeps_listening_then_stops(monkeypatch):
    monkeypatch.setattr(agent, "SESSION_IDLE", timedelta(minutes=10))
    batches = [[upd(1, "111", "1"), upd(3, "111", "فلتر")], [upd(2, "111", "3")], [], []]
    times = iter([0, 1, 2, 3, 4, 5, 30, 31, 40, 41])  # دقائق

    class TG(FakeTG):
        def get_updates(self, offset=None, wait=0):
            return batches.pop(0) if batches else []
    tg = TG([])
    base = agent._now()
    clock = lambda: base + timedelta(minutes=next(times))
    n = agent.run(tg, research_fn=lambda t, **k: SAMPLE, state={"last_report": [], "watches": []},
                  fetch=lambda u: {}, clock=clock)
    assert n == 2 and tg.acked == [1, 3, 2]


def test_unknown_number_shows_menu():
    tg, st, calls, say = _chat()
    assert not say("9")
    assert calls == [] and agent.MENU in tg.sent[-1]


# ---------------------------------------------------------------- الأعضاء

def _msg(uid, chat, text, first="أحمد"):
    return {"update_id": uid, "message": {"chat": {"id": int(chat), "type": "private"},
                                          "from": {"first_name": first}, "text": text}}


def test_join_accept_and_member_search_isolated():
    st = {"users": {}, "pending": [], "usage": {}}
    tg = FakeTG([_msg(1, "222", "مرحبا")])
    agent.run(tg, research_fn=lambda t, **k: SAMPLE, state=st, fetch=lambda u: {})
    assert st["pending"][0]["id"] == "222" and "222" not in st["users"]
    tg = FakeTG([_msg(2, "111", "قبول 1")])
    agent.run(tg, research_fn=lambda t, **k: SAMPLE, state=st, fetch=lambda u: {})
    assert "222" in st["users"] and st["pending"] == []
    assert any(c == "222" and "تم قبولك" in m for c, m in tg.sent_to)
    tg = FakeTG([_msg(4, "222", "1"), _msg(3, "222", "شاشة 27")])
    agent.run(tg, research_fn=lambda t, **k: SAMPLE, state=st, fetch=lambda u: {})
    assert st["users"]["222"]["last_request"] == "شاشة 27"
    assert st["users"]["111"].get("last_request") is None  # كل واحد مستقل
    assert all(c == "222" for c, m in tg.sent_to)


def test_member_quota_and_admin_unlimited(monkeypatch):
    monkeypatch.setattr(agent, "USER_MONTHLY_SEARCHES", 1)
    st = {"users": {"222": {"name": "أحمد"}}, "pending": [], "usage": {}}
    tg = FakeTG([_msg(11, "222", "1"), _msg(1, "222", "طلب1"), _msg(12, "222", "1"), _msg(2, "222", "طلب2"),
                 _msg(13, "111", "1"), _msg(3, "111", "طلب3"), _msg(14, "111", "1"), _msg(4, "111", "طلب4")])
    calls = []
    agent.run(tg, research_fn=lambda t, **k: calls.append(t) or SAMPLE, state=st, fetch=lambda u: {})
    assert calls == ["طلب1", "طلب3", "طلب4"]
    assert any(c == "222" and "خلصت حصتك" in m for c, m in tg.sent_to)
    assert st["usage"]["total"] == 3


def test_total_quota_blocks_everyone(monkeypatch):
    monkeypatch.setattr(agent, "MONTHLY_SEARCHES", 1)
    st = {"users": {}, "pending": [], "usage": {}}
    tg = FakeTG([_msg(11, "111", "1"), _msg(1, "111", "طلب1"), _msg(12, "111", "1"), _msg(2, "111", "طلب2")])
    calls = []
    agent.run(tg, research_fn=lambda t, **k: calls.append(t) or SAMPLE, state=st, fetch=lambda u: {})
    assert calls == ["طلب1"] and "خلصت حصة البحث المجانية" in tg.sent[-1]


def test_members_list_and_remove():
    st = {"users": {"111": {}, "222": {"name": "أحمد"}}, "pending": [], "usage": {}}
    tg = FakeTG([_msg(1, "111", "الأعضاء"), _msg(2, "111", "احذف عضو 1")])
    agent.run(tg, research_fn=lambda t, **k: SAMPLE, state=st, fetch=lambda u: {})
    assert "1 أحمد" in tg.sent[0] and "222" not in st["users"]


def test_legacy_state_migrates_to_admin():
    st = agent.normalize_state({"last_report": [{"name": "x"}], "watches": [1]}, "111")
    assert st["users"]["111"]["watches"] == [1] and "watches" not in st


def test_accept_without_number_when_single_pending():
    st = {"users": {}, "pending": [{"id": "222", "name": "sara"}], "usage": {}}
    tg = FakeTG([_msg(1, "111", "قبول")])
    agent.run(tg, research_fn=lambda t, **k: SAMPLE, state=st, fetch=lambda u: {})
    assert "222" in st["users"] and st["pending"] == []


def test_accept_without_number_asks_when_many():
    st = {"users": {}, "pending": [{"id": "2", "name": "a"}, {"id": "3", "name": "b"}], "usage": {}}
    tg = FakeTG([_msg(1, "111", "قبول")])
    calls = []
    agent.run(tg, research_fn=lambda t, **k: calls.append(t) or SAMPLE, state=st, fetch=lambda u: {})
    assert len(st["pending"]) == 2 and calls == [] and "حدد الرقم" in tg.sent[-1]


def test_state_is_encrypted_and_migrates(tmp_path):
    legacy = {"users": {"111": {"name": "المدير", "watches": [{"name": "سري"}]}}, "pending": [], "usage": {}}
    with open(agent.LEGACY_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(legacy, f, ensure_ascii=False)
    st = agent.load_state()
    assert st["users"]["111"]["watches"][0]["name"] == "سري"
    agent.save_state(st)
    raw = open(agent.STATE_FILE, "rb").read()
    assert "سري".encode() not in raw and b"111" not in raw  # مشفر
    import os
    assert not os.path.exists(agent.LEGACY_STATE_FILE)
    assert agent.load_state()["users"]["111"]["name"] == "المدير"


def test_wrong_key_starts_fresh(monkeypatch):
    agent.save_state({"users": {"1": {}}, "pending": [], "usage": {}})
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "other")
    assert agent.load_state()["users"] == {}


def test_forever_mode_keeps_listening_until_loop_ends(monkeypatch):
    monkeypatch.setenv("LOOP_MINUTES", "60")
    batches = [[], [upd(1, "111", "1")], [], [upd(2, "111", "طلب")], [], []]
    minutes = iter([0, 5, 10, 20, 31, 40, 50, 61, 62, 63, 64, 65])
    class TG(FakeTG):
        def get_updates(self, offset=None, wait=0):
            return batches.pop(0) if batches else []
    tg = TG([])
    base = agent._now()
    n = agent.run(tg, research_fn=lambda t, **k: SAMPLE, state={"users": {}, "pending": [], "usage": {}},
                  fetch=lambda u: {}, clock=lambda: base + timedelta(minutes=next(minutes)))
    assert n == 1 and tg.acked == [1, 2]  # ما وقف عند أول دفعة فاضية


def test_search_retries_once_on_network_error():
    tg, st, calls, say = _chat()
    n = {"i": 0}
    def flaky(t, **k):
        n["i"] += 1
        if n["i"] == 1:
            raise agent.requests.ConnectionError("busy")
        return SAMPLE
    st["mode"] = "new"
    assert agent.handle_message(tg, st, {"text": "فلتر"}, flaky)
    assert n["i"] == 2 and any("أعيد المحاولة" in m for m in tg.sent)


def test_model_rank_prefers_new_lite_then_flash():
    names = ["gemini-2.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite-preview",
             "gemini-2.5-flash-lite", "gemini-3.8-flash", "gemini-3.1-flash-lite"]
    assert sorted(names, key=agent._model_rank) == [
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite",
        "gemini-3.1-flash-lite-preview", "gemini-3.8-flash", "gemini-2.5-flash"]


def test_price_in_text():
    assert agent.price_in_text(496, "السعر ٤٩٦ ر.س شامل")
    assert agent.price_in_text(1299, "SAR 1,299.00")
    assert not agent.price_in_text(85, "سعر غير مذكور 850 ريال")
    assert not agent.price_in_text(None, "85")


def test_verify_drops_unverifiable_estimated_price():
    opts = [{"name": "قناة U", "price_sar": 85, "url": "https://a"},
            {"name": "قناة U ستانلس", "price_sar": 145.95, "url": "https://b"}]
    pages = {"https://a": "Strut channel options", "https://b": "UPE channel SAR 145.95"}
    out = agent.verify_options("قناة U", opts, pages,
                               llm=lambda p, s="": '{"checks":[{"i":0,"complete":true,"matches":true}]}',
                               fetch=lambda u: {})
    assert [o["url"] for o in out] == ["https://b"]


def test_parse_result_handles_fenced_json_inside_tags():
    r = agent.parse_result('<json>```json\n{"options":[{"name":"x"}]}\n```</json>')
    assert r["options"][0]["name"] == "x"
    r = agent.parse_result('Here you go: {"checks":[{"i":0}]} thanks')
    assert r["checks"][0]["i"] == 0


def test_gemma_ranked_after_gemini():
    names = ["gemma-4-31b-it", "gemini-3.5-flash-lite", "gemma-4-26b-it", "gemini-3.6-flash"]
    assert sorted(names, key=agent._model_rank) == ["gemini-3.5-flash-lite", "gemini-3.6-flash",
                                                    "gemma-4-31b-it", "gemma-4-26b-it"]


def test_direct_structured_candidates_skip_gemini_extraction():
    calls = []
    def llm(prompt, system=""):
        calls.append(system)
        return json.dumps({"ar": "x", "en": "x"}) if "عبارتي" in prompt else '{"checks": []}'
    hits = lambda q, d=None: [{"title": f"p{i}", "url": f"https://shop{i}.sa/p", "content": ""} for i in range(9)]
    r = agent.research("x", llm=llm, search=hits, extract=lambda u: {},
                       fetch=lambda u: {"price": 50.0, "currency": "SAR", "available": True, "name": "منتج"})
    assert len(r["options"]) >= 7 and not any(calls)  # ما احتجنا طلب Gemini الكبير


def test_partial_results_when_gemini_busy():
    def llm(prompt, system=""):
        if system:
            raise agent.requests.HTTPError("503")
        return json.dumps({"ar": "x", "en": "x"}) if "عبارتي" in prompt else '{"checks": []}'
    hits = lambda q, d=None: [{"title": "p", "url": "https://one.sa/p", "content": ""},
                              {"title": "q", "url": "https://two.com/q", "content": ""}]
    r = agent.research("x", llm=llm, search=hits, extract=lambda u: {},
                       fetch=lambda u: {"price": 50.0, "currency": "SAR"} if "one" in u else {})
    assert [o["url"] for o in r["options"]] == ["https://one.sa/p"] and "مزدحمة" in r["note"]
    assert "مزدحمة" in agent.format_report("x", r)


def test_non_product_urls_filtered():
    f = agent.is_product_url
    assert not f("https://haraj.com.sa/search/%D8%B3%D9%85")
    assert f("https://haraj.com.sa/11128963338/jumbo")
    assert not f("https://sa.pricena.com/ar/airpods-pro-2")
    assert not f("https://www.alibaba.com/showroom/stainless-steel-u-channel.html")
    assert not f("https://www.amazon.sa/s?k=airpods")
    assert f("https://www.amazon.sa/dp/B0CHWRXH8B")
    assert f("https://salla.sa/fas.sa/airpods-pro-2/p12345")


def test_verify_rejects_fakes_and_clears_llm_price_note():
    opts = [{"name": "AirPods Pro 2", "price_sar": 269, "url": "https://x.sa/p1", "price_note": "السعر غير مذكور"},
            {"name": "AirPods Pro 2 اصلية", "price_sar": 899, "url": "https://y.sa/p2", "price_note": "غير مذكور"}]
    llm = lambda p, s="": json.dumps({"checks": [
        {"i": 0, "complete": True, "matches": True, "genuine": False},
        {"i": 1, "complete": True, "matches": True, "genuine": True, "opinion": "سعر مناسب"}]})
    out = agent.verify_options("ايربودز برو 2", opts, {}, llm=llm,
                               fetch=lambda u: {"price": 269.0 if "x" in u else 899.0, "currency": "SAR"})
    assert [o["url"] for o in out] == ["https://y.sa/p2"]
    assert out[0]["price_note"] == "" and out[0]["opinion"] == "سعر مناسب"


def test_knockoff_and_duplicates():
    assert agent.is_knockoff("ANC OEM ODM Earphone TWS", "سماعة ابل ايربودز برو 2")
    assert not agent.is_knockoff("Apple AirPods Pro 2", "سماعة ابل ايربودز برو 2")
    r = {"options": [
        {"name": "Apple AirPods Pro 2", "price_sar": 569, "platform": "أمازون", "url": "u1"},
        {"name": "Apple AirPods Pro 2 Wireless Earbuds", "price_sar": 569, "platform": "أمازون", "url": "u2"},
        {"name": "Apple AirPods Pro 2", "price_sar": 799, "platform": "نون", "url": "u3"}]}
    assert [o["url"] for o in agent.display_options(r)] == ["u1", "u3"]


def test_price_found_in_opened_page_counts_as_verified():
    opts = [{"name": "AirPods Pro 2", "price_sar": 569, "url": "https://www.amazon.sa/dp/X"}]
    out = agent.verify_options("ايربودز برو 2", opts, {}, llm=lambda p, s="": '{"checks":[]}',
                               fetch=lambda u: {}, page_full={"https://www.amazon.sa/dp/X": "AirPods Pro 2 SAR 569.00 Add to cart"})
    assert out and out[0]["price_verified"]


class _Resp:
    def __init__(self, code, data=None, text=""):
        self.status_code, self._data, self.text, self.url = code, data or {}, text, "https://x/y"
    def json(self):
        return self._data
    def raise_for_status(self):
        if self.status_code >= 400:
            raise agent.requests.HTTPError(str(self.status_code), response=self)


def test_gemini_busy_switches_to_groq(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k"); monkeypatch.setenv("GROQ_API_KEY", "g")
    monkeypatch.setattr(agent, "_MODELS_CACHE", ["gemini-a", "gemini-b"]); monkeypatch.setattr(agent, "_BUSY", {})
    monkeypatch.setattr(agent, "_DEAD_MODELS", set()); monkeypatch.setattr(agent, "_GROQ_MODELS", ["gpt-oss-120b"])
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    posts = []
    def post(url, headers=None, json=None, timeout=None):
        posts.append(url)
        if "groq" in url:
            return _Resp(200, {"choices": [{"message": {"content": '{"ok": 1}'}}]})
        return _Resp(503, text="busy")
    monkeypatch.setattr(agent.requests, "post", post)
    assert agent.gemini("hi") == '{"ok": 1}'
    assert any("groq" in p for p in posts) and sum("gemini-b" in p for p in posts) == 0


CHANNEL_HTML = """<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message" data-post="shopper_ar1/900">
<div class="tgme_widget_message_text js-message_text" dir="auto">سماعة هواوي FreeBuds Pro 5 بالغاء ضوضاء<br/>استخدم لها كود MGDE115 وتصير ب 666 ريال وشحن من السعودية<br/><a href="https://www.aliexpress.com/item/1005011707420516.html">https://www.aliexpress.com/item/1005011707420516.html</a></div>
<time datetime="DATE" class="time">22:10</time></div></div>
<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message" data-post="shopper_ar1/100">
<div class="tgme_widget_message_text js-message_text">عرض قديم كود ABCD1 وتصير ب 99 ريال <a href="https://x.com/a">x</a></div>
<time datetime="2024-01-01T10:00:00+00:00"></time></div></div>"""


def test_channel_candidates_parse_price_codes_and_skip_old():
    recent = (agent._now() - timedelta(days=10)).isoformat()
    page = CHANNEL_HTML.replace("DATE", recent)
    get = lambda url: _Resp(200, text=page)
    out = agent.channel_candidates("shopper_ar1", {"ar": "سماعة هواوي فري بودز", "en": "Huawei FreeBuds Pro 5"}, get=get)
    assert len(out) == 1
    o = out[0]
    assert o["price_sar"] == 666 and o["coupon"] == "MGDE115" and o["post"] == "https://t.me/shopper_ar1/900"
    assert o["url"].startswith("https://www.aliexpress.com/") and o["location"] == "شحن من السعودية"


def test_channel_is_a_toggleable_source():
    assert "قناة shopper_ar1" in agent.SOURCE_NAMES


# ---------------------------------------------------------------- أمان

def test_llm_urls_outside_search_results_are_dropped():
    sample = {"options": [{"name": "فلتر مزيف", "price_sar": 10, "url": "https://evil.example/phish", "platform": "x"}]}

    def fake_llm(prompt, system=""):
        return json.dumps({"ar": "فلتر", "en": "filter"}) if not system else json.dumps(sample, ensure_ascii=False)

    result = agent.research("فلتر", llm=fake_llm, search=lambda q, d=None: [{"title": "t", "url": "https://ok.example/p", "content": "10 ريال"}],
                            extract=lambda urls: {}, fetch=lambda u: {})
    assert all(o["url"] != "https://evil.example/phish" for o in result["options"])


def test_is_public_url_blocks_internal_targets():
    for bad in ("http://169.254.169.254/latest/meta-data", "http://127.0.0.1:8080/", "http://10.0.0.5/",
                "http://[::1]/", "file:///etc/passwd", "ftp://8.8.8.8/", "http:///x", "javascript:alert(1)"):
        assert not agent.is_public_url(bad), bad
    assert agent.is_public_url("https://8.8.8.8/")


def test_fetch_structured_refuses_internal_urls(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not connect")
    monkeypatch.setattr(agent.requests, "get", boom)
    assert agent.fetch_structured("http://169.254.169.254/latest/meta-data") == {}


def test_safe_get_revalidates_redirect_hops(monkeypatch):
    class R:
        status_code, headers, encoding = 302, {"Location": "http://127.0.0.1/admin"}, "utf-8"
        def iter_content(self, n): return iter(())
        def close(self): pass
    monkeypatch.setattr(agent, "is_public_url", lambda u: not u.startswith("http://127."))
    monkeypatch.setattr(agent.requests, "get", lambda *a, **k: R())
    assert agent.safe_get("https://shop.example/p") is None


def test_pending_requests_are_capped():
    st = {"users": {}, "pending": [{"id": str(i), "name": "x"} for i in range(agent.MAX_PENDING)], "usage": {}}
    sent = []
    class T:
        chat_id = "111"
        def send(self, text, chat_id=None, buttons=None): sent.append(text)
    agent.handle_stranger(T(), st, {"chat": {"id": 999}, "from": {"first_name": "z"}})
    assert len(st["pending"]) == agent.MAX_PENDING and sent == []
    st["pending"].clear()
    agent.handle_stranger(T(), st, {"chat": {"id": 998}, "from": {"first_name": "bot", "is_bot": True}})
    assert st["pending"] == []


def test_state_key_migration_and_backup(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.delenv("STATE_KEY", raising=False)
    agent.save_state({"users": {"1": {"name": "أحمد"}}, "pending": [], "usage": {}})
    monkeypatch.setenv("STATE_KEY", "dedicated")  # الحالة القديمة بمفتاح التوكن تنفك، وتتشفر بالجديد
    st = agent.load_state()
    assert st["users"]["1"]["name"] == "أحمد" and not agent.STATE_LOAD_FAILED
    agent.save_state(st)
    monkeypatch.delenv("STATE_KEY"); monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "other")
    assert agent.load_state()["users"] == {} and agent.STATE_LOAD_FAILED
    import os
    assert os.path.exists(agent.STATE_FILE + ".bak")


def test_free_text_asks_confirmation_before_spending_quota():
    tg, st, calls, say = _chat()
    assert not say("فلتر جامبو 3 مراحل 20 انش")
    assert st["mode"] == "confirm" and calls == [] and "1 نعم" in tg.sent[-1]
    assert say("1")
    assert st["last_request"] == "فلتر جامبو 3 مراحل 20 انش" and len(calls) == 1
    tg.sent.clear()
    assert not say("هلا") and agent.MENU in tg.sent[-1]  # كلمة وحدة = القائمة


def test_open_access_auto_joins_and_protects_admin_quota(monkeypatch):
    monkeypatch.setattr(agent, "OPEN_ACCESS", True)
    st = {"users": {}, "pending": [], "usage": {}}
    sent = []
    class T:
        chat_id = "111"
        def send(self, text, chat_id=None, buttons=None): sent.append((chat_id, text))
    assert agent.handle_stranger(T(), st, {"chat": {"id": 222}, "from": {"first_name": "س"}}) is True
    assert "222" in st["users"] and st["pending"] == [] and sent[0][0] == "222"
    # البوتات تنتجاهل
    assert agent.handle_stranger(T(), st, {"chat": {"id": 223}, "from": {"first_name": "b", "is_bot": True}}) is False
    assert "223" not in st["users"]
    # سقف الأعضاء
    monkeypatch.setattr(agent, "OPEN_MAX_USERS", 1)
    assert agent.handle_stranger(T(), st, {"chat": {"id": 224}, "from": {"first_name": "ز"}}) is False
    assert "224" not in st["users"]
    # الغريب ما يستهلك البحوث المحجوزة للمدير
    monkeypatch.setattr(agent, "MONTHLY_SEARCHES", 20)
    monkeypatch.setattr(agent, "ADMIN_RESERVE", 5)
    monkeypatch.setattr(agent, "USER_MONTHLY_SEARCHES", 99)
    u = agent.ChatTG(T(), st, "222", False)
    st["usage"] = {"month": agent._now().strftime("%Y-%m"), "total": 15, "by_user": {}}
    assert u.quota_error() is not None
    assert agent.ChatTG(T(), st, "111", True).quota_error() is None


def test_chunks_run_in_parallel_waves_and_keep_order(monkeypatch):
    import time as _t
    monkeypatch.setattr(agent, "CHUNK", 1)
    monkeypatch.setattr(agent, "PARALLEL_CHUNKS", 3)
    monkeypatch.setattr(agent, "MAX_OPTIONS", 99)
    seen = []

    def llm(prompt, system=""):
        if not system:
            if "جاهز" in prompt:
                return json.dumps({"options": []})
            return json.dumps({"ar": "فلتر", "en": "filter"})
        _t.sleep(0.3)
        url = re.search(r'"url": "(https://u\d)"', prompt).group(1)
        seen.append(url)
        return json.dumps({"options": [{"name": "فلتر كامل", "price_sar": 100, "url": url}]}, ensure_ascii=False)

    def search(q, domains=None):
        return [{"title": "t", "url": f"https://u{i}", "content": "x"} for i in range(6)] if domains is None else []

    t0 = _t.time()
    r = agent.research("فلتر", llm=llm, search=search, extract=lambda u: {}, fetch=lambda u: {})
    elapsed = _t.time() - t0
    assert len(seen) == 6
    assert elapsed < 1.2  # تسلسلي = 6×0.3=1.8ث على الأقل؛ بالتوازي موجتين ≈ 0.6ث


def test_final_review_drops_llm_flagged_and_price_outliers():
    opts = [{"name": f"p{i}", "platform": "x", "price_sar": pr, "url": f"https://x/{i}"}
            for i, pr in enumerate([20, 400, 420, 450, 500])]
    # 20 ريال أقل من 30% من الوسيط: يسقط بالقاعدة الحسابية حتى لو النموذج وافق عليه
    out = agent.final_review("طلب", opts, llm=lambda p, s="": '{"checks": [{"i": 4, "keep": false, "reason": "تكرار"}]}')
    assert [o["name"] for o in out] == ["p1", "p2", "p3"]


def test_final_review_fails_open_and_never_empties():
    opts = [{"name": "a", "price_sar": 100}, {"name": "b", "price_sar": 120}]
    def boom(p, s=""):
        raise RuntimeError("x")
    assert agent.final_review("طلب", opts, llm=boom) == opts
    assert agent.final_review("طلب", opts, llm=lambda p, s="": '{"checks": [{"i": 0, "keep": false}, {"i": 1, "keep": false}]}') == opts
    assert agent.final_review("طلب", opts[:1], llm=boom) == opts[:1]


def test_product_terms_understands_category_brand_alt():
    raw = json.dumps({"ar": "مكيف سبليت", "en": "split ac", "category": "Appliances", "brand": "LG",
                      "model": "S4-Q18", "alt_ar": ["مكيف جداري", "", 5, "سبليت", "ثالث"]}, ensure_ascii=False)
    t = agent.product_terms("مكيف", llm=lambda p, s="": raw)
    assert t["category"] == "appliances" and t["brand"] == "LG" and t["model"] == "S4-Q18"
    assert t["alt_ar"] == ["مكيف جداري", "سبليت"]
    bad = agent.product_terms("x", llm=lambda p, s="": '{"ar":"a","en":"b","category":"weird"}')
    assert "category" not in bad  # تصنيف خارج القائمة يتجاهل


def test_plan_adds_specialty_sources_model_and_alt_queries():
    t = {"ar": "مكيف", "en": "ac", "category": "appliances", "brand": "LG", "model": "S4", "alt_ar": ["سبليت"]}
    plan = agent.plan_queries("x", terms=t)
    names = [n for n, _, _ in plan]
    assert "إكسترا" in names and "جرير" in names and "كارفور" in names
    assert any("LG S4" in q for _, q, _ in plan) and any(q.startswith("سبليت") for _, q, _ in plan)
    assert len(plan) <= agent.MAX_QUERIES
    # بدون تصنيف: الخطة الأساسية فقط (16)
    assert len(agent.plan_queries("x", terms={"ar": "a", "en": "b"})) == 16
    # المصادر المتخصصة تنحسب سعودية، وسقف الاستعلامات يتحترم
    assert agent.SPECIALTY_NAMES <= agent.SAUDI_SOURCES
    assert len(agent.plan_queries("x", terms=t)) <= 28


def test_plan_respects_cap_and_enabled(monkeypatch):
    monkeypatch.setattr(agent, "MAX_QUERIES", 10)
    t = {"ar": "a", "en": "b", "category": "electronics"}
    assert len(agent.plan_queries("x", terms=t)) == 10
    only = agent.plan_queries("x", enabled=["نون"], terms={"ar": "a", "en": "b"})
    assert {n for n, _, _ in only} == {"نون"}


def test_has_budget_detection():
    for t in ["فلتر مياه ٣ مراحل", "سماعة سوني WH-1000XM5", "مكيف سبليت 18 ألف btu", "جوال ايفون 15 برو 256"]:
        assert not agent.has_budget(t), t
    for t in ["فلتر ميزانيتي 700", "جوال بحدود 2000", "لابتوب أقل من ٣٠٠٠", "سماعة 500 ريال", "كرسي تحت 400"]:
        assert agent.has_budget(t), t


def test_report_hides_over_budget_note_when_no_budget_and_lines_are_separate():
    o = {"name": "A", "price_sar": 500, "price_note": "فوق الميزانية", "vat": "شامل", "shipping": "مجاني",
         "import_fees": "لا يوجد", "platform": "نون", "url": "https://noon.com/a"}
    rep = agent.format_report("فلتر مياه", {"options": [o]})
    assert "ميزانية" not in rep
    lines = rep.split("\n")
    assert "💰 السعر: 500 ريال" in lines[3] or any(l.startswith("💰 السعر: 500 ريال") for l in lines)
    i = next(i for i, l in enumerate(lines) if l.startswith("💰"))
    assert any(l.startswith("🧾 الضريبة: شامل") for l in lines[i:i + 4])
    assert any(l.startswith("🚚 الشحن: مجاني") for l in lines[i:i + 5])
    # لو حدد ميزانية، الملاحظة تبقى
    assert "فوق الميزانية" in agent.format_report("فلتر بحدود 300", {"options": [o]})


def test_code_updated_compares_loaded_file_hash(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert agent.code_updated() is False
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    import subprocess
    class R:
        def __init__(self, out="", rc=0): self.stdout, self.returncode = out, rc
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: R(agent._LOADED_SHA) if "rev-parse" in cmd else R())
    assert agent.code_updated() is False  # نفس النسخة
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: R("a" * 40) if "rev-parse" in cmd else R())
    assert agent.code_updated() is True   # نسخة جديدة على main
    def boom(cmd, **k): raise OSError("x")
    monkeypatch.setattr(subprocess, "run", boom)
    assert agent.code_updated() is False


OFFER_SEARCH = lambda q, d=None: [
    {"title": "كود خصم أمازون", "url": "https://coupons.example/amazon",
     "content": "استخدم الكود SAVE15 للحصول على خصم 15% على أمازون السعودية. وعرض خاص لبطاقات مدى خصم 10% حتى 2099-12-31"},
]


def test_validate_offers_rejects_fabricated_codes_cards_and_expired():
    texts = {"أمازون": {"text": "الكود SAVE15 خصم 15%. عرض بطاقات مدى خصم 10%", "urls": {"https://c/x"}}}
    raw = [
        {"platform": "أمازون", "code": "SAVE15", "discount": "خصم 15%", "source": "https://c/x"},
        {"platform": "أمازون", "code": "FAKE99", "discount": "خصم 50%"},                       # كود مو بالنص
        {"platform": "أمازون", "code": "", "card": "مدى", "discount": "خصم 10%", "expires": "2099-12-31"},
        {"platform": "أمازون", "code": "", "card": "فيزا", "discount": "خصم 20%"},               # فيزا مو بالنص
        {"platform": "أمازون", "code": "SAVE15", "expires": "2020-01-01"},                        # منتهي
        {"platform": "نون", "code": "SAVE15"},                                                    # منصة غير مطلوبة
        {"platform": "أمازون", "code": "bad code!", "discount": "x"},                              # شكل كود غلط
    ]
    out = agent.validate_offers(raw, texts, "2026-12-01")["أمازون"]
    assert [(o["code"], o["card"]) for o in out] == [("SAVE15", ""), ("", "مدى")]
    assert out[0]["source"] == "https://c/x" and out[1]["source"] == ""


def test_find_offers_caches_and_fails_open():
    calls = {"search": 0, "llm": 0}
    def search(q, d=None):
        calls["search"] += 1
        return OFFER_SEARCH(q, d)
    def llm(p, s=""):
        calls["llm"] += 1
        return json.dumps({"offers": [
            {"platform": "أمازون", "code": "SAVE15", "discount": "خصم 15%", "source": "https://coupons.example/amazon"},
            {"platform": "أمازون", "code": "", "card": "مدى", "discount": "خصم 10%", "expires": "2099-12-31"}]}, ensure_ascii=False)
    r = agent.find_offers(["أمازون", "حراج", "أمازون"], llm=llm, search=search, today="2026-12-01")
    assert list(r) == ["أمازون"] and len(r["أمازون"]) == 2 and calls == {"search": 1, "llm": 1}
    agent.find_offers(["أمازون"], llm=llm, search=search, today="2026-12-01")
    assert calls == {"search": 1, "llm": 1}  # من التخزين
    agent._OFFERS_CACHE.clear()
    def bad(p, s=""):
        raise RuntimeError("x")
    assert agent.find_offers(["أمازون"], llm=bad, search=search) == {}
    assert not agent._OFFERS_CACHE  # الفشل ما يتخزن


def test_report_shows_offers_only_for_shown_platforms():
    o = {"name": "A", "price_sar": 100, "platform": "أمازون", "url": "https://amazon.sa/a"}
    offers = {"أمازون": [{"code": "SAVE15", "card": "", "discount": "خصم 15%", "conditions": "حد أدنى 200 ريال", "expires": "2099-12-31", "source": ""},
                         {"code": "", "card": "مدى", "discount": "خصم 10%", "conditions": "", "expires": "", "source": ""}],
              "نون": [{"code": "NOON1", "card": "", "discount": "", "conditions": "", "expires": "", "source": ""}]}
    rep = agent.format_report("فلتر", {"options": [o], "offers": offers})
    assert "🎟 أكواد الخصم وعروض البطاقات" in rep and "الكود: SAVE15 - خصم 15%" in rep
    assert "💳 مدى - خصم 10%" in rep and "ينتهي 2099-12-31" in rep and "غير معروف" not in rep
    assert "NOON1" not in rep and "تأكد من الكود" in rep
    assert "أكواد الخصم" not in agent.format_report("فلتر", {"options": [o]})


def test_looks_used_and_condition_fix():
    assert agent.looks_used("(مُستخدم - جيد جداً)") and agent.looks_used("Refurbished") and agent.looks_used("مستعمل")
    assert not agent.looks_used("غير مستعمل") and not agent.looks_used("سماعة جديدة")
    html = '<script type="application/ld+json">{"@type":"Product","name":"X","offers":{"price":"100","priceCurrency":"SAR","itemCondition":"https://schema.org/UsedCondition"}}</script>'
    assert agent.parse_structured_price(html)["used"] is True


def test_other_country_storefronts_filtered():
    R = agent.FOREIGN_STOREFRONT_RE
    assert R.search("https://www.extra.com/ar-om/mobiles/p/1") and R.search("https://www.extra.com/en-ae/x")
    assert not R.search("https://www.extra.com/ar-sa/x") and not R.search("https://www.jarir.com/sa-en/x")
    assert R.search("https://www.jarir.com/qa-en/x")


def test_saudi_source_with_foreign_currency_dropped():
    def llm(p, s=""):
        return json.dumps({"ar": "سماعة", "en": "headphones"}) if "عبارتي" in p else '{"checks": []}'
    search = lambda q, d=None: [{"title": "t", "url": "https://x.sa/a", "content": ""}] if d and "jarir.com" in d else []
    r = agent.research("سماعة", llm=llm, search=search, extract=lambda u: {},
                       fetch=lambda u: {"price": 150.0, "currency": "OMR"})
    assert r["options"] == []


def test_two_word_text_asks_confirmation_but_greeting_does_not():
    assert agent.GREETING_RE.match("السلام عليكم") and not agent.GREETING_RE.match("سماعة سوني")
    tg = FakeTG([upd(1, "111", "سماعة سوني"), upd(2, "111", "السلام عليكم")])
    agent.run(tg, research_fn=lambda t, **k: SAMPLE)
    texts = [m for c, m in tg.sent_to if c == "111"]
    assert any("أبحث لك عن" in m and "سماعة سوني" in m for m in texts)
    assert any(m.startswith("هلا 👋") for m in texts)


def test_offers_status_reported_in_report():
    o = {"name": "A", "price_sar": 100, "platform": "أمازون", "url": "https://amazon.sa/a"}
    assert "ما لقيت أكواد" in agent.format_report("فلتر", {"options": [o], "offers": {}, "offers_status": "empty"})
    assert "تعذر البحث عن الأكواد" in agent.format_report("فلتر", {"options": [o], "offers": {}, "offers_status": "error"})
    assert "أكواد" not in agent.format_report("فلتر", {"options": [o]})
    info = {}
    agent.find_offers(["أمازون"], llm=lambda p, s="": (_ for _ in ()).throw(RuntimeError("x")), search=OFFER_SEARCH, info=info)
    assert info["status"] == "error"
    info = {}
    agent.find_offers(["نون"], llm=lambda p, s="": '{"offers": []}', search=OFFER_SEARCH, info=info)
    assert info["status"] == "empty"


def test_used_items_excluded_new_only():
    used = {"name": "U", "price_sar": 600, "condition": "مستعمل", "platform": "أمازون", "url": "https://a/u"}
    used2 = {"name": "سماعة (مُستخدم - جيد جداً)", "price_sar": 610, "condition": "جديد", "platform": "أمازون", "url": "https://a/u2"}
    new = {"name": "N", "price_sar": 700, "condition": "جديد", "platform": "نون", "url": "https://n/n"}
    shown = agent.display_options({"options": [used, used2, new]})
    assert [o["name"] for o in shown] == ["N"]
    rep = agent.format_report("سماعة سوني", {"options": [used, used2, new]})
    assert "U" not in rep.split("\n")[3] and "مستعمل" not in rep and "🏆" not in rep  # خيار واحد بدون شارة


# ---------------------------------------------------------------- الإصدار 2.1: ست مزايا

class BtnTG(FakeTG):
    """يسجل الأزرار مع كل رسالة، والتنبيهات الصغيرة."""
    def __init__(self, updates=(), chat_id="111"):
        super().__init__(list(updates), chat_id)
        self.log, self.answers = [], []

    def send(self, text, chat_id=None, buttons=None):
        super().send(text, chat_id)
        self.log.append((text, buttons or []))

    def answer(self, cid, text=""):
        self.answers.append((cid, text))

    def data(self, label):
        """بيانات آخر زر ظهر بهذا الاسم."""
        for _, rows in reversed(self.log):
            for row in rows:
                for lab, d in row:
                    if label in lab:
                        return d
        raise AssertionError(f"no button {label}")


REPORT = {"options": [
    {"name": "قهوة 250 جم", "price_sar": 50, "url": "https://a.sa/1"},
    {"name": "قهوة 1 كجم", "price_sar": 120, "url": "https://b.sa/2"},
    {"name": "قهوة 500 جم", "price_sar": 80, "url": "https://c.sa/3"}], "category": "grocery"}


def _btn_chat(prices=None):
    prices = prices if prices is not None else {"https://a.sa/1": 50, "https://b.sa/2": 120, "https://c.sa/3": 80}
    tg, st, calls = BtnTG(), {"last_report": [], "watches": []}, []
    research = lambda t, **k: calls.append(t) or REPORT
    fetch = lambda u: {"price": float(prices[u]), "currency": "SAR", "available": True} if prices.get(u) else {}

    def say(text):
        return agent.handle_message(tg, st, {"text": text}, research, fetch)

    def press(data):
        return agent.handle_button(tg, st, {"id": "q", "data": data}, tg.answer, research, fetch)
    return tg, st, calls, say, press, fetch, prices


def test_buttons_full_flow_and_payload_size():
    tg, st, calls, say, press, *_ = _btn_chat()
    say("قهوة مختصة محمصة")
    assert press(tg.data("نعم ابحث")) and calls == ["قهوة مختصة محمصة"]
    assert press(tg.data("نعم ابحث")) is False and len(calls) == 1  # ضغطة ثانية ما تصرف بحث
    assert "انتهى" in tg.answers[-1][1]
    press(tg.data("راقب 2"))
    assert st["watches"][0]["url"] == "https://c.sa/3"  # الترتيب بالسعر
    press(tg.data("قائمة المراقبة"))
    assert st["mode"] == "unwatch_pick"
    press(tg.data("سجل 1"))
    assert "سجل السعر" in tg.sent[-1]
    for _, rows in tg.log:
        assert sum(len(r) for r in rows) <= 100
        assert all(len(d.encode()) <= 64 for r in rows for _, d in r)


def test_redo_button_spends_quota_once():
    tg, st, calls, say, press, *_ = _btn_chat()
    say("1"); say("قهوة")
    old = tg.data("أعد البحث")
    assert press(old) and len(calls) == 2
    assert press(old) is False and len(calls) == 2  # نفس الزر ضغطة مكررة
    assert "قديم" in tg.answers[-1][1]


def test_stale_buttons_never_hit_another_item():
    tg, st, calls, say, press, *_ = _btn_chat()
    say("1"); say("قهوة")
    say("راقب 1"); say("راقب 2"); say("المراقبة")
    first = tg.data("الغ 1")
    press(first)
    assert [w["url"] for w in st["watches"]] == ["https://c.sa/3"]
    press(first)  # نفس الزر مرة ثانية: ما يحذف المنتج اللي صار رقم 1
    assert len(st["watches"]) == 1 and "مو تحت المراقبة" in tg.answers[-1][1]
    w3 = tg.data("راقب 3")
    st["last_report"] = [{"name": "ثاني", "url": "https://z", "price_sar": 1}]
    press(w3)
    assert len(st["watches"]) == 1 and "قديم" in tg.answers[-1][1]
    assert press("junk") is False and press("") is False and press("m:3") is False


def test_run_routes_callbacks_and_ignores_non_members():
    def cb(uid, chat, data):
        return {"update_id": uid, "callback_query": {"id": str(uid), "data": data, "from": {"id": int(chat)},
                "message": {"chat": {"id": int(chat), "type": "private"}}}}
    st = {"users": {}, "pending": [], "usage": {}}
    tg = BtnTG([cb(1, "111", "m:7"), cb(2, "999", "m:1")])
    agent.run(tg, research_fn=lambda t, **k: SAMPLE, state=st, fetch=lambda u: {})
    assert tg.acked == [1, 2] and "999" not in st["users"] and st["pending"] == []
    assert any("تنبيه العروض" in m for c, m in tg.sent_to if c == "111")
    assert not [m for c, m in tg.sent_to if c == "999"] and "/start" in tg.answers[-1][1]


def test_telegram_payload_has_keyboard_on_last_chunk_only(monkeypatch):
    sent = []
    t = agent.Telegram("x", "1")
    monkeypatch.setattr(t, "call", lambda m, **p: sent.append((m, p)) or {})
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    t.send("\n".join(["س" * 100] * 60), buttons=[[("زر", "m:1")]])
    assert len(sent) == 2 and "reply_markup" not in sent[0][1]
    assert sent[1][1]["reply_markup"] == {"inline_keyboard": [[{"text": "زر", "callback_data": "m:1"}]]}


def _age(st, hours=25):
    for w in st["watches"]:
        w["last_checked"] = (agent._now() - timedelta(hours=hours)).isoformat()


def test_target_price_only_alerts_at_target():
    tg, st, calls, say, press, fetch, prices = _btn_chat()
    say("1"); say("قهوة")
    say("راقب ٣ تحت ١٠٠ ريال")
    assert st["watches"][0]["target"] == 100
    tg.sent.clear()
    prices["https://b.sa/2"] = 110; _age(st); agent.check_watches(tg, st, fetch)
    assert tg.sent == []  # نزل بس ما وصل الهدف
    prices["https://b.sa/2"] = 99; _age(st); agent.check_watches(tg, st, fetch)
    assert len(tg.sent) == 1 and "🎯 وصل سعرك المستهدف (100" in tg.sent[0] and "🏅" in tg.sent[0]
    _age(st); agent.check_watches(tg, st, fetch)
    assert len(tg.sent) == 1  # ما يتكرر


def test_target_via_button_edit_and_remove():
    tg, st, calls, say, press, *_ = _btn_chat()
    say("1"); say("قهوة"); press(tg.data("راقب 2"))
    press(tg.data("حدد سعر مستهدف"))
    assert st["mode"] == "target_pick"
    say("abc"); assert "target" not in st["watches"][0]
    press("t:" + agent.watch_id(st["watches"][0])); say("5")  # رقم صغير ما ينفهم كخيار من القائمة
    assert st["watches"][0]["target"] == 5 and st["mode"] == ""
    say("هدف 1 500"); assert "أصلاً" in tg.sent[-1] and st["watches"][0]["target"] == 5
    press("t:" + agent.watch_id(st["watches"][0])); say("بدون")
    assert "target" not in st["watches"][0]
    press("t:" + agent.watch_id(st["watches"][0])); say("مكنسة روبوت شاومي")  # غيّر رأيه وكتب طلب
    assert st["mode"] == "confirm"
    say("هدف 9 10"); assert "ما فيه رقم 9" in tg.sent[-1]


def test_history_for_old_watch_without_history_and_cap():
    st = {"last_report": [], "watches": [{"name": "X", "url": "https://x", "price_sar": 100.0, "available": True,
          "added": "2026-12-01T00:00:00+03:00", "last_checked": "2026-12-28T00:00:00+03:00", "fails": 0}]}
    assert "توه بادي" in agent.history_text(st, 1)
    tg = BtnTG()
    now = agent.datetime.fromisoformat("2026-12-30T00:00:00+03:00")
    for i, p in enumerate([90, 120, 95]):
        agent.check_watches(tg, st, lambda u: {"price": p, "currency": "SAR", "available": True}, now=now + timedelta(days=i))
    h = agent.history_text(st, 1)
    assert "أقل سعر: 90 ريال (2026-12-30)" in h and "أعلى سعر: 120 ريال" in h and "أغلى من أقل سعر بـ 5" in h
    assert len(tg.sent) == 2 and "🏅" in tg.sent[0] and "🏅" not in tg.sent[1]  # 95 مو أقل سعر
    w = st["watches"][0]
    for i in range(300):
        agent.record_price(w, 200 + i, now + timedelta(days=10 + i))
    assert len(w["history"]) == agent.HISTORY_MAX and min(p for _, p in w["history"]) == 90
    assert "ما فيه رقم 5" in agent.history_text(st, 5)


@pytest.mark.parametrize("name,want", [
    ("قهوة عربية ٢٥٠ جم", (0.25, "كيلو")), ("Coffee beans 1kg", (1, "كيلو")), ("ماء نوفا 40 × 330 مل", (13.2, "لتر")),
    ("Water 330ml x 40", (13.2, "لتر")), ("Milk 1.5 L pack of 6", (9, "لتر")), ("كبسولات قهوة 50 كبسولة", (50, "حبة")),
    ("حفاضات مقاس 4، 9-14 كجم، 72 حبة", (72, "حبة")), ("Pampers size 5 (11+ kg) 60 count", (60, "حبة")),
    ("شوكولاتة 200 جم 16 قطعة", None), ("شامبو 400 مل وبلسم 200 مل", None), ("عربة أطفال تتحمل حتى 22 كجم", None),
    ("Samsung Galaxy A56 5G 256GB", None), ("مناديل 200 منديل عدد 10", None), ("قهوة مختصة", None), ("", None),
])
def test_parse_pack(name, want):
    got = agent.parse_pack(name)
    assert got == want or (got and want and got[1] == want[1] and abs(got[0] - want[0]) < 1e-9)


def test_unit_price_in_report_marks_best_size_only_for_relevant_categories():
    rep = agent.format_report("قهوة", REPORT)
    assert "سعر الكيلو: 200 ريال" in rep and "سعر الكيلو: 120 ريال  🥇" in rep and rep.count("🥇") == 1
    washers = {"options": [{"name": "غسالة 8 كيلو", "price_sar": 900, "url": "u"},
                           {"name": "غسالة 12 كيلو", "price_sar": 1200, "url": "v"}], "category": "appliances"}
    assert "سعر الكيلو" not in agent.format_report("غسالة", washers)
    same = {"options": [{"name": "أرز 5 كجم", "price_sar": 40, "url": "u"},
                        {"name": "أرز 5 كجم ب", "price_sar": 45, "url": "v"}], "category": "grocery"}
    assert "🥇" not in agent.format_report("أرز", same)


def test_group_watch_alerts_on_cheapest_store_and_ignores_glitches():
    tg, st, calls, say, press, fetch, prices = _btn_chat()
    say("1"); say("قهوة"); press(tg.data("راقب الكل"))
    assert len(st["watches"]) == 1 and st["watches"][0]["price_sar"] == 50
    say("راقب الكل"); assert "من قبل" in tg.sent[-1] and len(st["watches"]) == 1
    tg.sent.clear()
    prices["https://a.sa/1"] = None; _age(st); agent.check_watches(tg, st, fetch)  # صفحة تعطلت يوم
    prices["https://a.sa/1"] = 50; _age(st); agent.check_watches(tg, st, fetch)
    assert tg.sent == [] and st["watches"][0]["price_sar"] == 50  # ما طلع «نزول» وهمي
    prices["https://c.sa/3"] = 45; _age(st); agent.check_watches(tg, st, fetch)
    assert len(tg.sent) == 1 and "c.sa" in tg.sent[0] and "من 50 إلى 45" in tg.sent[0]
    assert "أرخص 3 متاجر" in agent.list_watches(st) and "• c.sa: 45" in agent.history_text(st, 1)
    _age(st); agent.check_watches(tg, st, lambda u: {"price": 45, "currency": "SAR", "available": False})
    assert "صار نافد" in tg.sent[-1]


def test_group_watch_needs_two_readable_stores():
    tg, st, calls, say, press, *_ = _btn_chat({"https://a.sa/1": 50})
    say("راقب الكل"); assert "تقرير" in tg.sent[-1]
    say("1"); say("قهوة"); say("راقب الكل")
    assert st["watches"] == [] and "أكثر من متجر" in tg.sent[-1]


def _channel(posts):
    return "".join(f'<div class="tgme_widget_message_wrap"><div data-post="ch/{i}"><div class="tgme_widget_message_text js">'
                   f'{t}<a href="https://shop.sa/{i}">x</a></div><time datetime="{d}"></time></div></div>' for i, d, t in posts)


def test_keyword_deals_new_only_no_repeat_and_blocked_member(monkeypatch):
    monkeypatch.setattr(agent, "CHANNELS", ["ch"])
    st = {"users": {"111": {}, "222": {}, "333": {}}, "pending": [], "usage": {}}
    now = agent._now()
    for cid, q in (("111", "أيفون ١٧"), ("222", "ايفون 17")):
        agent.add_keyword(st["users"][cid], q)
    t = lambda m: (now + timedelta(minutes=m)).isoformat()
    page = [(1, t(-60), "عرض قديم ايفون 17"), (2, t(5), "الايفون 17 بسعر 3000 ريال"), (3, t(6), "سماعة 170 ريال")]
    fetched = []

    class R:
        status_code = 200
        @property
        def text(self): return _channel(page)

    class T(BtnTG):
        def send(self, text, chat_id=None, buttons=None):
            if chat_id == "111":
                raise RuntimeError("blocked")
            super().send(text, chat_id, buttons)
    tg = T()
    get = lambda u: fetched.append(u) or R()
    assert agent.check_deals(tg, st, get) == 1 and len(fetched) == 1  # طلب واحد لكل الأعضاء
    assert tg.sent_to[0][0] == "222" and "الايفون 17" in tg.sent[0] and "https://shop.sa/2" in tg.sent[0]
    assert agent.check_deals(tg, st, get) == 0  # ما يتكرر
    page.append((4, t(20), "ايفون 17 برو"))
    assert agent.check_deals(tg, st, get) == 1
    assert agent.check_deals(tg, {"users": {"1": {}}, "pending": [], "usage": {}}, lambda u: 1 / 0) == 0  # بدون كلمات ما يتصل


def test_keyword_commands_and_matching(monkeypatch):
    monkeypatch.setattr(agent, "CHANNELS", ["ch"])
    tg, st, calls, say, press, *_ = _btn_chat()
    say("نبهني إذا نزل سعر ايفون 17"); say("نبهني على بلايستيشن")
    assert [k["q"] for k in st["keywords"]] == ["ايفون 17", "بلايستيشن"]
    press("m:7"); say("مكنسة دايسون")
    assert len(st["keywords"]) == 3 and st["mode"] == ""
    say("7"); k = tg.data("❌ ايفون 17"); press(k); press(k)
    assert [x["q"] for x in st["keywords"]] == ["بلايستيشن", "مكنسة دايسون"]
    say("الغ تنبيه 1"); assert len(st["keywords"]) == 1
    for i in range(9):
        say(f"نبهني منتج{i}")
    assert len(st["keywords"]) == agent.MAX_KEYWORDS and calls == []
    assert agent.keyword_matches("قهوه", "عرض القهوة المختصة") and not agent.keyword_matches("17", "170 ريال")
    assert not agent.keyword_matches("شاي", "شايب")


def test_forever_mode_survives_telegram_outage(monkeypatch):
    monkeypatch.setenv("LOOP_MINUTES", "60")
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    minutes = iter([0, 5, 10, 61, 62, 63, 64])
    steps = [RuntimeError("Telegram getUpdates failed: Bad Gateway"), [upd(1, "111", "0")], []]

    class TG(FakeTG):
        def get_updates(self, offset=None, wait=0):
            x = steps.pop(0)
            if isinstance(x, Exception):
                raise x
            return x
    tg, base = TG([]), agent._now()
    agent.run(tg, research_fn=lambda t, **k: SAMPLE, state={"users": {}, "pending": [], "usage": {}},
              fetch=lambda u: {}, clock=lambda: base + timedelta(minutes=next(minutes)))
    assert tg.acked == [1]

    class Down(FakeTG):
        def get_updates(self, offset=None, wait=0):
            raise RuntimeError("down")
    with pytest.raises(RuntimeError):  # عطل دائم: نطلع عشان يبان في التشغيلات
        agent.run(Down([]), state={"users": {}, "pending": [], "usage": {}}, clock=lambda: base)

