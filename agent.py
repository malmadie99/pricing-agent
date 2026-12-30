"""
وكيل التسعير - المرحلة 1
يقرأ طلبات التسوق من بوت تيليجرام، يبحث في السوق عبر Gemini (مجاني) و Tavily (بحث مجاني)،
ويرجع تقرير مقارنة أسعار على نفس المحادثة.

يشتغل كتشغيلة قصيرة (GitHub Actions يشغّله cron-job.org)، ما يحتاج سيرفر شغّال 24 ساعة.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

# Flash-Lite حده المجاني 500 طلب باليوم، بينما Flash العادي 20 طلب بس
# احتياط لو ما قدرنا نجيب قائمة النماذج من Google
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite",
                 "gemini-3-flash", "gemini-2.5-flash"]
VERSION = "2.1.0"
MAX_OPTIONS = int(os.environ.get("MAX_OPTIONS", "7"))
PARALLEL_CHUNKS = int(os.environ.get("PARALLEL_CHUNKS", "3"))  # دفعات تنرسل للنموذج بنفس الوقت
CHUNK = int(os.environ.get("CHUNK", "8"))  # عدد النتائج في كل طلب لـ Gemini
DIRECT_PAGES = int(os.environ.get("DIRECT_PAGES", "50"))
TIME_BUDGET = int(os.environ.get("TIME_BUDGET", "150"))  # ثواني قبل ما نوقف البحث الإضافي  # صفحات نقرأ سعرها مباشرة
SAUDI_SOURCES = {"أمازون", "نون", "سلة", "زد", "متاجر سعودية", "حراج"}  # + المصادر المتخصصة (تنضاف تحت)
TG_LIMIT = 3900  # حد تيليجرام 4096 حرف، نخلي هامش
KSA = timezone(timedelta(hours=3))

HELP_TEXT = (
    "التسوق ومقارنة الأسعار 🔎\n\n"
    "اكتب اللي تبي تشتريه بأي صيغة، مثال:\n"
    "فلتر جامبو 3 مراحل 20 انش مدخل 1 انش، تحت 500\n\n"
    "أو أرسل رابط منتج أو صورته، وأدور لك عليه بأرخص سعر.\n"
    "يرجع لك 7 خيارات قابلة للشراء الفوري.\n\n"
    "بعد كل تقرير تطلع لك أزرار: مراقبة السعر، إعادة البحث، تعديل الطلب، تعديل المواقع.\n\n"
    "وتقدر تكتب:\n"
    "راقب 2 تحت 400 = أنبهك إذا وصل الخيار 2 لسعر 400 أو أقل\n"
    "راقب الكل = أراقب المنتج في كل متاجر التقرير وأنبهك بأرخصها\n"
    "سجل 1 = سجل سعر المنتج رقم 1 في قائمة المراقبة\n"
    "نبهني ايفون 17 = يوصلك أي عرض جديد عليه\n\n"
    "أرسل 0 في أي وقت للقائمة.\n\n"
    f"الإصدار {VERSION}"
)

SYSTEM_PROMPT = """أنت وكيل تسعير لمستخدم في السعودية.
مهمتك: من نتائج البحث المرفقة فقط، اجمع كل صفحات المنتجات المرشحة (لين MAX_OPTIONS). فيه مرحلة تحقق بعدك تراجع السعر والتوفر والمطابقة، فلا تكون متشدد زيادة:
- أي نتيجة تبدو صفحة منتج للجهاز المطلوب وفيها سعر (في page أو content) ضيفها.
- استبعد بس: المنتجات المستعملة والمجددة (نبي الجديد فقط)، والمقالات والأدلة وصفحات الأقسام، والمزادات، واللي مكتوب صراحة إنه نافد، وقطع الغيار والمستهلكات لحالها (إلا إذا طلبها المستخدم).
- خذ السعر من page إذا موجود، وإلا من content. ممنوع تختلق سعر أو رابط، وممنوع الأسعار التقديرية: إذا الرقم مو مكتوب في النتيجة لا تحط المنتج.
- لا تكرر نفس الرابط.

حاول توصل MAX_OPTIONS خيار. الميزانية ما تنذكر إلا إذا المستخدم كتب رقم ميزانية صريح في طلبه؛ ساعتها قدّم المطابق لها، وإذا ما كفت كمّل بأقرب خيارات فوقها واكتب في price_note "فوق الميزانية". إذا ما كتب ميزانية: ممنوع تذكر كلمة ميزانية أو تفترض سقف، وكل الخيارات المطابقة تنعرض.
نوّع بين المنصات قدر الإمكان، والأولوية للمتاجر السعودية ثم الخارج.

لكل خيار:
- السعر بالريال (حوّل العملات الأجنبية تقريبياً واكتب العملة الأصلية في price_note).
- هل يشمل ضريبة 15%، وهل يشمل الشحن، وهل فيه جمارك محتملة (للطلب من خارج السعودية).
- علي بابا: اذكر الحد الأدنى للطلب (MOQ) في price_note.
- opinion: سطر واحد فقط، رأي استشاري بحت عن ميزة المنتج أو سعره. بدون توصية وبدون اقتراحات.

اكتب النصوص باللهجة السعودية المختصرة.

رجّع JSON فقط بهذا الشكل:
{
  "options": [
    {
      "name": "اسم المنتج",
      "price_sar": 449,
      "price_note": "مثل: قبل الخصم 599، أو 120 دولار، أو MOQ 10",
      "vat": "شامل | غير شامل | غير مذكور",
      "shipping": "مجاني | شامل | +25 ريال | غير مذكور",
      "import_fees": "لا يوجد | محتمل | غير مذكور",
      "condition": "جديد | مستعمل",
      "seller": "اسم البائع أو المتجر",
      "platform": "المنصة",
      "location": "المدينة أو الدولة",
      "specs": "أهم المواصفات المطابقة للطلب",
      "coupon": "كود الخصم إذا وُجد منشور، وإلا فاضي",
      "opinion": "سطر واحد",
      "url": "رابط صفحة الشراء"
    }
  ]
}
رتّب الخيارات من الأرخص للأغلى. price_sar رقم أو null."""

# المصادر المطلوبة: (الاسم، النطاقات، اللغات)
SOURCES = [
    ("أمازون", ["amazon.sa"], ("ar", "en")),
    ("نون", ["noon.com"], ("ar", "en")),
    ("سلة", ["salla.sa"], ("ar", "en")),
    ("زد", ["zid.store"], ("ar", "en")),
    ("متاجر سعودية", None, ("ar", "en")),
    ("حراج", ["haraj.com.sa"], ("ar",)),
    ("ترينديول", ["trendyol.com"], ("ar", "en")),
    ("إيباي", ["ebay.com"], ("en",)),
    ("علي إكسبريس", ["aliexpress.com"], ("en",)),
    ("علي بابا", ["alibaba.com"], ("en",)),
]


# مصادر متخصصة تنضاف تلقائياً حسب تصنيف المنتج (ما تظهر في قائمة التفعيل، والبوت يختارها بنفسه).
# كل مصدر: (الاسم، النطاقات، اللغات). النطاق اللي ما يرجع نتائج ما يضر، يرجع فاضي.
SPECIALTY_SOURCES = {
    "electronics": [("جرير", ["jarir.com"], ("ar", "en")), ("إكسترا", ["extra.com"], ("ar", "en")),
                    ("بلاك بوكس", ["blackbox.com.sa"], ("ar", "en")), ("سوق مفتوح", ["sa.opensooq.com"], ("ar",))],
    "appliances": [("إكسترا", ["extra.com"], ("ar", "en")), ("جرير", ["jarir.com"], ("ar", "en")),
                   ("لولو", ["luluhypermarket.com"], ("ar", "en")), ("كارفور", ["carrefourksa.com"], ("ar",))],
    "furniture": [("آيكيا", ["ikea.com"], ("ar", "en")), ("هوم سنتر", ["homecentre.com"], ("ar", "en")),
                  ("دانوب", ["danube.sa"], ("ar",)), ("سوق مفتوح", ["sa.opensooq.com"], ("ar",))],
    "tools": [("ساكو", ["saco.sa"], ("ar", "en")), ("دانوب", ["danube.sa"], ("ar",)),
              ("سوق مفتوح", ["sa.opensooq.com"], ("ar",))],
    "auto": [("سوق مفتوح", ["sa.opensooq.com"], ("ar",)), ("ساكو", ["saco.sa"], ("ar",))],
    "fashion": [("نمشي", ["namshi.com"], ("ar", "en")), ("6thStreet", ["6thstreet.com"], ("ar", "en"))],
    "beauty_health": [("النهدي", ["nahdionline.com"], ("ar", "en")), ("نمشي", ["namshi.com"], ("ar", "en"))],
    "baby": [("مامز ورلد", ["mumzworld.com"], ("ar", "en")), ("هوم سنتر", ["homecentre.com"], ("ar",))],
    "grocery": [("كارفور", ["carrefourksa.com"], ("ar",)), ("لولو", ["luluhypermarket.com"], ("ar", "en")),
                ("دانوب", ["danube.sa"], ("ar",))],
}
CATEGORIES = set(SPECIALTY_SOURCES) | {"other"}
SPECIALTY_NAMES = {name for lst in SPECIALTY_SOURCES.values() for name, _, _ in lst}
SAUDI_SOURCES |= SPECIALTY_NAMES
MAX_QUERIES = int(os.environ.get("MAX_QUERIES", "28"))  # سقف استعلامات Tavily للبحث الواحد (كل استعلام = رصيد)


# ---------------------------------------------------------------- تيليجرام

class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"
        self.chat_id = str(chat_id)

    def call(self, method: str, **params):
        wait = int(params.get("timeout") or 0)
        r = requests.post(f"{self.base}/{method}", json=params, timeout=60 + wait)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
        return data["result"]

    def get_updates(self, offset=None, wait: int = 0):
        params = {"timeout": wait, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", **params)

    def ack(self, update_id: int):
        # طلب getUpdates بـ offset أعلى يؤكد استلام كل اللي قبله عند تيليجرام
        self.call("getUpdates", offset=update_id + 1, limit=1, timeout=0)

    def download(self, file_id: str) -> bytes:
        path = self.call("getFile", file_id=file_id)["file_path"]
        r = requests.get(f"{self.file_base}/{path}", timeout=60)
        r.raise_for_status()
        return r.content

    def send(self, text: str, chat_id=None, buttons=None):
        chunks = split_message(text)
        for i, chunk in enumerate(chunks):
            extra = {}
            if buttons and i == len(chunks) - 1:  # الأزرار تحت آخر جزء من الرسالة
                extra["reply_markup"] = {"inline_keyboard": [
                    [{"text": label, "callback_data": data} for label, data in row] for row in buttons]}
            self.call(
                "sendMessage",
                chat_id=str(chat_id or self.chat_id),
                text=chunk,
                disable_web_page_preview=True,
                **extra,
            )
            time.sleep(1.1)  # تيليجرام يسمح برسالة بالثانية للمحادثة

    def answer(self, callback_id: str, text: str = ""):
        """يوقف مؤشر التحميل على الزر، ويطلع تنبيه صغير إذا فيه نص."""
        try:
            self.call("answerCallbackQuery", callback_query_id=callback_id, **({"text": text[:190]} if text else {}))
        except Exception as exc:  # الضغطة القديمة (أكثر من دقايق) يرفضها تيليجرام، وما تأثر على الطلب
            print(f"answerCallbackQuery failed: {type(exc).__name__}", file=sys.stderr)


def split_message(text: str, limit: int = TG_LIMIT):
    """يقسم النص على حدود الأسطر بحيث كل جزء أقل من حد تيليجرام."""
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:  # سطر طويل جداً
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current.strip():
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------- البحث (مجاني: Gemini + Tavily)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
TAVILY_URL = "https://api.tavily.com/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
# نسخ المتاجر لدول ثانية (أسعارها بعملة ثانية وغالباً ما توصل السعودية)
FOREIGN_STOREFRONT_RE = re.compile(
    r"noon\.com/(?!saudi)[a-z]+-(?:ar|en)/|amazon\.(?!sa\b)[a-z.]+/|trendyol\.com/(?!ar/|en/)"
    r"|namshi\.com/(?!sa)[a-z]{2,3}-|6thstreet\.com/(?!sa)[a-z]{2,3}[-/]|mumzworld\.com/(?!sa)[a-z]{2,3}-"
    r"|homecentre\.com/(?!sa)[a-z]{2,3}/|luluhypermarket\.com/[a-z]+-(?!sa)|ikea\.com/(?!sa)[a-z]{2,3}/"
    r"|extra\.com/[a-z]{2}-(?!sa)[a-z]{2}/|jarir\.com/(?!sa)[a-z]{2}-[a-z]{2}/",
    re.I
)
# صفحات بحث أو أقسام أو مقارنة أسعار: مو صفحة منتج تقدر تشتري منها مباشرة
NON_PRODUCT_URL_RE = re.compile(
    r"/search|[?&](q|k|query|keyword|s)=|/s\?|/category|/categories|/collections?/?(\?|$)|/showroom/|/tag/|/tags/"
    r"|/wholesale/|/popular/|/w/|/shop/?$|/brands?/|/compare"
    r"|pricena\.|priceena|pricespy|pricerunner|idealo\.|google\.[a-z.]+/shopping|yaoota|ubuy\.|desertcart\.|/blog/",
    re.I,
)
HARAJ_AD_RE = re.compile(r"haraj\.com\.sa/(?:en/)?\d{5,}", re.I)


def is_product_url(url: str) -> bool:
    if NON_PRODUCT_URL_RE.search(url):
        return False
    if "haraj.com.sa" in url and not HARAJ_AD_RE.search(url):
        return False  # في حراج نقبل صفحات الإعلانات بس
    return True


UNAVAILABLE_RE = re.compile(
    r"place bid|bid now|auction ends|out of stock|sold out|currently unavailable|"
    r"نفدت الكمية|نفذت الكمية|غير متوفر حالي|المنتج غير متوفر|مزايدة|مزاد|محذوف أو قديم|الإعلان محذوف",
    re.I,
)
MAX_PAGES = int(os.environ.get("MAX_PAGES", "25"))  # كل 5 صفحات = رصيد واحد من Tavily
PRICE_RE = re.compile(r"(?:SAR|SR|ر\.?\s?س|ريال)\s*[\d٠-٩][\d٠-٩,.]*|[\d٠-٩][\d٠-٩,.]*\s*(?:SAR|SR|ر\.?\s?س|ريال)", re.I)

QUERY_PROMPT = """افهم طلب الشراء التالي كخبير مشتريات في السوق السعودي، وحوّله لعبارتي بحث قصيرة عن المنتج نفسه (اسم المنتج وأهم مواصفاته فقط، بدون الميزانية):
وحدة بالعربي ووحدة بالإنجليزي.
وحدد كمان:
- category: واحد بالضبط من: electronics (جوالات وكمبيوترات وكاميرات وسماعات وألعاب)، appliances (أجهزة منزلية وفلاتر مياه ومكيفات)، furniture (أثاث وديكور ومفروشات)، tools (عدد وأدوات ومعدات ومواد بناء)، auto (قطع سيارات وإكسسوارات)، fashion (ملابس وأحذية وشنط)، beauty_health (عطور وعناية ومستلزمات صحية)، baby (أطفال وألعاب أطفال)، grocery (مواد غذائية ومنزلية)، other
- brand و model: إذا مذكورين أو ظاهرين في الطلب، وإلا نص فاضي. لا تخمّن.
- alt_ar: لين اسمين عربيين بديلين يستخدمهم السعوديين لنفس المنتج (تسمية شائعة أو مرادف)، وإلا قائمة فاضية.
رجّع JSON فقط: {"ar": "...", "en": "...", "category": "...", "brand": "", "model": "", "alt_ar": []}

طلب الشراء:
"""


_MODELS_CACHE = None
_DEAD_MODELS = set()  # نماذج رجعت 404 أو خلص حدها اليومي في هالتشغيلة
_BUSY = {}            # آخر وقت رجع فيه النموذج 503


def _model_rank(name: str):
    """الأولوية: Flash-Lite الجديد (حده المجاني أعلى) ثم Flash، وبعدها Gemma (سعة منفصلة)."""
    if name.startswith("gemma"):
        size = re.search(r"(\d+)b", name)
        return (2, 0, -(int(size.group(1)) if size else 0), name)
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
    version = float(m.group(1)) if m else 0.0
    lite = "lite" in name
    preview = "preview" in name or "exp" in name
    return (0 if lite else 1, 1 if preview else 0, -version, name)


def gemini_models() -> list:
    """النماذج المتاحة فعلاً على المفتاح، مرتبة. نسألها من Google بدل ما نخمن الأسماء."""
    global _MODELS_CACHE
    if os.environ.get("GEMINI_MODEL"):
        return [m.strip() for m in os.environ["GEMINI_MODEL"].split(",") if m.strip()]
    if _MODELS_CACHE is None:
        found = []
        try:
            r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                             headers={"x-goog-api-key": os.environ.get("GEMINI_API_KEY", "")},
                             params={"pageSize": 200}, timeout=30)
            r.raise_for_status()
            for m in r.json().get("models", []):
                name = m.get("name", "").replace("models/", "")
                if "generateContent" not in m.get("supportedGenerationMethods", []):
                    continue
                is_gemma = name.startswith("gemma-") and "it" in name and not re.search(r"\b(1b|2b|4b|e2b|e4b)\b|-(1b|2b|4b|e2b|e4b)", name)
                if not (name.startswith("gemini-") and "flash" in name) and not is_gemma:
                    continue
                if re.search(r"image|tts|audio|live|embed|thinking|robotics|computer", name):
                    continue
                found.append(name)
        except Exception as exc:
            print(f"model list failed: {type(exc).__name__}", file=sys.stderr)
        ranked = sorted(set(found), key=_model_rank)
        gemini_ = [m for m in ranked if m.startswith("gemini")][:7]
        gemma_ = [m for m in ranked if m.startswith("gemma")][:2]
        _MODELS_CACHE = (gemini_ + gemma_) or list(GEMINI_MODELS)
        print(f"gemini models: {_MODELS_CACHE}")
    alive = [m for m in _MODELS_CACHE if m not in _DEAD_MODELS] or _MODELS_CACHE
    # النماذج اللي ردت "مشغول" قبل أقل من 3 دقايق نأخرها لآخر القائمة
    now = time.time()
    free = [m for m in alive if now - _BUSY.get(m, 0) > 180]
    busy = [m for m in alive if m not in free]
    return free + busy


_GROQ_MODELS = None
GROQ_PREFERRED = ["gpt-oss-120b", "llama-3.3-70b", "llama-4-maverick", "qwen3", "kimi-k2", "gpt-oss-20b",
                  "llama-4-scout", "llama-3.1-8b"]


def groq_models() -> list:
    """نماذج Groq المتاحة على المفتاح، بترتيب الأفضلية."""
    global _GROQ_MODELS
    if _GROQ_MODELS is None:
        names = []
        try:
            r = requests.get("https://api.groq.com/openai/v1/models",
                             headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"}, timeout=30)
            r.raise_for_status()
            names = [m["id"] for m in r.json().get("data", [])
                     if not re.search(r"whisper|guard|tts|playai|orpheus|compound|prompt", m["id"], re.I)]
        except Exception as exc:
            print(f"groq model list failed: {type(exc).__name__}", file=sys.stderr)
        rank = lambda n: next((i for i, p in enumerate(GROQ_PREFERRED) if p in n), len(GROQ_PREFERRED))
        _GROQ_MODELS = sorted(names, key=rank)[:3]
        print(f"groq models: {_GROQ_MODELS}", flush=True)
    return _GROQ_MODELS


def groq(prompt: str, system: str = "", json_mode: bool = True) -> str:
    """مزوّد ثاني مجاني وسريع، نستخدمه لما Gemini يزحم."""
    headers = {"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"}
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    last = None
    for model in groq_models():
        body = {"model": model, "messages": messages, "temperature": 0.2}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        started = time.time()
        r = requests.post("https://api.groq.com/openai/v1/chat/completions", headers=headers, json=body, timeout=90)
        if r.status_code == 400 and json_mode and "json" in r.text.lower():
            body.pop("response_format")  # بعض النماذج ما تدعم وضع JSON
            r = requests.post("https://api.groq.com/openai/v1/chat/completions", headers=headers, json=body, timeout=90)
        print(f"groq {model} {r.status_code} {time.time() - started:.0f}s", flush=True)
        last = r
        if r.status_code in (404, 413, 429, 500, 502, 503, 504):
            continue
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"] or ""
    if last is not None:
        last.raise_for_status()
    raise requests.ConnectionError("no groq models")


def gemini(prompt: str, system: str = "", json_mode: bool = True, image=None) -> str:
    parts = [{"text": prompt}]
    if image:  # (bytes, mime)
        import base64
        parts.insert(0, {"inline_data": {"mime_type": image[1], "data": base64.b64encode(image[0]).decode()}})
    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0.2},
    }
    if system:  # نحط التعليمات داخل الرسالة: طلبات systemInstruction الكبيرة ترجع 503 كثير في الطبقة المجانية
        parts[-1] = {"text": system + "\n\n----\n\n" + prompt}
    if json_mode:
        body["generationConfig"]["responseMimeType"] = "application/json"
    headers = {"x-goog-api-key": os.environ["GEMINI_API_KEY"]}

    last, busy_streak, tried_groq = None, 0, False
    models = gemini_models()
    if image:  # قراءة الصور: نماذج Flash الكاملة أدق من Lite
        models = sorted(models, key=lambda m: (0 if "flash" in m and "lite" not in m else 1))
    for model in models:
        if busy_streak >= 4:
            break  # Google مزدحم على كل النماذج، ما نضيع وقت أكثر
        if busy_streak >= 1 and not tried_groq and not image and os.environ.get("GROQ_API_KEY"):
            tried_groq = True  # Gemini زحم: نجرب Groq قبل باقي نماذج Gemini
            try:
                return groq(prompt, system, json_mode)
            except Exception as exc:
                print(f"groq failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        url = GEMINI_URL.format(model=model)
        payload = body
        if model.startswith("gemma"):  # Gemma ما يدعم تعليمات النظام ولا وضع JSON
            payload = {"contents": [{"role": "user", "parts": (
                [p for p in parts if "inline_data" in p]
                + [{"text": (system + "\n\n" if system else "") + prompt + "\n\nرجّع JSON فقط."}])}],
                "generationConfig": {"temperature": 0.2}}
        started = time.time()
        for attempt in range(3):
            r = requests.post(url, headers=headers, json=payload, timeout=90)
            if r.status_code in (500, 502, 503, 504) and attempt < 1:
                time.sleep(5)  # ضغط مؤقت: محاولة وحدة سريعة وبعدها ننتقل للنموذج اللي بعده
                continue
            if r.status_code == 429 and "PerDay" not in r.text and attempt < 2:
                time.sleep(20)  # حد الدقيقة، مو حد اليوم
                continue
            break
        print(f"gemini {model} {r.status_code} {time.time() - started:.0f}s", flush=True)
        last = r
        if r.status_code in (404, 429):
            _DEAD_MODELS.add(model)  # ما نضيع وقت عليه مرة ثانية في هالتشغيلة
            busy_streak += 1 if r.status_code == 429 else 0
            continue
        if r.status_code in (500, 502, 503, 504):
            _BUSY[model] = time.time()
            busy_streak += 1
            continue  # مشغول، نجرب النموذج اللي بعده
        busy_streak = 0
        r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if not tried_groq and not image and os.environ.get("GROQ_API_KEY"):
        return groq(prompt, system, json_mode)
    last.raise_for_status()


def tavily(query: str, domains=None) -> list:
    body = {
        "api_key": os.environ["TAVILY_API_KEY"],
        "query": query,
        "search_depth": "basic",
        "max_results": 10,
    }
    if domains:
        body["include_domains"] = domains
    else:
        body["country"] = "saudi arabia"
    r = requests.post(TAVILY_URL, json=body, timeout=60)
    if r.status_code == 400 and "country" in r.text:
        body.pop("country")  # بعض الحسابات ما تدعم فلتر الدولة
        r = requests.post(TAVILY_URL, json=body, timeout=60)
    r.raise_for_status()
    return r.json().get("results", [])


def tavily_extract(urls: list) -> dict:
    """يفتح صفحات المنتجات ويرجع نصها: {url: text}. الدفعات (5 روابط) تنرسل بالتوازي."""
    from concurrent.futures import ThreadPoolExecutor
    key = os.environ["TAVILY_API_KEY"]
    batches = [urls[k:k + 5] for k in range(0, len(urls), 5)]

    def _one(batch):
        try:
            r = requests.post(TAVILY_EXTRACT_URL, json={"api_key": key, "urls": batch, "extract_depth": "basic"},
                              timeout=60)
            r.raise_for_status()
            return r.json().get("results", [])
        except requests.RequestException as exc:
            print(f"extract batch failed: {type(exc).__name__}", file=sys.stderr)
            return []

    pages = {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        for items in pool.map(_one, batches):
            for item in items:
                if item.get("url") and item.get("raw_content"):
                    pages[item["url"]] = item["raw_content"]
    return pages


def price_snippets(text: str, head: int = 500, window: int = 180, max_hits: int = 6) -> str:
    """بداية الصفحة (الاسم والمواصفات) + المقاطع اللي حول الأسعار فقط، عشان نوفر حجم الطلب."""
    text = re.sub(r"\s+", " ", text)
    parts = [text[:head]]
    last_end = head
    for m in PRICE_RE.finditer(text):
        if len(parts) > max_hits:
            break
        start = max(m.start() - window, last_end)
        end = min(m.end() + window, len(text))
        if start < end:
            parts.append(text[start:end])
            last_end = end
    return " … ".join(parts)


def product_terms(request_text: str, llm=gemini) -> dict:
    """فهم المنتج: عبارة بحث عربية وإنجليزية + التصنيف والماركة والموديل وأسماء بديلة."""
    raw = llm(QUERY_PROMPT + request_text).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = parse_result("<json>" + raw + "</json>")
    terms = {}
    if isinstance(data, dict):
        for lang in ("ar", "en"):
            v = data.get(lang)
            if isinstance(v, str) and v.strip():
                terms[lang] = v.strip()
        cat = data.get("category")
        if isinstance(cat, str) and cat.strip().lower() in CATEGORIES:
            terms["category"] = cat.strip().lower()
        for k in ("brand", "model"):
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                terms[k] = v.strip()[:60]
        alts = [a.strip() for a in (data.get("alt_ar") or []) if isinstance(a, str) and a.strip()]
        if alts:
            terms["alt_ar"] = alts[:2]
    if "ar" not in terms and "en" not in terms:
        print("terms unparsed", file=sys.stderr)
    terms.setdefault("ar", request_text)
    terms.setdefault("en", terms["ar"])
    return terms


def plan_queries(request_text: str, llm=gemini, enabled=None, terms=None) -> list:
    """استعلام لكل مصدر مفعّل ولكل لغة: [(المصدر، الاستعلام، النطاقات)].
    فوقها: مصادر متخصصة حسب تصنيف المنتج، واستعلام بالماركة والموديل، واستعلام بالاسم الشائع البديل."""
    terms = terms or product_terms(request_text, llm)

    def add(plan, name, domains, langs):
        for lang in langs:
            q = terms[lang]
            if domains is None:  # المتاجر السعودية المحلية بدون تحديد موقع
                q += " سعر ريال متجر السعودية" if lang == "ar" else " price SAR Saudi online store"
            else:
                q += " سعر" if lang == "ar" else " price buy"
            plan.append((name, q, domains))

    plan = []
    for name, domains, langs in SOURCES:
        if enabled is not None and name not in enabled:
            continue
        add(plan, name, domains, langs)
    # تعمّق: بحث الماركة والموديل والاسم الشائع في المتاجر السعودية العامة
    if enabled is None or "متاجر سعودية" in enabled:
        if terms.get("brand") and terms.get("model"):
            plan.append(("متاجر سعودية", f"{terms['brand']} {terms['model']} سعر ريال السعودية", None))
        for alt in terms.get("alt_ar", [])[:1]:
            plan.append(("متاجر سعودية", f"{alt} سعر ريال متجر السعودية", None))
    # المصادر المتخصصة حسب التصنيف (تلقائية، ما تتأثر بقائمة التفعيل)
    done = {(n, tuple(d) if d else None) for n, _, d in plan}
    for name, domains, langs in SPECIALTY_SOURCES.get(terms.get("category"), []):
        if (name, tuple(domains)) in done:
            continue
        done.add((name, tuple(domains)))
        add(plan, name, domains, langs)
    return plan[:MAX_QUERIES]


# ---------------------------------------------------------------- قنوات تيليجرام

CHANNELS = [c.strip().lstrip("@") for c in os.environ.get("TELEGRAM_CHANNELS", "shopper_ar1").split(",") if c.strip()]
CHANNEL_MAX_AGE_DAYS = int(os.environ.get("CHANNEL_MAX_AGE_DAYS", "365"))  # أقدم من سنة غالباً انتهى
CHANNEL_PRICE_RE = re.compile(r"(?:تصير|ويصير|يصير|تصبح|بسعر|السعر)\s*(?:ب|بـ)?\s*([\d٠-٩][\d٠-٩,.]*)\s*(?:ريال|ر\.س|SAR)?", re.I)
CHANNEL_ANY_PRICE_RE = re.compile(r"([\d٠-٩][\d٠-٩,.]*)\s*(?:ريال|ر\.س|SAR)", re.I)
CHANNEL_CODE_RE = re.compile(r"كود(?:\s*خصم)?\s+([A-Za-z0-9]{4,})")


def _html_text(fragment: str) -> str:
    import html as _h
    t = re.sub(r"<br\s*/?>", "\n", fragment)
    t = re.sub(r"<[^>]+>", "", t)
    return _h.unescape(t).strip()


def parse_channel_page(html_page: str, channel: str) -> list:
    """منشورات صفحة المعاينة العامة للقناة (t.me/s/...)."""
    posts = []
    for block in html_page.split('class="tgme_widget_message_wrap')[1:]:
        post_id = re.search(r'data-post="([^"]+)"', block)
        text_m = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.S)
        if not post_id or not text_m:
            continue
        links = re.findall(r'href="(https?://(?!t\.me)[^"]+)"', text_m.group(1))
        date_m = re.search(r'<time[^>]*datetime="([^"]+)"', block)
        posts.append({
            "post": f"https://t.me/{post_id.group(1)}",
            "text": _html_text(text_m.group(1)),
            "link": links[0] if links else "",
            "date": date_m.group(1) if date_m else "",
        })
    return posts


def channel_candidates(channel: str, terms: dict, get=None) -> list:
    """يبحث في القناة ويحوّل المنشورات اللي فيها سعر نهائي لخيارات."""
    get = get or (lambda url: requests.get(url, headers=BROWSER_HEADERS, timeout=20))
    from urllib.parse import quote
    # بحث تيليجرام يطابق الكلمات حرفياً، فنبحث بكلمات مفردة مميزة (الموديل والماركة) بدل الجملة كاملة
    generic = {"سماعة", "سماعات", "جهاز", "اصلي", "أصلي", "جديد", "لاسلكية", "wireless", "with", "for", "and",
               "the", "new", "original", "earbuds", "headphones", "price", "سعر", "pro", "max", "plus", "ultra",
               "mini", "lite", "روبوت", "شاشة", "جوال"}
    words = []
    for lang in ("en", "ar"):
        for w in re.findall(r"[\w\-]+", terms.get(lang) or ""):
            if (len(w) >= 3 or re.search(r"\d", w) and re.search(r"[A-Za-z]", w)) and w.lower() not in generic and not w.isdigit() and w.lower() not in [x.lower() for x in words]:
                words.append(w)
    queries = words[:5]
    seen, out, found = set(), [], 0
    cutoff = _now() - timedelta(days=CHANNEL_MAX_AGE_DAYS)
    for q in queries:
        try:
            r = get(f"https://t.me/s/{channel}?q={quote(q)}")
            if r.status_code != 200:
                continue
            posts = parse_channel_page(r.text, channel)
            found += len(posts)
        except Exception as exc:
            print(f"channel {channel} failed: {type(exc).__name__}", file=sys.stderr)
            continue
        for p in posts:
            if p["post"] in seen or not p["link"]:
                continue
            seen.add(p["post"])
            try:
                if p["date"] and datetime.fromisoformat(p["date"]) < cutoff:
                    continue  # عرض قديم
            except ValueError:
                pass
            text = p["text"].translate(AR_DIGITS)
            score = sum(1 for w in words if w.lower() in text.lower())
            if score < min(2, len(words)):
                continue  # المنشور ما يخص المنتج المطلوب
            m = CHANNEL_PRICE_RE.search(text) or None
            prices = [m.group(1)] if m else CHANNEL_ANY_PRICE_RE.findall(text)[-1:]
            price = _num(prices[0]) if prices else None
            if not price:
                continue
            # الاسم: مقطع من المنشور يبدأ من أول كلمة مطابقة (الماركة/الموديل) بدل أول سطر عام
            flat = re.sub(r"\s+", " ", p["text"]).strip()
            latin = [w for w in words if re.search(r"[A-Za-z]", w)] or words
            hits = [flat.lower().find(w.lower()) for w in latin if w.lower() in flat.lower()]
            start = min(hits) if hits else 0
            first = flat[start:start + 60].rsplit(" ", 1)[0] if len(flat) > start + 60 else flat[start:]
            codes = list(dict.fromkeys(CHANNEL_CODE_RE.findall(text)))[:3]
            day = p["date"][:10]
            out.append({
                "name": first, "price_sar": price, "url": p["link"], "post": p["post"],
                "platform": f"قناة {channel}",
                "seller": re.sub(r"^https?://(www\.)?([^/]+).*$", r"\2", p["link"]),
                "location": "شحن من السعودية" if "من السعودية" in p["text"] else "غير مذكور",
                "condition": "جديد", "vat": "غير مذكور", "shipping": "غير مذكور",
                "import_fees": "غير مذكور", "coupon": " ثم ".join(codes),
                "price_note": f"سعر العرض في القناة بعد الأكواد، بتاريخ {day}، تأكد إنه ما انتهى",
                "content": p["text"][:600], "_score": score,
            })
    out = sorted(out, key=lambda o: -o.pop("_score"))[:10]
    print(f"channel {channel}: queries={queries} posts={found} offers={len(out)}", flush=True)
    return out


# ---------------------------------------------------------------- أكواد الخصم وعروض البطاقات

# المنصات اللي نبحث لها عن أكواد وعروض بطاقات (الاسم في البوت ← الاسم اللاتيني للبحث)
OFFER_PLATFORMS = {
    "أمازون": "Amazon.sa", "ترينديول": "Trendyol", "علي إكسبريس": "AliExpress", "نون": "Noon",
    "جرير": "Jarir", "إكسترا": "eXtra", "إيباي": "eBay", "علي بابا": "Alibaba", "نمشي": "Namshi",
    "النهدي": "Nahdi", "آيكيا": "IKEA", "لولو": "Lulu", "كارفور": "Carrefour", "6thStreet": "6thStreet",
    "مامز ورلد": "Mumzworld", "هوم سنتر": "Home Centre",
}
MAX_OFFER_PLATFORMS = int(os.environ.get("MAX_OFFER_PLATFORMS", "4"))
OFFERS_TTL = 3 * 3600  # نخزّن نتيجة كل منصة 12 ساعة عشان ما نصرف رصيد بحث على نفس المنصة كل مرة
_OFFERS_CACHE = {}
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{3,24}$")
CARD_WORDS = {
    "فيزا": ("visa", "فيزا"), "مدى": ("mada", "مدى"), "ماستركارد": ("mastercard", "ماستركارد", "ماستر كارد"),
    "أمريكان إكسبريس": ("amex", "american express"), "أبل باي": ("apple pay", "ابل باي", "آبل باي"),
    "STC Pay": ("stc pay",),
}

OFFERS_PROMPT = """تاريخ اليوم: {today}

المنتج اللي يبحث عنه المستخدم: {request}

من نتائج البحث التالية لكل منصة، استخرج أكواد الخصم الحالية وعروض الخصم الخاصة ببطاقات الدفع (فيزا، مدى، ماستركارد، أبل باي، بطاقة بنك معين...) للمتسوق في السعودية.
قواعد صارمة:
- استخدم النص المرفق فقط. ممنوع تختلق كود أو نسبة أو بنك أو تاريخ. إذا ما لقيت شي، رجّع قائمة فاضية.
- الكود لازم يكون مكتوب حرفياً في النص. عرض البطاقة لازم النص يذكر البطاقة أو البنك صراحة.
- اقبل الأكواد والعروض اللي تنطبق على المنتج نفسه، أو على فئته (مثل الإلكترونيات)، أو على كل المتجر (مثل خصم على كل الطلبات أو على بطاقة فيزا/مدى بدون تحديد فئة). تجاهل بس اللي النص يقيّده صراحة بفئة ثانية غير منتجنا (مثل أدوات مدرسية، أجهزة مطبخ، ألعاب أطفال، أزياء) أو بحدث ما يخص المنتج.
- تجاهل أي عرض انتهى قبل تاريخ اليوم، وأي كود شكله قديم أو للمستخدمين الجدد بس إلا إذا ذُكر ذلك (اكتبه في conditions).
- لكل عنصر: platform (نفس اسم المنصة المكتوب بالضبط)، code (فاضي إذا عرض بطاقة بدون كود)، discount (مثل: خصم 10%)، card (نوع البطاقة أو البنك، فاضي إذا الكود لأي بطاقة)، conditions (حد أدنى أو شروط، قصير)، expires (YYYY-MM-DD أو فاضي)، source (رابط من النتائج).
رجّع JSON فقط: {{"offers": [{{"platform": "", "code": "", "discount": "", "card": "", "conditions": "", "expires": "", "source": ""}}]}}

النتائج:
{blocks}"""


def _cards_in(text: str) -> set:
    low = text.lower()
    return {name for name, words in CARD_WORDS.items() if any(w in low for w in words)}


def validate_offers(raw_offers, texts: dict, today: str) -> dict:
    """يقبل بس العروض اللي تثبت من النص نفسه (الكود مكتوب حرفياً، والبطاقة مذكورة، والرابط من النتائج، وما انتهت)."""
    out = {}
    for o in raw_offers if isinstance(raw_offers, list) else []:
        if not isinstance(o, dict):
            continue
        plat = o.get("platform")
        if plat not in texts:
            continue
        text, urls = texts[plat]["text"], texts[plat]["urls"]
        code = (o.get("code") or "").strip()
        card = (o.get("card") or "").strip()[:40]
        if code and not (CODE_RE.match(code) and code.lower() in text.lower()):
            continue  # كود مو مكتوب في المصدر = غالباً من تأليف النموذج
        if card:
            known = _cards_in(card)
            if known:
                if not known <= _cards_in(text):
                    continue
            else:
                core = re.sub(r"(?:بطاقة|بطاقات|card|cards|بنك)", "", card, flags=re.I).strip()
                if len(core) < 3 or core.lower() not in text.lower():
                    continue
        if not code and not card:
            continue
        exp = (o.get("expires") or "").strip()
        if exp:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp) or exp < today:
                continue  # تاريخ غير مفهوم أو منتهي
        src = o.get("source") if o.get("source") in urls else ""
        out.setdefault(plat, []).append({
            "code": code, "card": card, "discount": (o.get("discount") or "").strip()[:80],
            "conditions": (o.get("conditions") or "").strip()[:100], "expires": exp, "source": src,
        })
    for plat in out:  # الأكواد أول، وبحد أقصى 3 لكل منصة
        out[plat] = sorted(out[plat], key=lambda x: 0 if x["code"] else 1)[:3]
    return out


def find_offers(platforms, llm=gemini, search=tavily, today=None, now=None, request="", info=None) -> dict:
    """يبحث عن أكواد خصم وعروض بطاقات لكل منصة (بحث واحد للمنصة، وتخزين 12 ساعة). يرجّع {المنصة: [عروض]}."""
    info = info if info is not None else {}
    info["status"] = "empty"
    today = today or datetime.now(KSA).strftime("%Y-%m-%d")
    now = now or time.time()
    plats = [p for p in dict.fromkeys(platforms) if p in OFFER_PLATFORMS][:MAX_OFFER_PLATFORMS]
    result, todo = {}, []
    for p in plats:
        hit = _OFFERS_CACHE.get((p, (request or "")[:60]))
        if hit and now - hit[0] < OFFERS_TTL:
            if hit[1]:
                result[p] = hit[1]
        else:
            todo.append(p)
    if not todo:
        info["status"] = "ok" if result else "empty"
        return result

    def _search(p):
        q = f"{OFFER_PLATFORMS[p]} كود خصم coupon code عرض بطاقة مدى فيزا خصم السعودية"
        try:
            return p, search(q, None)
        except Exception as exc:
            print(f"offers search failed ({p}): {type(exc).__name__}", file=sys.stderr)
            return p, []

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        found = list(pool.map(_search, todo))
    texts, blocks = {}, []
    for p, hits in found:
        hits = [h for h in hits if h.get("url")][:6]
        if not hits:
            _OFFERS_CACHE[(p, (request or "")[:60])] = (now, [])
            continue
        body = "\n".join(f"- {h.get('title', '')} | {(h.get('content') or '')[:600]} | {h['url']}" for h in hits)
        texts[p] = {"text": body, "urls": {h["url"] for h in hits}}
        blocks.append(f"### {p}\n{body}")
    if blocks:
        try:
            raw = llm(OFFERS_PROMPT.format(today=today, request=(request or "غير محدد")[:200], blocks="\n\n".join(blocks)))
            data = json.loads(raw) if raw.strip().startswith("{") else parse_result("<json>" + raw + "</json>")
            valid = validate_offers(data.get("offers", []), texts, today)
        except Exception as exc:
            print(f"offers extract failed: {type(exc).__name__}", file=sys.stderr)
            info["status"] = "error"
            return result  # ما نخزّن الفشل، نجرب مرة ثانية بالبحث الجاي
        for p in texts:
            _OFFERS_CACHE[(p, (request or "")[:60])] = (now, valid.get(p, []))
            if valid.get(p):
                result[p] = valid[p]
    info["status"] = "ok" if result else "empty"
    print(f"offers platforms={len(plats)} with_offers={len(result)}", flush=True)
    return result


def research(request_text: str, sources=None, llm=gemini, search=tavily, extract=tavily_extract,
             fetch=None) -> dict:
    t0 = time.time()
    today = datetime.now(KSA).strftime("%Y-%m-%d")
    terms = product_terms(request_text, llm)
    plan = plan_queries(request_text, llm, sources, terms)
    print(f"queries={len(plan)}")

    per_source = {}
    seen = set()

    def _search(item):
        name, q, domains = item
        try:
            return name, search(q, domains)
        except Exception as exc:
            print(f"search failed ({name}): {type(exc).__name__}", file=sys.stderr)
            return name, []

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as search_pool:  # 16 بحث ورا بعض كانت أبطأ جزء، والترتيب محفوظ
        search_out = list(search_pool.map(_search, plan))
    for name, hits in search_out:
        for h in hits:
            url = h.get("url")
            if url and FOREIGN_STOREFRONT_RE.search(url):
                continue  # نسخة دولة ثانية
            if url and not is_product_url(url):
                continue  # صفحة بحث أو قسم أو موقع مقارنة
            if url and url not in seen:
                seen.add(url)
                per_source.setdefault(name, []).append({
                    "source": name,
                    "title": h.get("title", ""),
                    "url": url,
                    "content": (h.get("content") or "")[:400],
                })

    # نوزّع بالتناوب بين المصادر عشان كل منصة يكون لها نصيب من الصفحات المفتوحة
    results = []
    buckets = [list(v) for v in per_source.values()]
    while any(buckets):
        for bucket in buckets:
            if bucket:
                results.append(bucket.pop(0))
    print(f"results={len(results)}")
    if not results:
        return {"options": [], "raw": "ما رجع البحث أي نتائج. جرّب تعيد صياغة الطلب."}

    # نفتح أهم صفحات النتائج ونقرأ السعر من الصفحة نفسها بدل الملخص
    try:
        pages = extract([r["url"] for r in results[:MAX_PAGES]])
    except Exception as exc:
        print(f"extract failed: {type(exc).__name__}", file=sys.stderr)
        pages = {}
    kept = []
    for r in results:
        text = pages.get(r["url"])
        if text and UNAVAILABLE_RE.search(text):
            continue  # مزاد أو نافد، ما نعرضه
        if text:
            r["page"] = price_snippets(text)
        kept.append(r)
    print(f"pages={len(pages)} dropped={len(results) - len(kept)}")
    results = kept

    system = SYSTEM_PROMPT.replace("MAX_OPTIONS", "8")
    page_text = {r["url"]: r.get("page") or r.get("content", "") for r in results}
    page_full = {u: re.sub(r"\s+", " ", t)[:20000] for u, t in pages.items()}  # نص الصفحة نفسها (مو ملخص البحث)

    # 1) مرشحين مباشرين من البيانات المنظمة في صفحات المنتجات: سعر رسمي ومتوفر، بدون ما نحتاج Gemini.
    cache = {}
    base_fetch = fetch or fetch_structured

    def cfetch(u):
        if u not in cache:
            cache[u] = base_fetch(u)
        return cache[u]

    from concurrent.futures import ThreadPoolExecutor
    pool_items = results[:DIRECT_PAGES]
    with ThreadPoolExecutor(max_workers=8) as pool:
        sds = list(pool.map(lambda r: cfetch(r["url"]), pool_items))
    direct = []
    for r, sd in zip(pool_items, sds):
        price = _sar(sd) if sd.get("price") else None
        if price is None or sd.get("available") is False:
            continue
        saudi = r.get("source") in SAUDI_SOURCES or ".sa/" in r["url"] or r["url"].rstrip("/").endswith(".sa")
        if saudi and sd.get("currency") not in (None, "", "SAR"):
            continue  # مصدر سعودي بس السعر بعملة ثانية (مثل OMR) = غالباً نسخة دولة أخرى من المتجر
        direct.append({
            "name": (sd.get("name") or r.get("title") or "")[:120],
            "price_sar": price, "url": r["url"], "platform": r.get("source", ""),
            "seller": re.sub(r"^https?://(www\.)?([^/]+).*$", r"\2", r["url"]),
            "location": "السعودية" if saudi else "خارج السعودية", "condition": "جديد",
            "vat": "غير مذكور", "shipping": "غير مذكور", "import_fees": "لا يوجد" if saudi else "محتمل",
        })
        if sd.get("used") or looks_used(direct[-1]["name"]):
            direct[-1]["condition"] = "مستعمل"
    print(f"direct={len(direct)}", flush=True)
    verified = verify_options(request_text, direct, page_text, llm, cfetch, page_full) if direct else []

    # عروض قنوات تيليجرام (أسعارها من المنشور نفسه، فما نفتح صفحة المتجر)
    for channel in CHANNELS:
        if sources is not None and f"قناة {channel}" not in sources:
            continue
        offers = channel_candidates(channel, terms)
        for o in offers:
            page_text[o["url"]] = o.pop("content")
        if offers:
            verified += verify_options(request_text, offers, page_text, llm, lambda u: {}, {})
    fetch = cfetch

    # نقسم النتائج دفعات صغيرة: الطلبات الكبيرة تطلع "النموذج مشغول" (503) كثير في الطبقة المجانية،
    # والصغيرة تمشي. ونوقف أول ما نكمل 7 خيارات متحقق منها.
    # 2) إذا ما كفّت، نخلي Gemini يستخرج من النتائج دفعات صغيرة
    seen_urls, note = {o["url"] for o in direct}, ""
    chunks = [results[k:k + CHUNK] for k in range(0, len(results), CHUNK)]

    def _prompt(chunk):
        return (
            f"تاريخ اليوم: {today}\n\nطلب الشراء:\n{request_text}\n\n"
            "نتائج البحث (استخدم هذه فقط، ولا تذكر رابط غير موجود فيها):\n"
            + json.dumps(chunk, ensure_ascii=False, indent=0)
        )

    def _ask(chunk):
        try:
            return llm(_prompt(chunk), system)
        except requests.RequestException as exc:
            return exc

    # ندفع الدفعات للنموذج على موجات متوازية (PARALLEL_CHUNKS في نفس الوقت) بدل ما ننتظر كل وحدة؛
    # والنتائج تتعالج بنفس الترتيب عشان ترتيب الأولوية بين المصادر ما يتغير.
    stop = False
    for w in range(0, len(chunks), PARALLEL_CHUNKS):
        if stop or len(verified) >= MAX_OPTIONS:
            break
        if time.time() - t0 > TIME_BUDGET and verified:
            note = "⏱ وقفت البحث الإضافي عشان ما أطوّل عليك."
            break
        wave = chunks[w:w + PARALLEL_CHUNKS]
        with ThreadPoolExecutor(max_workers=len(wave)) as llm_pool:
            raws = list(llm_pool.map(_ask, wave))
        for j, (chunk, raw) in enumerate(zip(wave, raws)):
            k = (w + j) * CHUNK
            if isinstance(raw, Exception):
                print(f"chunk {k // CHUNK} failed: {error_detail(raw)[:120]}", file=sys.stderr, flush=True)
                if not verified:
                    raise raw  # ما عندنا شي نعرضه، نخلي إعادة المحاولة العامة تتصرف
                note = "⚠️ خدمة الذكاء الاصطناعي مزدحمة الحين، فالنتائج أقل من العادة. جرّب \"3 أعد البحث\" بعد شوي."
                stop = True
                break
            result = parse_result("<json>" + raw + "</json>")
            options = result.get("options") if isinstance(result.get("options"), list) else []
            allowed = {r["url"] for r in chunk}  # نرفض أي رابط ما جا من نتائج البحث (حماية من حقن تعليمات في صفحة ويب)
            options = [o for o in options if isinstance(o, dict) and o.get("url") in allowed and o["url"] not in seen_urls]
            seen_urls.update(o["url"] for o in options)
            print(f"chunk={k // CHUNK} options={len(options)}", flush=True)
            if options:
                verified += verify_options(request_text, options, page_text, llm, fetch, page_full)
            if len(verified) >= MAX_OPTIONS:
                stop = True
                break

    before = len(verified)
    verified = [o for o in verified if not is_used_option(o)]  # المنتجات الجديدة فقط
    if before != len(verified):
        print(f"used_dropped={before - len(verified)}", flush=True)
    verified = final_review(request_text, verified, llm)  # الطبقة 3: مراجعة القائمة كاملة قبل العرض
    result = {"options": verified, "note": note, "category": terms.get("category")}
    try:  # أكواد وعروض بطاقات المنصات اللي طلعت عندنا (اختياري: لو فشل نكمل بدونه)
        info = {}
        result["offers"] = find_offers([o.get("platform") for o in verified], llm, search, request=request_text, info=info)
        result["offers_status"] = info.get("status")
    except Exception as exc:
        print(f"offers failed: {type(exc).__name__}", file=sys.stderr)
        result["offers_status"] = "error"
    return result


# ---------------------------------------------------------------- التحقق

# أسعار صرف تقريبية للتحويل لما الصفحة تعرض عملة غير الريال
CURRENCY_TO_SAR = {"SAR": 1.0, "USD": 3.75, "AED": 1.02, "KWD": 12.2, "QAR": 1.03, "BHD": 9.95,
                   "OMR": 9.74, "EUR": 4.05, "GBP": 4.75, "CNY": 0.52, "TRY": 0.11}

# كلمات تدل إن المنتج قطعة أو مستهلكات مو الجهاز الكامل
PART_WORDS = ["شمعات", "شمعة", "خرطوش", "فلاتر بديلة", "طقم فلاتر", "طقم شمعات", "قطع غيار", "قطعة غيار",
              "بيت فلتر", "replacement", "cartridge", "refill", "spare part", "filter set", "housing only"]

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/130.0 Safari/537.36",
    "Accept-Language": "ar-SA,ar;q=0.9,en;q=0.8",
}

VERIFY_PROMPT = """طلب الشراء: {request}

تحت قائمة منتجات مرشحة مع نص من صفحاتها. لكل منتج قرر بصرامة:
- complete: هل هو الجهاز/المنتج الكامل نفسه المطلوب؟ (false إذا كان قطع غيار، شمعات، فلاتر بديلة، ملحقات، هيكل لحاله، أو طقم مستهلكات)
- matches: false إذا الطلب يحدد ماركة أو موديل والمنتج ماركة ثانية أو بدون ماركة (OEM / ODM / generic / compatible). وكذلك false إذا الاسم أو الصفحة تذكر رقم يخالف الطلب صراحة (مثلاً مرحلتين بدل 3، أو 10 انش بدل 20). إذا المواصفة غير مذكورة اعتبرها true.
- condition: "جديد" أو "مستعمل" حسب الصفحة (إعلانات حراج غالباً مستعمل إلا إذا مكتوب جديد).
- genuine: false إذا الصفحة تقول إنه تقليد أو "طبق الأصل" أو "هاي كوبي" أو "ماستر كوبي"، أو إذا السعر أقل بكثير من سعر السوق المعروف لماركة أصلية (مثلاً سماعة أبل أصلية بأقل من نص سعرها). غير كذا true.
- opinion: سطر واحد قصير بالسعودي، رأي استشاري بحت عن ميزة المنتج أو سعره، بدون توصية.
رجّع JSON فقط: {{"checks": [{{"i": 0, "complete": true, "matches": true, "genuine": true, "opinion": "..."}}]}}

المنتجات:
{items}"""


def _num(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _find_product(node):
    """يدور على كائن Product داخل JSON-LD."""
    if isinstance(node, list):
        for n in node:
            p = _find_product(n)
            if p:
                return p
    elif isinstance(node, dict):
        t = node.get("@type")
        if t == "Product" or (isinstance(t, list) and "Product" in t):
            return node
        for key in ("@graph", "mainEntity", "itemListElement", "item"):
            if key in node:
                p = _find_product(node[key])
                if p:
                    return p
    return None


def parse_structured_price(html: str) -> dict:
    """السعر الرسمي للمنتج من البيانات المنظمة في الصفحة (JSON-LD أو وسوم meta)."""
    out = {}
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            product = _find_product(json.loads(block.strip()))
        except (json.JSONDecodeError, ValueError):
            continue
        if not product:
            continue
        offers = product.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        price = _num(offers.get("price") or offers.get("lowPrice"))
        if price:
            out = {
                "price": price,
                "currency": (offers.get("priceCurrency") or "").upper(),
                "available": None,
                "name": product.get("name", ""),
            }
            avail = str(offers.get("availability", "")).lower()
            if avail:
                out["available"] = "instock" in avail or "limitedavailability" in avail or "preorder" in avail
            cond = str(offers.get("itemCondition", "")).lower()
            if any(w in cond for w in ("used", "refurb", "damaged")):
                out["used"] = True
            return out
    m = re.search(r'(?:product:price:amount|og:price:amount|itemprop=["\']price["\'])[^>]*content=["\']([\d.,]+)', html, re.I) \
        or re.search(r'content=["\']([\d.,]+)["\'][^>]*(?:product:price:amount|og:price:amount)', html, re.I)
    if m and _num(m.group(1)):
        cur = re.search(r'(?:product:price:currency|og:price:currency|itemprop=["\']priceCurrency["\'])[^>]*content=["\']([A-Za-z]{3})', html, re.I)
        out = {"price": _num(m.group(1)), "currency": (cur.group(1) if cur else "").upper(), "available": None, "name": ""}
    return out


USED_RE = re.compile(r"(?<!غير )(?<!غير\s)(?:مستعمل|مُستخدم|مستخدم|مجدد|مجدّد|مرمّم|used|refurbished|renewed|pre-?owned|open box)", re.I)


def looks_used(*texts) -> bool:
    return any(t and USED_RE.search(str(t)) for t in texts)


MAX_PAGE_BYTES = 2_000_000


def is_public_url(url: str) -> bool:
    """http/https فقط، وعنوان الخادم لازم يكون عام (يمنع 127.0.0.1 و 169.254.169.254 والشبكات الداخلية)."""
    import ipaddress
    import socket
    from urllib.parse import urlparse
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        port = p.port or (443 if p.scheme == "https" else 80)
        infos = socket.getaddrinfo(p.hostname, port, proto=socket.IPPROTO_TCP)
        return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)
    except Exception:
        return False


def safe_get(url: str, timeout: int = 15, hops: int = 4):
    """GET بدون تتبع تحويلات تلقائي: نتحقق من كل قفزة، ونقرأ حد أقصى 2MB. يرجع (status, bytes, encoding) أو None."""
    from urllib.parse import urljoin
    for _ in range(hops):
        if not is_public_url(url):
            return None
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=timeout, allow_redirects=False, stream=True)
        try:
            loc = r.headers.get("Location")
            if r.status_code in (301, 302, 303, 307, 308) and loc:
                url = urljoin(url, loc)
                continue
            body = b""
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) >= MAX_PAGE_BYTES:
                    break
            return r.status_code, body, r.encoding
        finally:
            r.close()
    return None


def fetch_structured(url: str) -> dict:
    try:
        got = safe_get(url)
        if not got or got[0] != 200:
            return {}
        status, body, enc = got
        if not enc or enc.lower() in ("iso-8859-1", "latin-1", "ascii"):
            enc = "utf-8"  # بعض المواقع ما تحدد الترميز، فيطلع العربي رموز غريبة
        return parse_structured_price(body.decode(enc, errors="replace"))
    except (requests.RequestException, LookupError):
        return {}


def price_in_text(price, text: str) -> bool:
    """هل الرقم مكتوب فعلاً في نص الصفحة؟ (يمنع الأسعار التقديرية أو المختلقة)"""
    if not isinstance(price, (int, float)) or not text:
        return False
    digits = re.sub(r"[,\u066c\s]", "", (text or "").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
    whole = str(int(price))
    return re.search(rf"(?<!\d){whole}(?:\.\d+)?(?!\d)", digits) is not None


KNOCKOFF_RE = re.compile(
    r"\b(oem|odm|generic|compatible|replica|copy|clone|for airpods|like airpods)\b|تقليد|كوبي|طبق الأصل|متوافق مع|شبيه",
    re.I,
)


def is_knockoff(name: str, request_text: str) -> bool:
    """منتج بدون ماركة أو تقليد، والمستخدم ما طلب كذا."""
    return bool(KNOCKOFF_RE.search(name or "")) and not KNOCKOFF_RE.search(request_text or "")


def is_part(name: str, request_text: str) -> bool:
    name, req = (name or "").lower(), request_text.lower()
    return any(w in name and w not in req for w in PART_WORDS)


def verify_options(request_text, options, page_text, llm=gemini, fetch=None, page_full=None) -> list:
    page_full = page_full or {}
    fetch = fetch or fetch_structured
    # 1) استبعاد القطع والمستهلكات من الاسم
    before = len(options)
    options = [o for o in options if isinstance(o, dict) and not is_part(o.get("name", ""), request_text)
               and not is_knockoff(o.get("name", ""), request_text) and is_product_url(o.get("url", ""))]
    print(f"llm_options={before} after_parts={len(options)}")

    # 2) السعر والتوفر من بيانات الصفحة الرسمية بدل تقدير النموذج
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        structured = list(pool.map(lambda o: fetch(o["url"]) if o.get("url") else {}, options))
    checked, oos, unpriced = [], 0, 0
    for o, sd in zip(options, structured):
        if sd.get("available") is False:
            oos += 1
            continue  # نافد حسب الصفحة
        in_page = price_in_text(o.get("price_sar"), page_full.get(o.get("url"), ""))
        if not sd.get("price") and not in_page and not price_in_text(o.get("price_sar"), page_text.get(o.get("url"), "")):
            unpriced += 1
            continue  # سعر ما نقدر نتحقق منه ولا هو مكتوب في الصفحة = ممكن يكون تقدير، نستبعده
        if not sd.get("price") and in_page:
            o["price_verified"] = True  # الرقم مكتوب في نص صفحة المنتج اللي فتحناها
        if sd.get("price"):
            cur = sd.get("currency") or "SAR"
            rate = CURRENCY_TO_SAR.get(cur)
            if rate:
                o["price_sar"] = round(sd["price"] * rate, 2)
                o["price_verified"] = True
                # ملاحظة النموذج عن السعر ما تعود صحيحة بعد ما أخذنا السعر الرسمي من الصفحة
                o["price_note"] = f"تقريبي من {sd['price']:g} {cur}" if cur != "SAR" else ""
        if looks_used(o.get("price_note"), o.get("name"), o.get("specs")):
            o["condition"] = "مستعمل"  # النموذج أحياناً يكتب «مستعمل» في الملاحظة ويترك الحالة «جديد»
        checked.append(o)

    # 3) مراجعة ثانية: الجهاز كامل ويطابق المواصفات؟
    if checked:
        items = "\n".join(
            f"[{i}] {o.get('name', '')} | {o.get('specs', '')} | السعر {o.get('price_sar')} ريال | {page_text.get(o.get('url'), '')[:700]}"
            for i, o in enumerate(checked)
        )
        try:
            raw = llm(VERIFY_PROMPT.format(request=request_text, items=items))
            data = json.loads(raw) if raw.strip().startswith("{") else parse_result("<json>" + raw + "</json>")
            verdict = {c.get("i"): c for c in data.get("checks", []) if isinstance(c, dict)}
            if verdict:
                for i, o in enumerate(checked):
                    if not o.get("opinion") and isinstance(verdict.get(i, {}).get("opinion"), str):
                        o["opinion"] = verdict[i]["opinion"].strip()
                    if verdict.get(i, {}).get("condition") in ("جديد", "مستعمل") and o.get("condition") != "مستعمل":
                        o["condition"] = verdict[i]["condition"]  # ما نرجّع «جديد» لمنتج اكتشفنا إنه مستعمل
                checked = [o for i, o in enumerate(checked)
                           if verdict.get(i, {}).get("complete") and verdict.get(i, {}).get("matches")
                           and verdict.get(i, {}).get("genuine", True) is not False]
        except Exception as exc:  # لو فشلت المراجعة نكمل بالموجود
            print(f"verify failed: {type(exc).__name__}", file=sys.stderr)
    print(f"candidates={len(options)} oos={oos} unpriced={unpriced} verified={len(checked)}")
    return checked


def parse_result(text: str) -> dict:
    candidates = []
    for pat in (r"<json>\s*(.*?)\s*</json>", r"```(?:json)?\s*(.*?)\s*```"):
        candidates += re.findall(pat, text, re.S)
    if "{" in text:
        candidates.append(text[text.index("{"):text.rindex("}") + 1])
    for c in candidates:
        c = re.sub(r"^```(?:json)?|```$", "", c.strip()).strip()
        try:
            data = json.loads(c)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            data.setdefault("options", [])
            return data
    return {"options": [], "raw": text.strip()}


# ---------------------------------------------------------------- التقرير

FINAL_REVIEW_PROMPT = """طلب الشراء: {request}

هذي القائمة النهائية قبل ما نعرضها على المستخدم (كل خيار عدّى مراجعتين). راجعها كقائمة وحدة، وقارن الخيارات ببعض:
- keep=false إذا الخيار يبدو غلط مقارنة بالباقي: سعره أقل بكثير من الباقي بشكل مشبوه (ملحق أو قطعة أو موديل أضعف أو تقليد)، أو مواصفاته أو ماركته تخالف الطلب، أو هو نفس منتج خيار ثاني بنفس المتجر (تكرار).
- لا تحذف خيار بس لأنه غالي أو لأن ما فيه رأي. الحذف للأخطاء الواضحة فقط.
- reason: كلمات قليلة بالسعودي تشرح السبب إذا keep=false.
رجّع JSON فقط: {{"checks": [{{"i": 0, "keep": true, "reason": ""}}]}}

الخيارات:
{items}"""


def price_outliers(options: list, ratio: float = 0.3) -> set:
    """فهارس الخيارات اللي سعرها أقل من نسبة من الوسيط (غالباً ملحق أو منتج غلط)، بشرط وجود 4 خيارات فأكثر."""
    prices = sorted(o["price_sar"] for o in options if isinstance(o.get("price_sar"), (int, float)))
    if len(prices) < 4:
        return set()
    median = prices[len(prices) // 2]
    return {i for i, o in enumerate(options)
            if isinstance(o.get("price_sar"), (int, float)) and o["price_sar"] < median * ratio}


def final_review(request_text, options, llm=gemini) -> list:
    """الطبقة الثالثة: مراجعة القائمة النهائية كاملة قبل العرض. لو فشلت نعرض القائمة كما هي."""
    if len(options) < 2:
        return options
    drop = price_outliers(options)  # قاعدة حسابية ثابتة، ما تعتمد على النموذج
    items = "\n".join(
        f"[{i}] {o.get('name', '')} | {o.get('platform', '')} | {o.get('price_sar')} ريال | {o.get('specs', '')}"
        for i, o in enumerate(options))
    try:
        raw = llm(FINAL_REVIEW_PROMPT.format(request=request_text, items=items))
        data = json.loads(raw) if raw.strip().startswith("{") else parse_result("<json>" + raw + "</json>")
        for c in data.get("checks", []):
            if isinstance(c, dict) and c.get("keep") is False and isinstance(c.get("i"), int):
                drop.add(c["i"])
    except Exception as exc:
        print(f"final review failed: {type(exc).__name__}", file=sys.stderr)
    kept = [o for i, o in enumerate(options) if i not in drop]
    print(f"final_review in={len(options)} dropped={len(options) - len(kept)}")
    return kept or options  # ما نرجّع قائمة فاضية بسبب المراجعة لحالها


def _price_key(opt):
    p = opt.get("price_sar")
    return p if isinstance(p, (int, float)) else float("inf")


def is_used_option(o: dict) -> bool:
    return o.get("condition") == "مستعمل" or looks_used(o.get("name"), o.get("price_note"))


def display_options(result: dict) -> list:
    """الخيارات بنفس الترتيب والترقيم اللي يشوفه المستخدم."""
    # بدون سعر = مو قابل للشراء الفوري، والمستعمل مستبعد (المنتجات الجديدة فقط)
    options = [o for o in result.get("options", []) if isinstance(o.get("price_sar"), (int, float))
               and not is_used_option(o)]
    out, seen = [], set()
    for o in sorted(options, key=_price_key):
        # نفس المنتج بنفس السعر في نفس المنصة (روابط مختلفة) = تكرار
        key = (o.get("platform", ""), round(o["price_sar"]))
        if key in seen or o.get("url") in {x.get("url") for x in out}:
            continue
        seen.add(key)
        out.append(o)
    return out[:MAX_OPTIONS]


BUDGET_RE = re.compile(
    r"ميزاني|(?:حدود|بحدود|اقل من|أقل من|تحت|لين|الى|إلى|max|under)\s*[\d٠-٩]|[\d٠-٩][\d٠-٩,.]*\s*(?:ألف\s*|الف\s*)?(?:ريال|ر\.?\s?س|sar|sr)\b",
    re.I)


def has_budget(request_text: str) -> bool:
    """هل ذكر المستخدم ميزانية في طلبه؟ (عشان ما نعرض «فوق الميزانية» وهو ما حدد وحدة)."""
    return bool(BUDGET_RE.search((request_text or "").translate(AR_DIGITS)))


NUM_EMOJI = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
DIVIDER = "┈┈┈┈┈┈┈┈┈┈┈┈"


def _known(v) -> bool:
    return bool(v) and str(v).strip() not in ("غير مذكور", "-", "null", "None")


# سعر الوحدة (كيلو / لتر / حبة): عشان تقارن الأحجام المختلفة ببعض
UNIT_PRICE_CATEGORIES = {"grocery", "beauty_health", "baby", "other"}  # الأجهزة لا: «غسالة 8 كيلو» سعة مو وزن
_N = r"(\d+(?:\.\d+)?)"
_PACK_UNITS = [  # (البعد، المعامل، النمط)
    ("كيلو", 1.0, r"(?:كجم|كغم|كغ|كيلو\s?جرام|كيلو\s?غرام|كيلو|kgs?|kilos?)"),
    ("كيلو", 0.001, r"(?:جرام|غرام|جم|غم|grams?|gms?|gr|g)"),
    ("لتر", 1.0, r"(?:لتر|ليتر|liters?|litres?|ltr|l)"),
    ("لتر", 0.001, r"(?:ملليلتر|مليلتر|ملي|مل|ml)"),
    ("حبة", 1.0, r"(?:حبات|حبة|حبه|قطعة|قطع|كبسولات|كبسولة|حفاضة|حفاض|منديل|pcs|pieces?|capsules?|count|ct|wipes|diapers)"),
]
_TIMES = r"[x×*✕]"
_PACK_RES = [(dim, k, re.compile(
    rf"(?:(?<![\d.])(?P<pre>\d{{1,3}})\s*{_TIMES}\s*)?(?<![\d.\w]){_N}\s*{unit}(?![A-Za-z\u0621-\u064a])"
    rf"(?:\s*{_TIMES}\s*(?P<post>\d{{1,3}})(?![\d.]))?", re.I)) for dim, k, unit in _PACK_UNITS]
# «لين 22 كجم» و «9-14 كجم» و «11+ كجم» = وزن الطفل أو قدرة التحمل، مو وزن المنتج
_NOT_PACK_RE = re.compile(r"(?:up to|upto|max|حتى|لين|لحد|يتحمل|إلى|الى)\s*\d+(?:\.\d+)?\s*\S+|\d+(?:\.\d+)?\s*(?:-|–|~|to)\s*\d+(?:\.\d+)?\s*\S+"
                          r"|\d+\s*\+\s*\S+", re.I)
_PACK_OF_RE = re.compile(r"(?:pack of|عبوة من|طقم من|كرتون من|عدد)\s*(\d{1,3})(?![\d.])", re.I)


def parse_pack(name: str):
    """حجم العبوة من اسم المنتج: (الكمية، البعد) أو None إذا ما هو واضح. ما نخمّن: أي غموض = None."""
    text = (name or "").translate(AR_DIGITS).replace("٫", ".")
    text = _NOT_PACK_RE.sub(" ", text)
    found = {}
    for dim, k, rx in _PACK_RES:
        for m in rx.finditer(text):
            size = float(m.group(2)) * k
            mult = int(m.group("pre") or 1) * int(m.group("post") or 1)
            if size <= 0 or mult <= 0 or (dim == "كيلو" and k < 1 and float(m.group(2)) < 10):
                continue  # «5G» شبكة مو 5 جرام
            found.setdefault(dim, set()).add((size, mult))
    measured = [d for d in ("كيلو", "لتر") if d in found]
    if len(measured) > 1:
        return None
    if measured:
        if len(found[measured[0]]) != 1:
            return None  # أكثر من حجم في نفس الاسم
        size, mult = next(iter(found[measured[0]]))
        counts = {int(x) for x in _PACK_OF_RE.findall(text)} if mult == 1 else set()
        if len(counts) > 1 or ("حبة" in found and mult == 1 and not counts):
            return None  # «1 لتر 12 حبة»: ما نعرف الوزن للحبة أو للكل
        return size * mult * (counts.pop() if counts else 1), measured[0]
    if len(found.get("حبة", ())) == 1:
        size, mult = next(iter(found["حبة"]))
        if any(int(x) != size for x in _PACK_OF_RE.findall(text)):
            return None  # «200 منديل عدد 10»: ما نعرف العدد للعلبة أو للكل
        return (size * mult, "حبة") if size * mult > 1 else None
    return None


def unit_prices(options: list, category) -> dict:
    """{فهرس الخيار: (سعر الوحدة، البعد، هل هو الأوفر)} للتصنيفات اللي تنفع فيها المقارنة بالحجم."""
    if category not in UNIT_PRICE_CATEGORIES:
        return {}
    packs = {}
    for i, o in enumerate(options):
        pack = parse_pack(o.get("name", ""))
        if pack:
            packs[i] = (o["price_sar"] / pack[0], pack[1], pack[0])
    out = {i: (p, dim, False) for i, (p, dim, _) in packs.items()}
    for dim in {d for _, d, _ in packs.values()}:
        same = {i: v for i, v in packs.items() if v[1] == dim}
        if len(same) > 1 and len({round(v[2], 4) for v in same.values()}) > 1:  # أحجام مختلفة فعلاً
            best = min(same, key=lambda i: same[i][0])
            out[best] = (same[best][0], dim, True)
    return out


def format_report(request_text: str, result: dict) -> str:
    options = display_options(result)
    lines = [f"🔎 {request_text[:150]}"]
    if not options:
        lines += ["", "ما لقيت منتجات متوفرة بسعر شراء فوري تطابق طلبك."]
        if result.get("note"):
            lines += ["", result["note"]]
        return "\n".join(lines)

    budget = has_budget(request_text)
    prices = [o["price_sar"] for o in options]
    n = len(options)
    summary = "📊 " + ("خيار واحد" if n == 1 else "خيارين" if n == 2 else f"{n} خيارات")
    if len(options) > 1:
        summary += f" | من {min(prices):g} إلى {max(prices):g} ريال"
    lines += [summary, DIVIDER]

    # شارة «الأرخص» لأرخص منتج جديد (المستعمل ما ياخذها إلا إذا المستخدم طلب مستعمل أو كلهم مستعمل)
    wants_used = looks_used(request_text)
    best_i = next((k for k, x in enumerate(options, 1) if wants_used or x.get("condition") != "مستعمل"), 0)
    units = unit_prices(options, result.get("category"))
    for i, o in enumerate(options, 1):
        num = NUM_EMOJI[i - 1] if i <= len(NUM_EMOJI) else f"{i})"
        lines.append(f"{num} {o.get('name', 'بدون اسم')}")
        tag = "  🏆 الأرخص" if len(options) > 1 and i == best_i else ""
        mark = "✅ سعر من الصفحة" if o.get("price_verified") else "⚠️ تأكد من السعر في الرابط"
        pn = o.get("price_note") or ""
        if "ميزاني" in pn and not budget:
            pn = ""  # المستخدم ما حدد ميزانية، فملاحظة «فوق الميزانية» من النموذج غلط
        note = f" ({pn})" if pn else ""
        lines.append(f"💰 السعر: {o['price_sar']:g} ريال{note}{tag}")
        lines.append(f"    {mark}")
        if i - 1 in units:
            unit, dim, best = units[i - 1]
            lines.append(f"⚖️ سعر ال{dim}: {round(unit, 2):g} ريال" + ("  🥇 الأوفر بالحجم" if best else ""))
        parts = [o.get("platform"), o.get("seller"), o.get("location"), o.get("condition")]
        shop = " · ".join(x for i, x in enumerate(parts) if _known(x) and x not in parts[:i])
        if shop:
            lines.append(f"🏪 {shop}")
        # كل بند في سطر مستقل بترتيب ثابت: السعر ثم الضريبة ثم الشحن ثم الجمارك
        lines.append(f"🧾 الضريبة: {o['vat'] if _known(o.get('vat')) else 'غير مذكورة'}")
        lines.append(f"🚚 الشحن: {o['shipping'] if _known(o.get('shipping')) else 'غير مذكور'}")
        if _known(o.get("import_fees")):
            lines.append(f"🛃 الجمارك: {o['import_fees']}")
        if o.get("specs"):
            lines.append(f"📋 {o['specs']}")
        if o.get("coupon"):
            lines.append(f"🎟 كود الخصم: {o['coupon']}")
        if o.get("opinion"):
            lines.append(f"💬 {o['opinion']}")
        if o.get("post"):
            lines.append(f"📝 {o['post']}")
        if o.get("url"):
            lines.append(f"🔗 {o['url']}")
        lines.append(DIVIDER)

    offers = result.get("offers") or {}
    shown = [p for p in dict.fromkeys(o.get("platform") for o in options) if offers.get(p)]
    if shown:
        lines.append("🎟 أكواد الخصم وعروض البطاقات")
        for p in shown:
            lines.append(f"▪️ {p}")
            for x in offers[p]:
                if x["code"]:
                    row = f"   الكود: {x['code']}"
                    if x["card"]:
                        row += f" (يشتغل مع {x['card']})"
                else:
                    row = f"   💳 {x['card']}"
                if x["discount"]:
                    row += f" - {x['discount']}"
                lines.append(row)
                extra = " | ".join(t for t in (x["conditions"], f"ينتهي {x['expires']}" if x["expires"] else "") if t)
                if extra:
                    lines.append(f"   ↳ {extra}")
        lines.append("⚠️ العروض من مواقع البحث وتتغير بسرعة؛ تأكد من الكود والشروط وتاريخ الانتهاء عند الدفع.")
        lines.append(DIVIDER)
    elif result.get("offers_status") == "empty":
        lines += ["🎟 ما لقيت أكواد أو عروض بطاقات حالية تنطبق على هالمنتج.", DIVIDER]
    elif result.get("offers_status") == "error":
        lines += ["🎟 تعذر البحث عن الأكواد الحين (ضغط على الخدمة). أعد البحث بعد شوي.", DIVIDER]
    if result.get("note"):
        lines.append(result["note"])
    lines.append("📌 للمراقبة: أرسل «راقب» ورقم الخيار، مثل: راقب 1")
    return "\n".join(lines).strip()


# ---------------------------------------------------------------- مراقبة الأسعار

STATE_FILE = os.environ.get("STATE_FILE", "state/state.enc")
LEGACY_STATE_FILE = "state/state.json"  # الصيغة القديمة غير المشفرة
WATCH_EVERY = timedelta(hours=int(os.environ.get("WATCH_EVERY_HOURS", "24")))
MAX_WATCHES = 30

WATCH_RE = re.compile(r"^(?:راقب|تابع)\s*(\d+)$")
TARGET_WATCH_RE = re.compile(
    r"^(?:راقب|تابع)\s*(\d+)\s*(?:تحت|اقل من|أقل من|بسعر|لين|على|إذا وصل|اذا وصل)\s*(\d[\d,]*(?:\.\d+)?)\s*(?:ريال|ر\.?س)?$")
WATCH_ALL_RE = re.compile(r"^(?:راقب|تابع)\s*(?:الكل|كلها|كل المتاجر|كل الخيارات)$")
TARGET_RE = re.compile(r"^(?:هدف|الهدف)\s*(\d+)(?:\s+(\d[\d,]*(?:\.\d+)?))?\s*(?:ريال|ر\.?س)?$")
HISTORY_RE = re.compile(r"^(?:سجل|السجل)\s*(\d+)$")
HISTORY_MAX = 120  # عدد القراءات المحفوظة لكل منتج
UNWATCH_RE = re.compile(r"^(?:الغ|ألغ|الغاء|إلغاء|احذف|وقف)\s*(?:مراقبة)?\s*(\d+)$")
LIST_WORDS = {"المراقبة", "مراقبة", "قائمتي", "قائمة المراقبة", "/watch"}


def _fernet():
    """مفتاح التشفير مشتق من توكن البوت (سر موجود أصلاً)، فما نحتاج سر جديد."""
    import base64
    import hashlib
    from cryptography.fernet import Fernet, MultiFernet
    keys = []
    # STATE_KEY (سر مستقل) أولاً للتشفير، وتوكن البوت يبقى للفك فقط عشان الترحيل ما يضيّع الحالة
    for secret in (os.environ.get("STATE_KEY"), os.environ.get("TELEGRAM_BOT_TOKEN")):
        if secret:
            keys.append(Fernet(base64.urlsafe_b64encode(hashlib.sha256(("pricing-agent-state:" + secret).encode()).digest())))
    if not keys:
        return None
    return MultiFernet(keys) if len(keys) > 1 else keys[0]


STATE_LOAD_FAILED = False


def load_state(path=None) -> dict:
    global STATE_LOAD_FAILED
    STATE_LOAD_FAILED = False
    path = path or STATE_FILE
    state = {}
    try:
        with open(path, "rb") as f:
            blob = f.read()
        f_ = _fernet()
        state = json.loads(f_.decrypt(blob) if f_ else blob)
    except FileNotFoundError:
        try:  # ترحيل من الملف القديم غير المشفر
            with open(LEGACY_STATE_FILE, encoding="utf-8") as f:
                state = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            state = {}
    except Exception as exc:
        print(f"state unreadable ({type(exc).__name__}), starting fresh", file=sys.stderr)
        STATE_LOAD_FAILED = True
        try:  # نحفظ نسخة قبل ما الحفظ التالي يكتب فوقه
            import shutil
            if not os.path.exists(path + ".bak"):
                shutil.copyfile(path, path + ".bak")
        except OSError:
            pass
        state = {}
    return normalize_state(state)


def save_state(state: dict, path=None):
    path = path or STATE_FILE
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    data = json.dumps(state, ensure_ascii=False).encode()
    f_ = _fernet()
    with open(path, "wb") as f:
        f.write(f_.encrypt(data) if f_ else data)
    if os.path.exists(LEGACY_STATE_FILE) and os.path.abspath(path) != os.path.abspath(LEGACY_STATE_FILE):
        os.remove(LEGACY_STATE_FILE)  # ما نخلي نسخة مكشوفة


def normalize_state(state: dict, admin: str = None) -> dict:
    state.setdefault("users", {})
    state.setdefault("pending", [])
    state.setdefault("usage", {})
    # ترحيل الصيغة القديمة (مستخدم واحد) لحساب المدير
    legacy = {k: state.pop(k) for k in ("last_report", "watches", "mode", "last_request", "sources") if k in state}
    if legacy:
        admin = admin or os.environ.get("TELEGRAM_CHAT_ID", "admin")
        state["users"].setdefault(admin, {"name": "المدير"}).update(legacy)
    return state


def user_state(state: dict, chat_id: str, name: str = "") -> dict:
    u = state["users"].setdefault(str(chat_id), {"name": name})
    u.setdefault("last_report", [])
    u.setdefault("watches", [])
    return u


def _now():
    return datetime.now(KSA)


def _sar(sd: dict):
    rate = CURRENCY_TO_SAR.get((sd.get("currency") or "SAR").upper())
    return round(sd["price"] * rate, 2) if rate and sd.get("price") else None


def short_id(text: str) -> str:
    import hashlib
    return hashlib.sha1(text.encode()).hexdigest()[:8]


def watch_id(w: dict) -> str:
    """معرّف ثابت للمراقبة، عشان زر رسالة قديمة ما يلغي منتج ثاني إذا تغيّر الترتيب."""
    return w.get("id") or short_id(w["url"])


def store_name(url: str) -> str:
    return re.sub(r"^https?://(?:www\.)?([^/]+).*$", r"\1", url or "")


def record_price(w: dict, price: float, now=None):
    """يضيف قراءة للسجل: قراءة وحدة باليوم إذا السعر ما تغيّر."""
    day = (now or _now()).strftime("%Y-%m-%d")
    hist = w.setdefault("history", [])
    if hist and hist[-1][0] == day and hist[-1][1] == price:
        return
    hist.append([day, price])
    if len(hist) > HISTORY_MAX:
        low = min(range(len(hist)), key=lambda i: hist[i][1])  # أقل سعر ما ينحذف أبداً
        del hist[0 if low != 0 else 1]


def seed_history(w: dict):
    """المراقبات القديمة ما لها سجل: نبدأ من آخر سعر نعرفه."""
    if not w.get("history"):
        w["history"] = [[(w.get("last_checked") or w.get("added") or _now().isoformat())[:10], w["price_sar"]]]


def add_watch(tg, state, n: int, fetch=None, target=None) -> str:
    fetch = fetch or fetch_structured
    report = state["last_report"]
    if not 1 <= n <= len(report):
        return f"ما فيه خيار رقم {n} في آخر تقرير." if report else "ما فيه تقرير سابق. أرسل طلب بحث أول."
    item = report[n - 1]
    for i, w in enumerate(state["watches"], 1):
        if w["url"] == item["url"] and not w.get("stores"):
            if target is not None:
                return set_target(state, i, target)
            return f"الخيار {n} تحت المراقبة من قبل."
    if len(state["watches"]) >= MAX_WATCHES:
        return f"وصلت الحد ({MAX_WATCHES} منتج). ألغِ مراقبة وحدة أول."
    sd = fetch(item["url"])
    price = _sar(sd)
    if price is None:
        return (f"ما أقدر أراقب الخيار {n}، لأن صفحته ما تعطي سعر قابل للقراءة الآلية.\n"
                f"{item['url']}")
    w = {
        "name": item["name"], "url": item["url"], "price_sar": price,
        "available": sd.get("available"), "added": _now().isoformat(),
        "last_checked": _now().isoformat(), "fails": 0,
    }
    record_price(w, price)
    state["watches"].append(w)
    text = f"✅ صار تحت المراقبة: {item['name']}\nالسعر الحالي {price:g} ريال."
    if target is not None:
        return text + "\n" + set_target(state, len(state["watches"]), target)
    return text + " بنبهك إذا نزل السعر أو رجع متوفر."


def _read_stores(stores: list, fetch) -> None:
    """يقرأ أسعار متاجر المراقبة الجماعية بالتوازي ويحدّثها في مكانها."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        for st, sd in zip(stores, pool.map(lambda x: fetch(x["url"]), stores)):
            price = _sar(sd)
            if price is None:
                st["fails"] = st.get("fails", 0) + 1  # نبقي آخر سعر معروف، عشان خطأ مؤقت ما يطلع «نزول» وهمي
                continue
            st.update({"price_sar": price, "available": sd.get("available"), "fails": 0})


def _best_store(stores: list):
    live = [x for x in stores if x.get("price_sar") and x.get("available") is not False and x.get("fails", 0) < 3]
    return min(live, key=lambda x: x["price_sar"]) if live else None


def add_group_watch(state, fetch=None) -> str:
    """يراقب نفس المنتج في كل متاجر آخر تقرير، وينبه بأرخص واحد. تنحسب مراقبة وحدة."""
    fetch = fetch or fetch_structured
    report = [r for r in state["last_report"] if r.get("url")]
    if len(report) < 2:
        return "أحتاج تقرير فيه خيارين أو أكثر عشان أراقب كل المتاجر. أرسل طلب بحث أول."
    gid = short_id("|".join(sorted(r["url"] for r in report)))
    if any(watch_id(w) == gid for w in state["watches"]):
        return "كل متاجر هذا التقرير تحت المراقبة من قبل."
    if len(state["watches"]) >= MAX_WATCHES:
        return f"وصلت الحد ({MAX_WATCHES} منتج). ألغِ مراقبة وحدة أول."
    stores = [{"name": r["name"], "url": r["url"]} for r in report]
    _read_stores(stores, fetch)
    stores = [x for x in stores if x.get("price_sar")]
    best = _best_store(stores)
    if len(stores) < 2 or not best:
        return ("ما أقدر أراقب المنتج في أكثر من متجر، لأن صفحات أغلب المتاجر ما تعطي سعر قابل للقراءة الآلية.\n"
                "جرّب تراقب خيار واحد، مثل: راقب 1")
    w = {"id": gid, "name": (state.get("last_request") or best["name"])[:80], "url": best["url"],
         "price_sar": best["price_sar"], "available": True, "stores": stores,
         "added": _now().isoformat(), "last_checked": _now().isoformat(), "fails": 0}
    record_price(w, best["price_sar"])
    state["watches"].append(w)
    return (f"✅ أراقب «{w['name']}» في {len(stores)} من {len(report)} خيارات.\n"
            f"أرخص سعر الحين {best['price_sar']:g} ريال من {store_name(best['url'])}. بنبهك إذا نزل أرخص سعر في أي واحد منها.")


def set_target(state, n: int, target: float) -> str:
    if not 1 <= n <= len(state["watches"]):
        return f"ما فيه رقم {n} في قائمة المراقبة."
    w = state["watches"][n - 1]
    if not target:
        w.pop("target", None)
        return f"شلت السعر المستهدف من: {w['name']}\nبنبهك عند أي نزول."
    if w["price_sar"] <= target and w.get("available") is not False:
        return f"سعره الحين {w['price_sar']:g} ريال، يعني أصلاً ما يتعدى {target:g}. اختر سعر أقل منه."
    w["target"] = target
    return f"🎯 تم: ما أنبهك على سعر {w['name']} إلا إذا وصل {target:g} ريال أو أقل (سعره الحين {w['price_sar']:g})."


SPARK = "▁▂▃▄▅▆▇█"


def sparkline(values: list) -> str:
    lo, hi = min(values), max(values)
    if hi == lo:
        return SPARK[3] * len(values)
    return "".join(SPARK[round((v - lo) / (hi - lo) * (len(SPARK) - 1))] for v in values)


def history_text(state, n: int) -> str:
    if not 1 <= n <= len(state["watches"]):
        return f"ما فيه رقم {n} في قائمة المراقبة."
    w = state["watches"][n - 1]
    seed_history(w)
    hist = w["history"]
    prices = [p for _, p in hist]
    low = min(hist, key=lambda h: h[1])
    high = max(hist, key=lambda h: h[1])
    lines = [f"📈 سجل السعر: {w['name']}", f"الحين: {w['price_sar']:g} ريال"]
    if len(hist) < 2:
        lines.append("السجل توه بادي، وأضيف له قراءة كل يوم.")
    else:
        lines += [sparkline(prices[-30:]),
                  f"⬇️ أقل سعر: {low[1]:g} ريال ({low[0]})",
                  f"⬆️ أعلى سعر: {high[1]:g} ريال ({high[0]})",
                  f"➗ المتوسط: {sum(prices) / len(prices):.0f} ريال",
                  f"من {hist[0][0]}، {len(hist)} قراءات"]
        if w["price_sar"] <= low[1]:
            lines.append("🏅 سعره الحين هو الأقل من بدأت المراقبة.")
        else:
            lines.append(f"أغلى من أقل سعر بـ {w['price_sar'] - low[1]:g} ريال.")
    if w.get("target"):
        lines.append(f"🎯 السعر المستهدف: {w['target']:g} ريال")
    for x in sorted(w.get("stores", []), key=lambda x: x["price_sar"]):
        state_ = " (نافد)" if x.get("available") is False else ""
        lines.append(f"• {store_name(x['url'])}: {x['price_sar']:g} ريال{state_}")
    return "\n".join(lines)


def list_watches(state) -> str:
    if not state["watches"]:
        return "ما عندك منتجات تحت المراقبة."
    lines = ["📌 تحت المراقبة:"]
    for i, w in enumerate(state["watches"], 1):
        where = f" (أرخص {len(w['stores'])} متاجر)" if w.get("stores") else ""
        goal = f" | 🎯 {w['target']:g}" if w.get("target") else ""
        lines.append(f"{i}) {w['name']} - {w['price_sar']:g} ريال{where}{goal}\n{w['url']}")
    lines.append("\nلإلغاء وحدة: الغ ورقمها، مثل: الغ 1\nسجل السعر: سجل 1\nسعر مستهدف: هدف 1 400")
    return "\n".join(lines)


def remove_watch(state, n: int) -> str:
    if not 1 <= n <= len(state["watches"]):
        return f"ما فيه رقم {n} في قائمة المراقبة."
    w = state["watches"].pop(n - 1)
    return f"وقّفت مراقبة: {w['name']}"


def check_watches(tg, state, fetch=None, now=None) -> int:
    """يفحص المنتجات اللي صار لها 24 ساعة من آخر فحص، وينبه عند نزول السعر أو رجوع التوفر.
    إذا فيه سعر مستهدف، تنبيه السعر ما يطلع إلا إذا وصله."""
    fetch = fetch or fetch_structured
    now = now or _now()
    checked = 0
    for w in state["watches"]:
        last = datetime.fromisoformat(w["last_checked"])
        if now - last < WATCH_EVERY:
            continue
        checked += 1
        seed_history(w)
        w["last_checked"] = now.isoformat()
        if w.get("stores"):
            _read_stores(w["stores"], fetch)
            best = _best_store(w["stores"])
            sd = {"price": best["price_sar"], "currency": "SAR", "available": True} if best else {}
            if best:
                w["url"] = best["url"]
            elif all(x.get("available") is False for x in w["stores"]):
                sd = {"price": w["price_sar"], "currency": "SAR", "available": False}  # نفد من كل المتاجر
        else:
            sd = fetch(w["url"])
        price = _sar(sd)
        if price is None:
            w["fails"] = w.get("fails", 0) + 1
            if w["fails"] == 3:
                tg.send(f"⚠️ ما قدرت أقرأ سعر هذا المنتج 3 أيام ورا بعض، يمكن الرابط تغيّر:\n{w['name']}\n{w['url']}")
            continue
        w["fails"] = 0
        old, was = w["price_sar"], w.get("available")
        lowest = min(p for _, p in w["history"])
        # نحدّث الحالة قبل الإرسال، عشان لو فشلت رسالة ما يتكرر التنبيه
        w["price_sar"] = price
        if sd.get("available") is not None:
            w["available"] = sd["available"]
        record_price(w, price, now)
        if sd.get("available") is True and was is False:
            tg.send(f"🟢 رجع متوفر: {w['name']}\n{price:g} ريال\n{w['url']}")
        elif sd.get("available") is False and was is not False:
            tg.send(f"🔴 صار نافد: {w['name']}\n{w['url']}")
        target = w.get("target")
        if price < old - 0.01 and sd.get("available") is not False and (not target or price <= target):
            pct = (old - price) / old * 100
            head = f"🎯 وصل سعرك المستهدف ({target:g} ريال)" if target else "📉 نزل السعر"
            text = f"{head}: {w['name']}\nمن {old:g} إلى {price:g} ريال (-{pct:.0f}%)"
            if w.get("stores"):
                text += f"\n🏪 أرخص متجر الحين: {store_name(w['url'])}"
            if price < lowest - 0.01:
                text += f"\n🏅 أقل سعر من بدأت المراقبة ({w['history'][0][0]})"
            tg.send(f"{text}\n{w['url']}")
    print(f"watches={len(state['watches'])} checked={checked}")
    return checked


# ---------------------------------------------------------------- تنبيه العروض بالكلمة

MAX_KEYWORDS = 5
KEYWORD_RE = re.compile(r"^نبهني\s+(?:(?:إذا|اذا|لو)\s+(?:نزل|صار|جا|جاء|طلع)\s+)?(?:(?:عرض|عروض|سعر)\s+)?(?:(?:على|عن)\s+)?(.+)$")
KEYWORD_OFF_RE = re.compile(r"^(?:الغ|ألغ|الغاء|إلغاء|احذف|وقف)\s*تنبيه\s*(\d+)$")
KEYWORD_LIST_WORDS = {"تنبيهاتي", "التنبيهات", "تنبيهات", "تنبيه عروض", "تنبيه العروض"}


def _fold(text: str) -> str:
    """يوحّد الحروف العربية (أ/ا، ة/ه، ى/ي) والأرقام عشان المطابقة ما تتأثر بالإملاء."""
    t = re.sub(r"[\u064b-\u0652\u0640]", "", (text or "").translate(AR_DIGITS).lower())
    return t.translate(str.maketrans("أإآةى", "اااهي"))


def keyword_matches(query: str, text: str) -> bool:
    """كل كلمات التنبيه موجودة في المنشور ككلمات (مع ال/و/ب/ل قبلها)، فـ «17» ما تطابق «170»."""
    words, hay = re.findall(r"\w+", _fold(query)), _fold(text)
    return bool(words) and all(re.search(rf"(?<!\w)(?:[وفبلك]?ال|لل|[وبل])?{re.escape(w)}(?!\w)", hay) for w in words)


def keywords_text(state) -> str:
    kws = state.get("keywords") or []
    lines = ["🔔 تنبيه العروض: أتابع قناة العروض وأرسل لك أي عرض جديد فيه كلمتك."]
    lines += [f"{i}) {k['q']}" for i, k in enumerate(kws, 1)]
    if kws:
        lines.append("\nلإلغاء واحد: الغ تنبيه 1")
    if len(kws) < MAX_KEYWORDS:
        lines.append("\nاكتب المنتج اللي تبي أنبهك عليه، مثل: ايفون 17")
    return "\n".join(lines)


def add_keyword(state, query: str) -> str:
    query = re.sub(r"\s+", " ", query).strip(" .،,؟?!")
    kws = state.setdefault("keywords", [])
    if not CHANNELS:
        return "تنبيه العروض موقف حالياً."
    if not re.search(r"\w{2,}", query) or len(query) > 40:
        return "اكتب اسم منتج قصير، من كلمة لين أربع كلمات، مثل: نبهني ايفون 17"
    if any(_fold(k["q"]) == _fold(query) for k in kws):
        return f"«{query}» موجود في تنبيهاتك من قبل."
    if len(kws) >= MAX_KEYWORDS:
        return f"وصلت الحد ({MAX_KEYWORDS} تنبيهات). ألغِ واحد أول، مثل: الغ تنبيه 1"
    kws.append({"q": query, "added": _now().isoformat()})
    return f"🔔 تم. إذا نزل عرض جديد فيه «{query}» أرسله لك."


def remove_keyword(state, n: int) -> str:
    kws = state.get("keywords") or []
    if not 1 <= n <= len(kws):
        return f"ما فيه تنبيه رقم {n}."
    return f"وقّفت تنبيه: {kws.pop(n - 1)['q']}"


def check_deals(tg, state, get=None) -> int:
    """يقرأ آخر منشورات قناة العروض مرة وحدة لكل الأعضاء، ويرسل الجديد المطابق لكلماتهم. ما يصرف من حصة البحث."""
    users = {cid: u for cid, u in state["users"].items() if u.get("keywords")}
    if not users:
        return 0
    get = get or (lambda url: requests.get(url, headers=BROWSER_HEADERS, timeout=20))
    sent, seen = 0, state.setdefault("deals_seen", {})
    for channel in CHANNELS:
        try:
            r = get(f"https://t.me/s/{channel}")
            posts = parse_channel_page(r.text, channel) if r.status_code == 200 else []
        except Exception as exc:
            print(f"deals {channel} failed: {type(exc).__name__}", file=sys.stderr)
            continue
        dated = []
        for p in posts:
            try:
                dated.append((datetime.fromisoformat(p["date"]), p))
            except ValueError:
                continue
        if not dated:
            continue
        since = datetime.fromisoformat(seen[channel]) if seen.get(channel) else None
        seen[channel] = max([d for d, _ in dated] + ([since] if since else [])).isoformat()
        for cid, u in users.items():
            hits = []
            for d, p in sorted(dated, key=lambda x: x[0]):
                if since and d <= since:
                    continue
                kw = next((k["q"] for k in u["keywords"] if d > datetime.fromisoformat(k["added"])
                           and keyword_matches(k["q"], p["text"])), None)
                if kw:
                    hits.append((kw, p))
            for kw, p in hits[-3:]:  # ما نغرق المستخدم لو نزلت عروض كثيرة مرة وحدة
                body = p["text"][:500] + (f"\n🔗 {p['link']}" if p["link"] else "")
                try:
                    tg.send(f"🔔 عرض جديد يطابق «{kw}»\n\n{body}\n📝 {p['post']}\n\nلإيقاف التنبيه: تنبيهاتي", chat_id=cid)
                    sent += 1
                except Exception as exc:  # عضو حظر البوت مثلاً: نكمل للباقين
                    print(f"deal alert failed: {type(exc).__name__}", file=sys.stderr)
        print(f"deals {channel}: posts={len(dated)} users={len(users)} sent={sent}", flush=True)
    return sent


# ---------------------------------------------------------------- المحادثة

SOURCE_NAMES = [name for name, _, _ in SOURCES] + [f"قناة {c}" for c in CHANNELS]
SESSION_IDLE = timedelta(minutes=int(os.environ.get("SESSION_IDLE_MIN", "10")))
SESSION_MAX = timedelta(minutes=int(os.environ.get("SESSION_MAX_MIN", "15")))
URL_RE = re.compile(r"https?://\S+")
GREETING_RE = re.compile(r"^(?:السلام عليكم|سلام عليكم|هلا والله|مرحبا بك|صباح الخير|مساء الخير|شكرا لك|جزاك الله|يعطيك العافية|الله يعافيك|مع السلامة)", re.I)
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

MENU = (
    "اختر رقم:\n"
    "0 القائمة\n"
    "1 بحث جديد\n"
    "2 مراقبة السعر\n"
    "3 أعد البحث\n"
    "4 عدّل الطلب\n"
    "5 عدّل المواقع\n"
    "6 قائمة المراقبة\n"
    "7 تنبيه العروض\n\n"
    "وتقدر ترسل رابط منتج أو صورته مباشرة."
)

DESCRIBE_PROMPT = """{what}
حدد المنتج بدقة كطلب شراء قصير للبحث: النوع، الماركة، الموديل، وأهم المواصفات.
- اقرأ أي كتابة أو شعار أو رقم موديل ظاهر على المنتج أو العلبة، واعتمد عليه أولاً.
- لا تخمّن ماركة أو موديل غير ظاهر؛ إذا ما تأكدت اكتب النوع والمواصفات الظاهرة بس.
رجّع JSON فقط: {{"request": "...", "sure": true}}"""


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").translate(AR_DIGITS)).strip()


# ---------------------------------------------------------------- الأزرار

def menu_buttons(state) -> list:
    """أزرار القائمة. بيانات الزر قصيرة (حد تيليجرام 64 بايت)، والأرقام المكتوبة تشتغل مثل قبل."""
    rows = [[("🔎 بحث جديد", "m:1")]]
    if state.get("last_request"):
        rows.append([("🔄 أعد البحث", f"r:{state.get('report_id', '')}"), ("✏️ عدّل الطلب", "m:4")])
    rows.append([("📌 قائمة المراقبة", "m:6"), ("🔔 تنبيه العروض", "m:7")])
    rows.append([("🏪 عدّل المواقع", "m:5")])
    return rows


def _report_key(state) -> str:
    return short_id("|".join(sorted(r.get("url", "") for r in state.get("last_report", []))))


def report_buttons(state) -> list:
    picks = [(f"👁 راقب {i}", f"w:{short_id(r['url'])}") for i, r in enumerate(state["last_report"], 1) if r.get("url")]
    rows = [picks[k:k + 3] for k in range(0, len(picks), 3)]
    if len(picks) > 1:
        rows.append([("👁 راقب الكل بأرخص سعر", f"wa:{_report_key(state)}")])
    return rows + menu_buttons(state)


def watch_buttons(state) -> list:
    return [[(f"📈 سجل {i}", f"h:{watch_id(w)}"), (f"🎯 هدف {i}", f"t:{watch_id(w)}"), (f"❌ الغ {i}", f"u:{watch_id(w)}")]
            for i, w in enumerate(state["watches"], 1)]


def keyword_buttons(state) -> list:
    return [[(f"❌ {k['q']}", f"k:{short_id(k['q'])}")] for k in state.get("keywords") or []]


def send_menu(tg, state, prefix: str = ""):
    tg.send(prefix + MENU, buttons=menu_buttons(state))


def resolve_button(state, data: str):
    """يحوّل ضغطة الزر لأمر نصي: (الأمر أو None، تنبيه صغير). زر من رسالة قديمة ما ينفذ على منتج ثاني."""
    kind, _, key = (data or "").partition(":")

    def index(ids):
        return next((i for i, x in enumerate(ids, 1) if x == key), None)

    if kind == "m" and key in ("0", "1", "2", "4", "5", "6", "7"):
        return key, ""
    if kind == "y":
        if state.get("mode") == "confirm" and key == short_id(state.get("confirm_text", "")):
            return "1", ""
        return None, "هذا الزر انتهى. اكتب طلبك من جديد."
    if kind == "r":  # إعادة البحث تصرف من الحصة: كل زر يشتغل مرة وحدة، فالضغطة المكررة ما تصرف مرتين
        return ("3", "") if key and key == state.get("report_id") else (None, "هذا زر تقرير قديم. أرسل 3 إذا تبي تعيد آخر بحث.")
    if kind == "w":
        n = index([short_id(r.get("url", "")) for r in state.get("last_report", [])])
        return (f"راقب {n}", "") if n else (None, "هذا زر تقرير قديم.")
    if kind == "wa":
        return ("راقب الكل", "") if key == _report_key(state) else (None, "هذا زر تقرير قديم.")
    if kind in ("h", "t", "u"):
        n = index([watch_id(w) for w in state.get("watches", [])])
        return (f"{ {'h': 'سجل', 't': 'هدف', 'u': 'الغ'}[kind]} {n}", "") if n else (None, "هذا المنتج مو تحت المراقبة.")
    if kind == "k":
        n = index([short_id(k["q"]) for k in state.get("keywords") or []])
        return (f"الغ تنبيه {n}", "") if n else (None, "هذا التنبيه موقف من قبل.")
    return None, ""


def handle_button(tg, state, cq: dict, answer, research_fn, fetch=None, llm=None) -> bool:
    """يرد على الضغطة فوراً (عشان الزر ما يعلّق) ثم ينفذها كأنها رسالة مكتوبة."""
    text, toast = resolve_button(state, cq.get("data", ""))
    answer(cq.get("id"), toast)
    if text is None:
        return False
    if state.get("mode") != "confirm" or not cq["data"].startswith("y:"):
        state["mode"] = ""  # الزر أمر صريح، ما ينفهم كرد على سؤال سابق
    return handle_message(tg, state, {"text": text}, research_fn, fetch, llm or gemini)


def sources_text(state) -> str:
    enabled = state.get("sources") or SOURCE_NAMES
    lines = ["المواقع (✅ مفعّل، ❌ موقف):"]
    for i, name in enumerate(SOURCE_NAMES, 1):
        lines.append(f"{i} {'✅' if name in enabled else '❌'} {name}")
    lines.append("\nأرسل رقم أو أكثر للتبديل (مثل: 7 9)، و 0 للحفظ والرجوع.")
    return "\n".join(lines)


def toggle_sources(state, numbers) -> str:
    enabled = list(state.get("sources") or SOURCE_NAMES)
    for n in numbers:
        if 1 <= n <= len(SOURCE_NAMES):
            name = SOURCE_NAMES[n - 1]
            if name in enabled:
                enabled.remove(name)
            else:
                enabled.append(name)
    if not enabled:
        return "لازم يبقى موقع واحد مفعّل على الأقل.\n\n" + sources_text(state)
    state["sources"] = [n for n in SOURCE_NAMES if n in enabled]
    return sources_text(state)


def describe_image(data: bytes, llm=gemini) -> str:
    raw = llm(DESCRIBE_PROMPT.format(what="هذي صورة منتج."), image=(data, "image/jpeg"))
    try:
        req = json.loads(raw).get("request", "")
    except (json.JSONDecodeError, AttributeError):
        req = parse_result("<json>" + raw + "</json>").get("request", "")
    return (req or "").strip()


def describe_link(url: str, fetch=None, extract=None, llm=gemini):
    """يرجع (طلب البحث، سعر الرابط بالريال أو None)."""
    fetch, extract = fetch or fetch_structured, extract or tavily_extract
    sd = fetch(url)
    name, ref = sd.get("name", ""), _sar(sd) if sd.get("price") else None
    if not name:
        try:
            text = extract([url]).get(url, "")[:1500]
        except Exception:
            text = ""
        if text:
            raw = llm(DESCRIBE_PROMPT.format(what=f"هذا نص صفحة منتج:\n{text}"))
            try:
                name = json.loads(raw).get("request", "")
            except (json.JSONDecodeError, AttributeError):
                name = ""
    return name.strip(), ref


RETRY_WAIT = int(os.environ.get("RETRY_WAIT", "20"))


def error_detail(exc) -> str:
    """وصف الخطأ بدون أسرار: نوعه، والخدمة، ورمز الحالة."""
    resp = getattr(exc, "response", None)
    if resp is None:
        return type(exc).__name__
    host = re.sub(r"^https?://([^/]+).*$", r"\1", resp.url or "")
    return f"{type(exc).__name__} {resp.status_code} {host} {resp.text[:200]}"


def handle_request(tg: Telegram, text: str, research_fn=research, sources=None) -> list:
    tg.send("جاري البحث")
    try:
        result = research_fn(text, sources=sources)
    except requests.RequestException as exc:
        # غالباً ضغط مؤقت على Gemini أو Tavily: نعيد مرة وحدة تلقائياً قبل ما نبلغ بالخطأ
        print(f"research retry after {error_detail(exc)}", file=sys.stderr, flush=True)
        tg.send("الخدمة مشغولة شوي، أعيد المحاولة تلقائياً...")
        time.sleep(RETRY_WAIT)
        result = research_fn(text, sources=sources)
    tg.send(format_report(text, result))
    return display_options(result)


def do_search(tg, state, request: str, research_fn) -> None:
    state["last_request"] = request
    state["report_id"] = short_id(f"{request}{time.time()}")
    err = tg.quota_error() if hasattr(tg, "quota_error") else None
    if err:
        tg.send(err)
        return
    if hasattr(tg, "count_search"):
        tg.count_search()
    options = handle_request(tg, request, research_fn, state.get("sources"))
    state["last_report"] = [
        {"name": o.get("name", ""), "url": o.get("url", ""), "price_sar": o.get("price_sar")}
        for o in options
    ]
    tg.send(MENU, buttons=report_buttons(state))


def handle_command(tg, state, text: str, fetch=None) -> bool:
    """أوامر المراقبة النصية (راقب 2 / الغ 1 / المراقبة)."""
    t = norm(text)
    before = len(state["watches"])

    def reply(message):  # بعد إضافة مراقبة جديدة نعرض أزرارها
        added = state["watches"][-1] if len(state["watches"]) > before else None
        tg.send(message, buttons=[[("🎯 حدد سعر مستهدف", f"t:{watch_id(added)}"), ("📌 قائمة المراقبة", "m:6")]] if added else None)

    m = WATCH_RE.match(t)
    if m:
        reply(add_watch(tg, state, int(m.group(1)), fetch))
        return True
    m = TARGET_WATCH_RE.match(t)
    if m:
        reply(add_watch(tg, state, int(m.group(1)), fetch, target=float(m.group(2).replace(",", ""))))
        return True
    if WATCH_ALL_RE.match(t):
        reply(add_group_watch(state, fetch))
        return True
    m = TARGET_RE.match(t)
    if m:
        n = int(m.group(1))
        if m.group(2) is not None:
            tg.send(set_target(state, n, float(m.group(2).replace(",", ""))))
        elif 1 <= n <= len(state["watches"]):
            w = state["watches"][n - 1]
            tg.send(f"{w['name']}\nسعره الحين {w['price_sar']:g} ريال. اكتب السعر اللي تبي أنبهك إذا وصله، مثل: {max(1, round(w['price_sar'] * 0.9)):g}"
                    + ("\nوإذا تبي تشيل السعر المستهدف اكتب: بدون" if w.get("target") else ""))
            state["mode"], state["target_id"] = "target_pick", watch_id(w)
            return "mode"
        else:
            tg.send(f"ما فيه رقم {n} في قائمة المراقبة.")
        return True
    m = HISTORY_RE.match(t)
    if m:
        tg.send(history_text(state, int(m.group(1))))
        return True
    m = KEYWORD_OFF_RE.match(t)
    if m:
        tg.send(remove_keyword(state, int(m.group(1))))
        return True
    if t in KEYWORD_LIST_WORDS:
        tg.send(keywords_text(state), buttons=keyword_buttons(state))
        state["mode"] = "keyword_add"
        return "mode"
    m = KEYWORD_RE.match(t)
    if m:
        tg.send(add_keyword(state, m.group(1)))
        return True
    m = UNWATCH_RE.match(t)
    if m:
        tg.send(remove_watch(state, int(m.group(1))))
        return True
    if t in LIST_WORDS:
        tg.send(list_watches(state), buttons=watch_buttons(state))
        return True
    return False


def handle_message(tg, state, msg: dict, research_fn=research, fetch=None, llm=gemini) -> bool:
    """يرجع True إذا انعمل بحث."""
    text = norm(msg.get("text") or msg.get("caption") or "")
    mode = state.get("mode", "")
    numbers = [int(x) for x in text.split()] if text and all(x.isdigit() for x in text.split()) else []

    # صورة منتج
    if msg.get("photo"):
        state["mode"] = ""
        tg.send("استلمت الصورة، أتعرف على المنتج...")
        data = tg.download(msg["photo"][-1]["file_id"])
        req = describe_image(data, llm)
        if not req:
            tg.send("ما قدرت أتعرف على المنتج من الصورة. اكتب اسمه أو أرسل رابطه.")
            return False
        tg.send(f"المنتج اللي فهمته من الصورة: {req}\n(إذا مو صحيح، أرسل 4 بعد التقرير وعدّل الطلب، أو اكتب اسمه مع الصورة)")
        do_search(tg, state, f"{req} {text}".strip(), research_fn)
        return True

    if text in ("0", "القائمة", "قائمة", "/start", "/help"):
        state["mode"] = ""
        if text in ("/start", "/help"):
            tg.send(HELP_TEXT, buttons=menu_buttons(state))
        else:
            send_menu(tg, state)
        return False

    done = handle_command(tg, state, text, fetch)
    if done:
        if done != "mode":  # بعض الأوامر تنتظر رد (السعر المستهدف، كلمة التنبيه)
            state["mode"] = ""
        return False

    # أوضاع تنتظر رد
    if mode == "watch_pick" and len(numbers) == 1:
        state["mode"] = ""
        tg.send(add_watch(tg, state, numbers[0], fetch) + "\n\n0 للقائمة")
        return False
    if mode == "unwatch_pick" and len(numbers) == 1:
        state["mode"] = ""
        tg.send(remove_watch(state, numbers[0]) + "\n\n0 للقائمة")
        return False
    if mode == "target_pick" and text:
        state["mode"], wid = "", state.pop("target_id", "")
        n = next((i for i, w in enumerate(state["watches"], 1) if watch_id(w) == wid), 0)
        m = re.fullmatch(r"(\d[\d,]*(?:\.\d+)?)\s*(?:ريال|ر\.?س)?", text)
        if n and (m or text == "بدون"):
            tg.send(set_target(state, n, float(m.group(1).replace(",", "")) if m else 0))
            return False
        if n and len(text.split()) == 1:
            tg.send("ما فهمت السعر. اكتبه رقم، مثل: هدف " + f"{n} 400")
            return False
        mode = ""  # كتب شي ثاني (طلب جديد): نكمل عليه عادي
    if mode == "keyword_add" and text and not numbers and not URL_RE.search(text):
        state["mode"] = ""
        tg.send(add_keyword(state, text))
        return False
    if mode == "sources" and numbers:
        tg.send(toggle_sources(state, numbers))
        return False
    if mode == "confirm" and numbers == [1] and state.get("confirm_text"):
        state["mode"], req = "", state.pop("confirm_text")
        do_search(tg, state, req, research_fn)
        return True
    if mode == "edit" and text and not numbers:
        state["mode"] = ""
        do_search(tg, state, f"{state.get('last_request', '')}، مع التعديل: {text}", research_fn)
        return True

    # القائمة الرئيسية
    if len(numbers) == 1 and 1 <= numbers[0] <= 7:
        # الترقيم الجديد (الإصدار 2): 1 بحث جديد، 2 مراقبة السعر، 3 أعد البحث، 4 عدّل الطلب، 5 المواقع، 6 قائمة المراقبة
        choice = {1: "new", 2: "watch", 3: "redo", 4: "edit", 5: "sources", 6: "watches",
                  7: "deals"}[numbers[0]]
        report, last = state.get("last_report", []), state.get("last_request")
        if choice == "watch":
            if not report:
                tg.send("ما فيه تقرير سابق. اكتب طلب بحث أول.")
                return False
            lines = ["أي خيار تبي أراقب سعره؟ أرسل رقمه:"]
            lines += [f"{i} {r['name']} - {r['price_sar']:g} ريال" if isinstance(r.get("price_sar"), (int, float))
                      else f"{i} {r['name']}" for i, r in enumerate(report, 1)]
            state["mode"] = "watch_pick"
            tg.send("\n".join(lines))
        elif choice in ("redo", "edit") and not last:
            tg.send("ما فيه طلب سابق. اكتب طلب بحث أول.")
        elif choice == "redo":
            state["mode"] = ""
            do_search(tg, state, last, research_fn)
            return True
        elif choice == "edit":
            state["mode"] = "edit"
            tg.send(f"طلبك الحالي:\n{last}\n\nاكتب التعديل، مثل: الميزانية 700، أو لون أسود، أو بدون ساعة ضغط.")
        elif choice == "sources":
            state["mode"] = "sources"
            tg.send(sources_text(state))
        elif choice == "watches":
            tg.send(list_watches(state) + ("\n\nأو أرسل رقم المنتج لإلغاء مراقبته." if state["watches"] else ""),
                    buttons=watch_buttons(state))
            state["mode"] = "unwatch_pick" if state["watches"] else ""
        elif choice == "deals":
            state["mode"] = "keyword_add"
            tg.send(keywords_text(state), buttons=keyword_buttons(state))
        elif choice == "new":
            state["mode"] = "new"
            tg.send("اكتب وش تبي تدور، أو أرسل رابط أو صورة منتج.")
        return False

    if not text:
        return False
    if numbers:  # رقم ما له معنى في الوضع الحالي
        send_menu(tg, state, "ما فهمت الرقم.\n\n")
        return False
    mode, state["mode"] = state.get("mode", ""), ""

    # رابط منتج
    m = URL_RE.search(text)
    if m:
        url = m.group(0)
        tg.send("استلمت الرابط، أتعرف على المنتج...")
        req, ref = describe_link(url, fetch, llm=llm)
        if not req:
            tg.send("ما قدرت أقرأ المنتج من الرابط. اكتب اسمه ومواصفاته.")
            return False
        extra = URL_RE.sub("", text).strip()
        tg.send(f"المنتج: {req}" + (f"\nسعره في الرابط: {ref:g} ريال" if ref else ""))
        do_search(tg, state, f"{req} {extra}".strip(), research_fn)
        return True

    # نص حر: يبحث بس إذا اختار "6 بحث جديد" قبلها، وإلا تطلع القائمة
    if mode == "new":
        do_search(tg, state, text, research_fn)
        return True
    if len(text.split()) >= 3 or (len(text.split()) == 2 and not GREETING_RE.match(text)):  # يشبه طلب شراء: نأكد قبل ما نصرف من حصة البحث
        state["mode"], state["confirm_text"] = "confirm", text
        tg.send(f"أبحث لك عن:\n{text}\n\n1 نعم ابحث\n0 لا، القائمة",
                buttons=[[("✅ نعم ابحث", f"y:{short_id(text)}"), ("القائمة", "m:0")]])
        return False
    send_menu(tg, state, "هلا 👋\n\n")
    return False


# ---------------------------------------------------------------- المستخدمين

MONTHLY_SEARCHES = int(os.environ.get("MONTHLY_SEARCHES", "32"))   # حصة Tavily المجانية تقريباً
USER_MONTHLY_SEARCHES = int(os.environ.get("USER_MONTHLY_SEARCHES", "5"))  # لكل عضو غير المدير
OPEN_ACCESS = os.environ.get("OPEN_ACCESS", "1") == "1"          # أي أحد يفتح البوت يقدر يبحث بدون موافقة
OPEN_MAX_USERS = int(os.environ.get("OPEN_MAX_USERS", "300"))    # سقف الأعضاء عشان ما يتضخم ملف الحالة
ADMIN_RESERVE = int(os.environ.get("ADMIN_RESERVE", "12"))       # بحوث محجوزة للمدير ما يستهلكها الغرباء
ADMIN_RE = re.compile(r"^(قبول|اقبل|موافق|رفض|ارفض|احذف عضو|حذف عضو)\s*(\d*)$")


class ChatTG:
    """يوجّه الرسائل لمحادثة مستخدم معيّن، ويتتبع حصة البحث."""

    def __init__(self, tg, state, chat_id, is_admin):
        self.tg, self.state, self.chat_id, self.is_admin = tg, state, str(chat_id), is_admin

    def send(self, text, buttons=None):
        self.tg.send(text, chat_id=self.chat_id, **({"buttons": buttons} if buttons else {}))

    def download(self, file_id):
        return self.tg.download(file_id)

    def _usage(self):
        month = _now().strftime("%Y-%m")
        u = self.state["usage"]
        if u.get("month") != month:
            u.clear()
            u.update({"month": month, "total": 0, "by_user": {}})
        return u

    def quota_error(self):
        u = self._usage()
        if u["total"] >= MONTHLY_SEARCHES:
            return "خلصت حصة البحث المجانية لهذا الشهر لكل الأعضاء. ترجع أول الشهر الجاي."
        if not self.is_admin and u["total"] >= MONTHLY_SEARCHES - ADMIN_RESERVE:
            return "خلصت حصة البحث المفتوحة لهذا الشهر. ترجع أول الشهر الجاي."
        if not self.is_admin and u["by_user"].get(self.chat_id, 0) >= USER_MONTHLY_SEARCHES:
            return f"خلصت حصتك لهذا الشهر ({USER_MONTHLY_SEARCHES} بحوث). ترجع أول الشهر الجاي."
        return None

    def count_search(self):
        u = self._usage()
        u["total"] += 1
        u["by_user"][self.chat_id] = u["by_user"].get(self.chat_id, 0) + 1


def members_text(state, admin: str) -> str:
    usage = state["usage"].get("by_user", {}) if state["usage"].get("month") == _now().strftime("%Y-%m") else {}
    lines = [f"الأعضاء (بحوث هذا الشهر: {sum(usage.values())} من {MONTHLY_SEARCHES}):"]
    others = [(cid, u) for cid, u in state["users"].items() if cid != admin]
    for i, (cid, u) in enumerate(others, 1):
        lines.append(f"{i} {u.get('name') or cid} - {usage.get(cid, 0)} بحث")
    if not others:
        lines.append("ما فيه أعضاء غيرك.")
    if state["pending"]:
        lines.append("\nطلبات انضمام:")
        lines += [f"{i} {p['name']}" for i, p in enumerate(state["pending"], 1)]
        lines.append("أرسل: قبول رقم، أو رفض رقم")
    if others:
        lines.append("\nلحذف عضو: احذف عضو ورقمه")
    return "\n".join(lines)


def handle_admin(tg, state, text) -> bool:
    """أوامر المدير: الأعضاء / قبول N / رفض N / احذف عضو N."""
    admin = tg.tg.chat_id
    t = norm(text)
    if t in ("الأعضاء", "الاعضاء", "/members"):
        tg.send(members_text(state, admin))
        return True
    m = ADMIN_RE.match(t)
    if not m:
        return False
    action = {"اقبل": "قبول", "موافق": "قبول", "ارفض": "رفض"}.get(m.group(1), m.group(1))
    if not m.group(2):  # بدون رقم: ينفع بس إذا فيه طلب واحد
        if action in ("قبول", "رفض") and len(state["pending"]) == 1:
            n = 1
        else:
            tg.send(members_text(state, admin) + "\n\nحدد الرقم، مثل: قبول 1")
            return True
    else:
        n = int(m.group(2))
    if action in ("قبول", "رفض"):
        if not 1 <= n <= len(state["pending"]):
            tg.send(f"ما فيه طلب رقم {n}.")
            return True
        p = state["pending"].pop(n - 1)
        if action == "قبول":
            user_state(state, p["id"], p["name"])
            tg.send(f"✅ تمت إضافة {p['name']}.")
            tg.tg.send("✅ تم قبولك في التسوق ومقارنة الأسعار.\n\n" + HELP_TEXT, chat_id=p["id"])
        else:
            tg.send(f"رفضت طلب {p['name']}.")
        return True
    others = [cid for cid in state["users"] if cid != admin]
    if not 1 <= n <= len(others):
        tg.send(f"ما فيه عضو رقم {n}.")
        return True
    u = state["users"].pop(others[n - 1])
    tg.send(f"حذفت {u.get('name') or others[n - 1]}.")
    return True


MAX_PENDING = 10


def handle_stranger(tg, state, msg) -> bool:
    """يرجع True لو انضاف كعضو تلقائياً (وضع الوصول المفتوح)؛ رسالته الأولى ترد عليها التحية بس."""
    chat = msg.get("chat") or {}
    cid = str(chat.get("id", ""))
    frm = msg.get("from") or {}
    if frm.get("is_bot"):
        return False
    name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or "بدون اسم"
    if frm.get("username"):
        name += f" (@{frm['username']})"
    if OPEN_ACCESS:
        if len(state["users"]) >= OPEN_MAX_USERS:
            tg.send("البوت وصل أقصى عدد مستخدمين حالياً، جرّب بعدين.", chat_id=cid)
            return False
        user_state(state, cid, name)
        tg.send("هلا! 👋 تقدر تبحث مباشرة.\n\n" + HELP_TEXT, chat_id=cid)
        return True
    if any(p["id"] == cid for p in state["pending"]):
        tg.send("طلبك وصل للمدير وينتظر موافقته.", chat_id=cid)
        return False
    if len(state["pending"]) >= MAX_PENDING:
        return False  # طلبات انضمام كثيرة معلقة: نتجاهل الجديد بصمت بدل إغراق المدير بإشعارات
    state["pending"].append({"id": cid, "name": name})
    n = len(state["pending"])
    how = "قبول، أو رفض" if n == 1 else f"قبول {n}، أو رفض {n}"
    tg.send(f"🔔 {name} يبي يستخدم التسوق ومقارنة الأسعار.\nأرسل كلمة: {how}")
    tg.send("هلا! أرسلت طلبك للمدير، وبيوصلك إشعار إذا وافق.", chat_id=cid)
    return False


# ---------------------------------------------------------------- التشغيل

def run_watch_checks(tg, state, fetch=None):
    for cid in list(state["users"]):
        try:
            check_watches(ChatTG(tg, state, cid, cid == tg.chat_id), user_state(state, cid), fetch)
        except Exception as exc:
            print(f"watch check failed: {type(exc).__name__}", file=sys.stderr)
    try:
        check_deals(tg, state)
    except Exception as exc:
        print(f"deals check failed: {type(exc).__name__}", file=sys.stderr)
    save_state(state)


def _blob_sha(path: str) -> str:
    import hashlib
    try:
        data = open(path, "rb").read()
    except OSError:
        return ""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


_LOADED_SHA = _blob_sha(__file__)  # نسخة agent.py اللي حمّلتها هالتشغيلة (commit_state يسوي pull فما نعتمد على HEAD)


def code_updated() -> bool:
    """هل agent.py على main غير النسخة اللي حمّلتها هالتشغيلة؟"""
    if not os.environ.get("GITHUB_ACTIONS") or not _LOADED_SHA:
        return False
    import subprocess
    try:
        subprocess.run(["git", "fetch", "-q", "origin", "main"], check=True, capture_output=True, timeout=60)
        out = subprocess.run(["git", "rev-parse", "origin/main:agent.py"], capture_output=True, text=True, timeout=30)
        remote = out.stdout.strip()
        return out.returncode == 0 and len(remote) == 40 and remote != _LOADED_SHA
    except Exception as exc:
        print(f"code check failed: {type(exc).__name__}", file=sys.stderr)
        return False


def commit_state():
    """يحفظ الحالة المشفرة في المستودع أثناء التشغيل الطويل (عشان ما تضيع لو انقطعت التشغيلة)."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    import subprocess
    cmds = [
        ["git", "add", "-A", "state/"],
        ["git", "-c", "user.name=pricing-agent", "-c", "user.email=pricing-agent@users.noreply.github.com",
         "commit", "-q", "-m", "Update state [skip ci]"],
        ["git", "pull", "--rebase", "-q"],
        ["git", "push", "-q"],
    ]
    try:
        if not subprocess.run(["git", "status", "--porcelain", "state/"], capture_output=True, text=True).stdout:
            return
        for c in cmds:
            subprocess.run(c, check=True, capture_output=True, timeout=60)
    except Exception as exc:
        print(f"state commit failed: {type(exc).__name__}", file=sys.stderr)


def run(tg: Telegram, research_fn=research, state=None, fetch=None, llm=gemini, clock=None) -> int:
    """يعالج الرسائل، ولو فيه محادثة شغالة يبقى يستقبل الردود فوراً لين 10 دقايق بدون رسائل."""
    clock = clock or _now
    state = normalize_state(state, tg.chat_id) if state is not None else load_state()
    if state is not None and STATE_LOAD_FAILED:
        try:
            tg.send("⚠️ ما قدرت أفك تشفير ملف الحالة (يمكن تغيّر التوكن أو STATE_KEY). بدأت من الصفر، "
                    "والنسخة القديمة محفوظة في state/state.enc.bak. الأعضاء والمراقبة لازم تنضاف من جديد أو تُسترجع.")
        except Exception:
            pass
    start, last_activity, handled, first = clock(), None, 0, True
    # وضع التشغيل الدائم: يبقى يستقبل لين يخلص وقت التشغيلة، وبعدها الـ workflow يشغّل اللي بعدها
    forever = timedelta(minutes=int(os.environ.get("LOOP_MINUTES", "0")))
    last_watch_check = last_commit = last_code_check = start
    if not forever and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" \
            and os.environ.get("KEEP_OPEN", "1") == "1":
        last_activity = start  # التشغيل اليدوي يفتح جلسة استماع حتى لو ما فيه رسائل
    net_fails = 0
    while True:
        try:
            updates = tg.get_updates(wait=0 if first else 50)
            net_fails = 0
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            # عطل مؤقت من تيليجرام (مثل Bad Gateway) كان يطيّح التشغيلة كلها: نصبر ونعيد، والرسائل محفوظة عنده
            net_fails += 1
            if not forever or net_fails > 10:
                raise
            print(f"getUpdates failed ({net_fails}): {type(exc).__name__}", file=sys.stderr, flush=True)
            time.sleep(min(5 * net_fails, 30))
            updates = []
        first = False
        for update in updates:
            uid = update["update_id"]
            cq = update.get("callback_query") or {}
            msg = update.get("message") or cq.get("message") or {}
            chat = msg.get("chat") or {}
            chat_id = str(chat.get("id", ""))
            is_admin = chat_id == tg.chat_id
            ctg = ChatTG(tg, state, chat_id, is_admin)
            try:
                if chat.get("type", "private") != "private" or not chat_id:
                    pass  # نتجاهل القروبات
                elif is_admin or chat_id in state["users"]:
                    last_activity = clock()
                    user = user_state(state, chat_id)
                    if cq:
                        if handle_button(ctg, user, cq, tg.answer, research_fn, fetch, llm):
                            handled += 1
                    elif is_admin and handle_admin(ctg, state, msg.get("text") or ""):
                        pass
                    elif handle_message(ctg, user, msg, research_fn, fetch, llm):
                        handled += 1
                elif cq:
                    tg.answer(cq.get("id"), "أرسل /start أول.")  # زر قديم من شخص مو عضو
                elif handle_stranger(tg, state, msg):
                    last_activity = clock()  # عضو جديد (وصول مفتوح): نبدأ جلسة استماع له
            except Exception as exc:  # نكمل باقي الرسائل حتى لو وحدة فشلت
                detail = error_detail(exc)
                print(f"update {uid} failed: {detail}", file=sys.stderr, flush=True)
                try:
                    ctg.send("صار خطأ مؤقت في خدمة البحث. أعد المحاولة بعد شوي، أو 0 للقائمة.")
                    tg.send(f"⚠️ خطأ تقني (للمدير): {detail[:300]}")  # عشان نعرف السبب ونصلّحه
                except Exception:
                    pass
            finally:
                tg.ack(uid)  # نأكد الاستلام عشان ما تتكرر الرسالة
                save_state(state)
        now = clock()
        if forever:
            if now - last_watch_check > timedelta(minutes=30):
                last_watch_check = now
                run_watch_checks(tg, state, fetch)
            if now - last_commit > timedelta(minutes=20):
                last_commit = now
                commit_state()
            if now - last_code_check > timedelta(minutes=5):
                last_code_check = now
                if last_activity is None or now - last_activity > timedelta(minutes=2):
                    if code_updated():
                        print("code updated on main: restarting to load it", flush=True)
                        break  # الـ workflow يشغّل التشغيلة اللي بعدها بالكود الجديد
            if now - start > forever:
                break
            continue
        if last_activity is None or now - last_activity > SESSION_IDLE or now - start > SESSION_MAX:
            break

    run_watch_checks(tg, state, fetch)
    save_state(state)
    print(f"handled={handled} users={len(state['users'])}")
    return handled


def main():
    missing = [k for k in ("GEMINI_API_KEY", "TAVILY_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not os.environ.get(k)]
    if missing:
        sys.exit(f"Missing secrets: {', '.join(missing)}")
    tg = Telegram(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"])
    me = tg.call("getMe")
    print(f"bot=@{me.get('username')}")  # للتأكد إن التوكن حق البوت الصحيح
    if os.environ.get("GROQ_API_KEY"):
        groq_models()  # يتأكد إن مفتاح Groq شغال ويطبع النماذج المتاحة
    hook = tg.call("getWebhookInfo")
    print(f"webhook_set={bool(hook.get('url'))} pending={hook.get('pending_update_count')}")
    if hook.get("url"):
        tg.call("deleteWebhook")  # الويب هوك يمنع getUpdates
    run(tg)


if __name__ == "__main__":
    main()
