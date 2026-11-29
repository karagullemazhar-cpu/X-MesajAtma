# -*- coding: utf-8 -*-
"""
X Poster — kendi X hesabına, açık Chrome penceresi üzerinden mesaj atan basit uygulama.

Nasıl çalışır:
  * Uygulama, kendine ait bir Chrome profili (ChromeProfile/) kullanır ve Chrome'u
    uzaktan hata ayıklama portu (CDP, 9222) ile başlatır. Chrome 136+ güvenlik
    kuralı gereği mevcut varsayılan profile dışarıdan bağlanılamadığı için
    ilk çalıştırmada ayrı bir Chrome penceresi açılır ve orada X'e BİR KEZ
    giriş yapılır. Giriş bu profilde kalıcıdır.
  * Sonrasında "Gönder"e her basışta uygulama açık x.com sekmesini bulur,
    mesaj kutusunu açar, yazıyı yazar ve paylaşır. Chrome kapalıysa
    aynı profille tekrar açar (giriş hâlâ geçerlidir).
"""

import base64
import ctypes
import ctypes.wintypes
import functools
import html
import http.server
import io
import json
import math
import os
import queue
import random
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from tkinter import filedialog, scrolledtext

try:
    from PIL import Image as _PilImage, ImageTk as _PilImageTk
    _PIL_OK = True
except Exception:
    _PilImage = _PilImageTk = None
    _PIL_OK = False

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
from xpost_stt import (
    NativeSTTController, list_input_devices, SENSITIVITIES as _STT_SENS,
    STT_MODELS as _STT_MODELS, DEFAULT_STT_MODEL as _DEFAULT_STT_MODEL,
    parse_stt_glossary, apply_stt_replacements, normalize_turkish_dictation,
)

try:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    else:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
try:
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    else:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

APP_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(APP_DIR, "ChromeProfile")
HASHTAGS_FILE = os.path.join(APP_DIR, "hashtags.txt")
GENERATED_DIR = os.path.join(APP_DIR, "generated_images")
YZ_DIR = os.path.join(APP_DIR, "yzmodel")          # YZ sayfası burada
YZ_PORT = 8765
YZ_URL = f"http://127.0.0.1:{YZ_PORT}/model.html"
YZ_VERSION = 7                                     # model.html'deki YZ_VERSION ile aynı olmalı
MESSAGE_MAX_WORDS = 50                             # X-UY işaretsizse bile hedef üst kelime sınırı
_STT_SENS_LABELS = {"Sessiz": "quiet", "Normal": "normal", "Gürültülü": "noisy"}
_STT_MODEL_LABELS = {spec["label"]: key for key, spec in _STT_MODELS.items()}
_STT_MODEL_KEYS = {key: spec["label"] for key, spec in _STT_MODELS.items()}
_STT_PROOFREAD_SYSTEM = (
    "Sen titiz bir Türkçe dikte düzeltmenisin. Verilen sesle yazılmış metindeki yalnızca yanlış anlaşılmış "
    "kelimeleri (sese benzeyen STT hatalarını), Türkçe imla ve noktalama hatalarını bağlama göre düzelt. "
    "Kullanıcının anlamını, üslubunu ve cümle sayısını DEĞİŞTİRME; yeni fikir, hashtag, emoji, tırnak veya "
    "açıklama EKLEME. Sadece düzeltilmiş Türkçe metni yaz."
)
STATE_FILE = os.path.join(APP_DIR, "state.json")   # tüm girilen bilgiler burada saklanır
DEFAULT_IMAGES_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_IMAGES_URL = "https://openrouter.ai/api/v1/images"
IMAGE_MODEL = "recraft/recraft-v4.1-flash-v2:free"
IMAGE_RATIOS = ("9:16", "16:9")
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MAX_MEDIA_BYTES = 4_800_000
CDP_PORT = 9222
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
HOME_URL = "https://x.com/home"
COMPOSE_URL = "https://x.com/compose/post"
AUTHOR_X_HANDLE = "mkaragulle71"
AUTHOR_YT_HANDLE = "MixedMixedInfo"
LIMIT = 280
STATS_QUEUE_FILE = os.path.join(APP_DIR, "pending_stats.json")
COUNTER_BASE_URL = "https://api.counterapi.dev/v2/mazhar-karagulles-team-6271"
COUNTER_API_KEY = "ut_bEax6SmS9TYh9Mc6digQDlHM3m2nGj9xHHFTzeEP"
COUNTER_POST = "atilan-mesaj-adedi"
COUNTER_AI_MSG = "webgpu-adedi"
COUNTER_IMAGE = "uretilen-resim"


class _CounterSync:
    """CounterAPI v2 istatistiklerini canlı gönderir; çevrimdışı/kapanmada kuyruğu diske saklar."""

    def __init__(self, base_url=None, api_key=None, stats_file=None, retry_delay=15.0):
        self._custom_base = base_url
        self._custom_key = api_key
        self._custom_file = stats_file
        self._retry_delay = float(retry_delay)
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._pending = {}
        self._loaded_path = None
        self._flushing = False
        self._timer = None
        self._closed = False
        self._backoff = self._retry_delay

    def _cfg(self):
        base = (COUNTER_BASE_URL if self._custom_base is None else self._custom_base).strip().rstrip("/")
        key = (COUNTER_API_KEY if self._custom_key is None else self._custom_key).strip()
        path = STATS_QUEUE_FILE if self._custom_file is None else self._custom_file
        return base, key, path

    def _ensure_loaded_locked(self):
        _, _, path = self._cfg()
        if self._loaded_path == path:
            return
        self._loaded_path = path
        self._pending = {}
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    for k, v in data.items():
                        iv = int(v)
                        if isinstance(k, str) and iv > 0:
                            self._pending[k] = iv
            except Exception:
                self._pending = {}

    def _save_locked(self):
        _, _, path = self._cfg()
        if not path:
            return
        clean = {k: int(v) for k, v in self._pending.items() if int(v) > 0}
        if not clean:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception:
                pass
            return
        tmp_path = None
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".stats_", suffix=".tmp", dir=parent or None)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(clean, f, ensure_ascii=False)
            os.replace(tmp_path, path)
            tmp_path = None
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    def pending_snapshot(self):
        with self._lock:
            self._ensure_loaded_locked()
            return {k: int(v) for k, v in self._pending.items() if int(v) > 0}

    def record(self, slug, n=1, flush=True):
        if not slug or int(n) <= 0:
            return
        base, key, _ = self._cfg()
        if not base or not key:
            return
        with self._lock:
            self._ensure_loaded_locked()
            self._pending[slug] = self._pending.get(slug, 0) + int(n)
            self._save_locked()
            self._closed = False
        if flush:
            self.flush_async()

    def _send_one(self, base, key, slug):
        if not base or not key:
            return False
        url = f"{base}/{urllib.parse.quote(slug, safe='')}/up"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {key}", "User-Agent": "XPoster/1.0"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
                return 200 <= getattr(resp, "status", 200) < 300
        except Exception:
            return False

    def _schedule_retry(self):
        with self._lock:
            if self._closed or not any(v > 0 for v in self._pending.values()):
                return
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
            delay = self._backoff
            self._backoff = min(120.0, max(self._retry_delay, self._backoff * 2.0))
            t = threading.Timer(delay, self.flush_async)
            t.daemon = True
            self._timer = t
            t.start()

    def flush_once(self):
        with self._flush_lock:
            with self._lock:
                self._ensure_loaded_locked()
                slugs = sorted(k for k, v in self._pending.items() if int(v) > 0)
            if not slugs:
                self._backoff = self._retry_delay
                return True
            base, key, _ = self._cfg()
            if not base or not key:
                return True
            for slug in slugs:
                while True:
                    with self._lock:
                        rem = int(self._pending.get(slug, 0))
                        closed = self._closed
                    if rem <= 0 or closed:
                        break
                    if self._send_one(base, key, slug):
                        with self._lock:
                            cur = int(self._pending.get(slug, 0))
                            if cur > 1:
                                self._pending[slug] = cur - 1
                            elif slug in self._pending:
                                del self._pending[slug]
                            self._save_locked()
                        self._backoff = self._retry_delay
                    else:
                        self._schedule_retry()
                        return False
            return True

    def flush_async(self):
        with self._lock:
            self._ensure_loaded_locked()
            base, key, _ = self._cfg()
            if self._closed or self._flushing or not base or not key or not any(v > 0 for v in self._pending.values()):
                return False
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
                self._timer = None
            self._flushing = True

        def _worker():
            ok = False
            try:
                ok = self.flush_once()
            finally:
                with self._lock:
                    self._flushing = False
            if ok and not self._closed and self.pending_snapshot():
                self.flush_async()

        threading.Thread(target=_worker, daemon=True).start()
        return True

    def reopen_and_flush(self):
        with self._lock:
            self._closed = False
            self._backoff = self._retry_delay
            self._loaded_path = None
            self._ensure_loaded_locked()
        self.flush_async()

    def close(self, wait_timeout=0.35):
        with self._lock:
            self._closed = True
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
                self._timer = None
            self._ensure_loaded_locked()
            self._save_locked()
        deadline = time.monotonic() + max(0.0, float(wait_timeout))
        while time.monotonic() < deadline:
            with self._lock:
                if not self._flushing:
                    break
            time.sleep(0.02)
        with self._lock:
            self._save_locked()


_stats_sync = _CounterSync()


def track_counter(slug, n=1):
    _stats_sync.record(slug, n=n)

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
]

# X arayüzünde yıllardır sabit kalan data-testid seçicileri.
# ÖNEMLİ: Ana sayfadaki gizli satır-içi composer da "tweetTextarea_0"/"tweetButtonInline"
# kullanır; bunlara değil, yalnızca açılan mesaj PENCERESİNE (role="dialog") bakılmalı.
SEL_SIDEBAR_POST = '[data-testid="SideNav_NewTweet_Button"]'
SEL_DIALOG_TEXTAREA = '[role="dialog"] [data-testid="tweetTextarea_0"]'
SEL_DIALOG_POST = '[role="dialog"] [data-testid="tweetButton"]'
SEL_TOAST = '[data-testid="toast"]'
SEL_ACCOUNT = '[data-testid="SideNav_AccountSwitcher_Button"]'


# ---------------------------------------------------------------- tarayıcı

def _is_valid_image_file(path):
    p = (path or "").strip()
    return bool(p and os.path.splitext(p)[1].lower() in IMAGE_EXTENSIONS and os.path.isfile(p))


def _dpapi_crypt(raw_bytes, protect=True):
    """Windows DPAPI ile kullanıcı oturumuna bağlı şifreleme / çözme."""
    if os.name != "nt" or not raw_bytes:
        return None
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(raw_bytes, len(raw_bytes))
    in_b = _DATA_BLOB(len(raw_bytes), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_b = _DATA_BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(in_b), None, None, None, None, 0x01, ctypes.byref(out_b)):
        return None
    try:
        return ctypes.string_at(out_b.pbData, out_b.cbData)
    finally:
        kernel32.LocalFree(out_b.pbData)


def _protect_secret(secret):
    s = secret or ""
    if not s:
        return ""
    enc = _dpapi_crypt(s.encode("utf-8"), protect=True)
    if enc is None:
        return s
    return "dpapi:" + base64.b64encode(enc).decode("ascii")


def _unprotect_secret(stored):
    s = stored or ""
    if not s:
        return ""
    if not s.startswith("dpapi:"):
        return s   # Eski sürümden kalmış düz metin anahtarı geriye dönük kabul et
    try:
        raw = base64.b64decode(s[6:].encode("ascii"))
        dec = _dpapi_crypt(raw, protect=False)
        return dec.decode("utf-8") if dec is not None else ""
    except Exception:
        return ""


def _chromium_debug_cmdlines():
    if os.name != "nt":
        return []
    ps_script = (
        'Get-CimInstance Win32_Process | '
        'Where-Object { $_.CommandLine -match "remote-debugging-port" } | '
        'Select-Object -ExpandProperty CommandLine'
    )
    enc = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-EncodedCommand", enc],
            capture_output=True, text=True, timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0:
            return []
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    except Exception:
        return []


def _cdp_profile_matches(port=CDP_PORT, profile_dir=PROFILE_DIR, cmdlines=None):
    """CDP portundaki tarayıcının uygulamanın kendi ChromeProfile dizinine ait olduğunu doğrula."""
    if os.name != "nt" and cmdlines is None:
        return True
    lines = _chromium_debug_cmdlines() if cmdlines is None else cmdlines
    target = os.path.normcase(os.path.normpath(os.path.abspath(profile_dir)))
    port_re = re.compile(rf"--remote-debugging-port={int(port)}(?:\s|$)")
    udd_re = re.compile(r'--user-data-dir=(?:"([^"]+)"|([^\s"]+))', re.I)
    for ln in lines:
        if not port_re.search(ln):
            continue
        m = udd_re.search(ln)
        if not m:
            continue
        udd = (m.group(1) or m.group(2) or "").strip()
        if udd and os.path.normcase(os.path.normpath(os.path.abspath(udd))) == target:
            return True
    return False


def cdp_alive(timeout=1.0):
    try:
        with urllib.request.urlopen(f"{CDP_URL}/json/version", timeout=timeout) as r:
            raw = r.read().decode("utf-8", errors="replace")
        info = json.loads(raw)
        if not isinstance(info, dict) or not info.get("webSocketDebuggerUrl"):
            return False
    except Exception:
        return False
    return _cdp_profile_matches(CDP_PORT, PROFILE_DIR)


def find_chrome():
    for path in CHROME_CANDIDATES:
        if os.path.exists(path):
            return path
    return shutil.which("chrome") or shutil.which("chrome.exe")


def ensure_chrome(log):
    """CDP'ye açık bir Chrome yoksa, uygulamaya özel profille başlat."""
    if cdp_alive():
        return True
    if _port_in_use(CDP_PORT):
        log(
            f"{CDP_PORT} portu başka bir Chrome profili veya uygulama tarafından kullanılıyor! "
            "Yanlış hesaba paylaşım yapmamak için işlem durduruldu; diğer tarayıcıyı kapatıp tekrar dene.",
            error=True,
        )
        return False
    chrome = find_chrome()
    if not chrome:
        log("Chrome bulunamadı! Google Chrome kurulu mu? (Yolu xpost.py içinden düzenleyebilirsin.)", error=True)
        return False
    log("Chrome başlatılıyor (uygulamaya özel profil)...")
    proc = subprocess.Popen([
        chrome,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        HOME_URL,
    ])
    exited_at = None
    for _ in range(60):
        if cdp_alive():
            return True
        if proc.poll() is not None:
            if exited_at is None:
                exited_at = time.time()
            elif time.time() - exited_at >= 6.0:
                break
        time.sleep(0.5)
    log("Chrome'a bağlanılamadı. Aynı profille açık başka Chrome penceresi varsa kapatıp tekrar dene.", error=True)
    return False


# ---------------------------------------------------------------- YZ (tarayıcı içi model)

class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
    }

    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()


class _DaemonTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = False
    daemon_threads = True


_yz_server_err = None
_local_server_lock = threading.Lock()
_local_server_port = None
_local_httpd = None


def local_base_url():
    return f"http://127.0.0.1:{_local_server_port or YZ_PORT}"


def _yz_url():
    return f"{local_base_url()}/model.html"


def _port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _ensure_local_server():
    """YZ dosyalarını yalnız 127.0.0.1 üzerinde tek sunucuda başlat."""
    global _yz_server_err, _local_server_port, _local_httpd
    with _local_server_lock:
        if _local_httpd is not None:
            return True
        handler = functools.partial(_QuietHandler, directory=YZ_DIR)
        last_err = None
        for port in range(YZ_PORT, YZ_PORT + 20):
            if _port_in_use(port):
                last_err = f"{port} portu kullanımda"
                continue
            try:
                httpd = _DaemonTCPServer(("127.0.0.1", port), handler)
            except Exception as e:
                last_err = str(e)
                continue
            _local_httpd = httpd
            _local_server_port = port
            _yz_server_err = None
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            return True
        _yz_server_err = last_err or "boş yerel port bulunamadı"
        return False


def _serve_yz():
    """Yerel YZ & STT HTTP sunucusunu arka planda başlat (eski giriş noktası)."""
    _ensure_local_server()


def _clean_yz(text, limit=230, max_words=None):
    """Model çıktısını temizle: düşünme blokları, kod çitleri, etiket önekleri,
    hashtag/emoji/tırnak at; tek paragraf yap. Limit/kelime sınırı aşılırsa yalnızca
    tam cümle sonundan kısalt; limiti geçse bile hiçbir cümleyi yarım kesme."""
    t = (text or "").strip()
    t = re.sub(r"<think>.*?</think>", "", t, flags=re.S)   # Qwen3 düşünme bloğu
    if "</think>" in t:                                     # şablon <think> açılışını yutmuşsa
        t = t.split("</think>", 1)[1]
    t = re.sub(r"<think>.*$", "", t, flags=re.S)            # yarım kalmış düşünme bloğu
    t = re.sub(r"```[a-zA-Z]*", "", t).strip()              # markdown kod çiti
    t = re.sub(r"^(?:[cç][ıi]kt[ıi]|tweet|metin|yan[ıi]t|payla[şs][ıi]m)\s*[:\-]\s*", "", t, flags=re.I)
    t = t.strip().strip('"\'“”‘’`').replace("**", "").replace("__", "")
    t = t.strip().strip('"\'“”‘’`').strip()
    t = re.sub(r"#[^\s#]+", "", t)
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]", "", t)
    t = re.sub(r"\s+", " ", t).strip().strip('"\'“”‘’`').strip()
    over_char = bool(limit and len(t) > limit)
    over_words = bool(max_words and len(t.split()) > max_words)
    if over_char or over_words:
        ends = [m.start() + 1 for m in re.finditer(r"[.!?…](?=\s|$)", t)]
        best = ""
        for end in ends:
            cand = t[:end].strip()
            if limit and len(cand) > limit:
                continue
            if max_words and len(cand.split()) > max_words:
                continue
            best = cand
        if best:
            t = best
        elif ends:
            # İlk cümle bile sınırı aşıyorsa yarım kesmeden ilk tam cümleyi koru
            t = t[:ends[0]].strip()
    return t


_DEFAULT_STRUCTURES = (
    "İki kısa ve vurucu cümle: ilk cümlede doğrudan olgu veya soru, ikinci cümlede net sonuç/çağrı.",
    "Üç kısa, dinamik cümle (her cümle özlü, keskin ve farklı bir vurgu taşısın).",
    "Beklenti ile mevcut durum arasındaki uçurumu iki-üç kısa cümleyle anlatan kıyas yapısı.",
    "Neden-sonuç kurgusu: kısa bir cümleyle sebebi, ardından kısa bir cümleyle etkisini göster.",
    "Konudaki tek bir somut cümleyi merkeze alıp 2-3 kısa cümlede çarpıcı sonuca bağla.",
    "Keskin bir soru ile açılış, ardından iki kısa kanıt veya tespit cümlesi.",
    "Üç kısa adımda akış: sorunu söyle, çelişkiyi göster, net taleple bitir.",
    "Doğrudan okura seslenen, kısa ve sarsıcı tespit + kararlı kapanış cümlesi.",
)

_DEFAULT_OPENINGS = (
    "İlk cümle doğrudan bir soru kelimesi veya soru işareti ile kurulsun.",
    "İlk cümle doğrudan konudaki somut bir kavram, kurum veya sayıyla başlasın.",
    "İlk cümle en fazla 5-6 kelimelik kısa ve keskin bir yargı olsun.",
    "Etken çatı kullan ('yapıldı/edildi' yerine kimin ne yaptığını veya yapmadığını söyle).",
    "Zaman zarfıyla ('Aylardır', 'Hâlâ', 'Artık', 'Bugün') BAŞLAMA; doğrudan olayla gir.",
    "Gündelik hayattan veya doğrudan etkilenen kişinin gözünden somut sahneyle aç.",
    "İlk cümlede konudaki temel çelişkiyi veya krizi tek nefeste özetle.",
)


def _yz_cfg():
    try:
        with open(os.path.join(YZ_DIR, "prompt.json"), "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _yz_prompts():
    """prompt.json'dan ortak Türkçe system prompt'u ve üslup açılarını oku
    (WebGPU ve bulut modeli AYNI kaynağı kullanır)."""
    cfg = _yz_cfg()
    return cfg.get("system", ""), cfg.get("angles", [])


def _yz_diversity_catalog():
    """prompt.json'dan üslup açıları, mesaj yapıları ve açılış kurallarını döndür."""
    cfg = _yz_cfg()
    angles = list(cfg.get("angles") or [])
    structures = list(cfg.get("structures") or _DEFAULT_STRUCTURES)
    openings = list(cfg.get("openings") or _DEFAULT_OPENINGS)
    return angles, structures, openings


def _pick_from_pool(pool, used_list, history_cap, fallback, exclude=None):
    """Havuzdan yakın geçmişte kullanılmayan (ve hariç tutulmayan) öğeyi seç."""
    src_all = [x for x in (pool or ()) if x and x != exclude] or list(pool or ())
    if not src_all:
        return fallback
    fresh = [x for x in src_all if x not in used_list]
    src = fresh or src_all
    chosen = random.choice(src)
    used_list.append(chosen)
    while len(used_list) > history_cap:
        used_list.pop(0)
    return chosen


def _tr_lower(s):
    return (s or "").replace("I", "ı").replace("İ", "i").lower()


_TR_STOPWORDS = frozenset({
    "ve", "ile", "için", "gibi", "olan", "olarak", "bu", "şu", "bir", "daha", "çok",
    "her", "ama", "fakat", "ancak", "artık", "hâlâ", "hala", "kadar", "sonra", "önce",
    "göre", "karşı", "ilgili", "üzere", "değil", "kendi", "bütün", "tüm", "neden",
    "niçin", "nasıl", "hangi", "dahi", "bile", "yani", "çünkü", "eğer", "oysa", "yine",
    "hatta", "veya", "ya", "ki", "mi", "mı", "mu", "mü", "da", "de", "ne", "en", "az",
    "hep", "bazı", "hiç", "hem", "ise", "var", "yok", "olanlar", "konu", "konuda",
})


def _tokenize_words(text):
    return [w for w in re.findall(r"[a-zçğıöşü0-9%]+", _tr_lower(text)) if len(w) >= 2]


def _extract_choice_content(msg):
    """OpenAI uyumlu message.content alanını metin olarak çıkar (string veya parça listesi)."""
    raw = msg.get("content")
    if isinstance(raw, list):
        parts = [p.get("text", "") for p in raw if isinstance(p, dict) and p.get("type") == "text"]
        return "".join(parts).strip()
    return (raw or "").strip()


_CLOUD_RETRY_DELAYS = (2.0, 4.0)


def _split_topic_points(topic):
    """Konu metnini tekrarlanmayacak anlamlı alt maddelere/cümlelere böler."""
    text = (topic or "").strip()
    if not text:
        return []
    raw_lines = [ln.strip() for ln in re.split(r"[\r\n]+", text) if ln.strip()]
    parts = []
    for ln in raw_lines:
        clean_ln = re.sub(r"^\s*(?:[-*•]+|\d+[.)])\s*", "", ln).strip()
        if len(clean_ln) > 90:
            subs = [s.strip() for s in re.split(r"(?<=[.!?;])\s+|\s*;\s*", clean_ln) if s.strip()]
            parts.extend(subs if len(subs) > 1 else [clean_ln])
        elif clean_ln:
            parts.append(clean_ln)
    pts = [p for p in parts if len(p) >= 12]
    return pts or parts


def _split_topic_clauses(topic):
    """Konu metnini cümle ve anlam öbeklerine ayırır (kısa çok-cümleli metinler dahil)."""
    text = (topic or "").strip()
    if not text:
        return []
    raw_lines = [ln.strip() for ln in re.split(r"[\r\n]+", text) if ln.strip()]
    parts = []
    for ln in raw_lines:
        clean_ln = re.sub(r"^\s*(?:[-*•]+|\d+[.)])\s*", "", ln).strip()
        subs = [s.strip() for s in re.split(r"(?<=[.!?;])\s+|\s*;\s*", clean_ln) if s.strip()]
        if len(subs) > 1:
            parts.extend(subs)
        elif len(clean_ln) >= 65 and "," in clean_ln:
            c_subs = [c.strip() for c in clean_ln.split(",") if len(c.strip()) >= 14]
            parts.extend(c_subs if len(c_subs) > 1 else [clean_ln])
        elif clean_ln:
            parts.append(clean_ln)
    pts = [p for p in parts if len(p) >= 10]
    return pts or parts


def _pick_focus_points(topic, used_focuses, k=3):
    """Konuda birden fazla alt madde varsa son seçilenleri tekrar etmeden k odak seçer."""
    pts = _split_topic_points(topic)
    if len(pts) <= 1:
        return []
    count = min(k, max(1, len(pts) - 1)) if len(pts) <= 4 else min(k, len(pts))
    unused = [p for p in pts if p not in used_focuses]
    if len(unused) >= count:
        chosen = random.sample(unused, count)
        used_focuses.extend(chosen)
    else:
        used_pool = [p for p in pts if p not in unused]
        need = min(count - len(unused), len(used_pool))
        chosen = list(unused) + random.sample(used_pool, need)
        random.shuffle(chosen)
        used_focuses[:] = list(chosen)
    return chosen


def _extract_topic_keywords(topic, used_keywords=None, k=3):
    """Konudan özgün anahtar kelimeleri/terimleri çıkarıp tekrar etmeden k adet döndürür."""
    tokens = re.findall(r"[A-Za-zÇĞİÖŞÜçğıöşü0-9%]+", topic or "")
    seen = set()
    uniq = []
    for tok in tokens:
        low = _tr_lower(tok)
        if low in _TR_STOPWORDS or low in seen:
            continue
        is_special = any(ch.isdigit() or ch == "%" for ch in tok) or tok.isupper()
        if len(tok) < 4 and not is_special:
            continue
        seen.add(low)
        uniq.append(tok)
    if len(uniq) <= 1:
        return []
    target_k = min(k, max(1, len(uniq) // 2)) if len(uniq) >= 4 else 1
    used_list = used_keywords if used_keywords is not None else []
    unused = [w for w in uniq if _tr_lower(w) not in used_list]
    if len(unused) >= target_k:
        chosen = random.sample(unused, target_k)
        used_list.extend(_tr_lower(w) for w in chosen)
    else:
        rest = [w for w in uniq if w not in unused]
        need = min(target_k - len(unused), len(rest))
        chosen = list(unused) + random.sample(rest, need)
        used_list[:] = [_tr_lower(w) for w in chosen]
    return chosen


def _pick_diverse_focus(topic, used_focuses, used_keywords):
    """Her üretimde Konu içindeki farklı 1-2 cümleyi ve anahtar kavramları seçer."""
    clauses = _split_topic_clauses(topic)
    focus_str = ""
    if len(clauses) > 1:
        count = 1 if len(clauses) <= 3 else 2
        unused = [c for c in clauses if c not in used_focuses]
        if len(unused) >= count:
            chosen = random.sample(unused, count)
            used_focuses.extend(chosen)
        else:
            rest = [c for c in clauses if c not in unused]
            chosen = list(unused) + random.sample(rest, min(count - len(unused), len(rest)))
            used_focuses[:] = list(chosen)
        focus_str = " | ".join(chosen)
    kw_list = _extract_topic_keywords(topic, used_keywords, k=3)
    return focus_str, ", ".join(kw_list)


def _text_similarity(a, b):
    """İki Türkçe mesaj arasındaki kelime + 2-gram benzerliğini (0..1) ve ortak kalıpları döndür."""
    wa = _tokenize_words(a)
    wb = _tokenize_words(b)
    if not wa or not wb:
        return 0.0, []
    sa = {w for w in wa if len(w) >= 3 and w not in _TR_STOPWORDS} or set(wa)
    sb = {w for w in wb if len(w) >= 3 and w not in _TR_STOPWORDS} or set(wb)
    w_jac = len(sa & sb) / max(1, len(sa | sb))

    ba = {" ".join(wa[i:i + 2]) for i in range(len(wa) - 1)}
    bb = {" ".join(wb[i:i + 2]) for i in range(len(wb) - 1)}
    shared_bg = sorted(ba & bb)
    b_jac = (len(ba & bb) / max(1, len(ba | bb))) if (ba and bb) else w_jac

    score = 0.45 * w_jac + 0.55 * b_jac
    if len(wa) >= 3 and len(wb) >= 3 and wa[:3] == wb[:3]:
        score = min(1.0, score + 0.25)
    elif len(wa) >= 2 and len(wb) >= 2 and wa[:2] == wb[:2]:
        score = min(1.0, score + 0.12)
    shared = list(shared_bg[:4])
    if not shared:
        shared = sorted((sa & sb))[:4]
    return score, shared


def _most_similar_recent(candidate, recent_outputs):
    """Aday metnin son çıktılar içindeki en yüksek benzerlik oranını döndürür."""
    best_sim = 0.0
    best_prev = ""
    best_shared = []
    for prev in (recent_outputs or ()):
        if not prev:
            continue
        sim, shared = _text_similarity(candidate, prev)
        if sim > best_sim:
            best_sim = sim
            best_prev = prev
            best_shared = shared
    return best_sim, best_prev, best_shared


def _build_avoid_directives(recent_outputs, extra_banned=None):
    """Son üretimlerden tekrar eden giriş kalıplarını, son cümleleri ve sık 2-gramları çıkarır."""
    openings = []
    bigram_counts = {}
    closings = []
    for prev in (recent_outputs or ())[-12:]:
        t = (prev or "").strip()
        if not t:
            continue
        words = t.split()
        if words:
            openings.append("'" + " ".join(words[:4]) + "'")
        toks = _tokenize_words(t)
        for i in range(len(toks) - 1):
            bg = toks[i] + " " + toks[i + 1]
            if toks[i] in _TR_STOPWORDS and toks[i + 1] in _TR_STOPWORDS:
                continue
            bigram_counts[bg] = bigram_counts.get(bg, 0) + 1
        sents = [s.strip() for s in re.split(r"[.!?]+", t) if s.strip()]
        if len(sents) >= 2:
            tail = " ".join(sents[-1].split()[:4])
            if tail:
                closings.append("'" + tail + "'")

    parts = []
    if openings:
        parts.append("Açılışlar: " + ", ".join(openings[-5:]))
    repeated_bg = [bg for bg, cnt in sorted(bigram_counts.items(), key=lambda x: -x[1]) if cnt >= 2][:6]
    extra = [x for x in (extra_banned or ()) if x]
    banned_phrases = []
    for ph in repeated_bg + extra:
        if ph not in banned_phrases:
            banned_phrases.append(ph)
    if banned_phrases:
        parts.append("Kalıplar: " + ", ".join("'" + p + "'" for p in banned_phrases[:6]))
    if closings:
        parts.append("Kapanışlar: " + ", ".join(closings[-3:]))
    return " | ".join(parts)


_SIM_RETRY_THRESHOLD = 0.45


def _generate_with_diversity(gen_fn, angle, structure, opening, avoid, temp, recent, catalog, log):
    """Üretilen taslağı son çıktılarla karşılaştırır; çok benzerse farklı açı/yapıyla 1 kez yeniden dener."""
    out1 = gen_fn(angle, structure, opening, avoid, temp)
    recent_list = list(recent or ())
    if not recent_list:
        return out1
    sim1, _, shared = _most_similar_recent(out1, recent_list) if out1 and len(out1) >= 10 else (1.0, "", [])
    if out1 and len(out1) >= 10 and sim1 < _SIM_RETRY_THRESHOLD:
        return out1

    angles, structures, openings = catalog
    if not angles and not structures and not openings:
        return out1

    if out1 and len(out1) >= 10:
        log(f"Benzerlik yüksek (%{int(round(sim1 * 100))}) — farklı yapı ve ifadeyle yeniden üretiliyor...")
    a2 = random.choice([x for x in angles if x != angle] or angles) if angles else angle
    s2 = random.choice([x for x in structures if x != structure] or structures) if structures else structure
    o2 = random.choice([x for x in openings if x != opening] or openings) if openings else opening

    extra = list(shared)
    if out1:
        extra.append(" ".join(out1.split()[:4]))
    avoid2 = _build_avoid_directives(recent_list, extra_banned=extra)
    if avoid and avoid not in avoid2:
        avoid2 = (avoid2 + " | " + avoid) if avoid2 else avoid
    temp2 = min(1.3, round(float(temp) + 0.12, 2))
    out2 = gen_fn(a2, s2, o2, avoid2, temp2)
    if not out2 or len(out2) < 10:
        return out1
    if not out1 or len(out1) < 10:
        return out2
    sim2, _, _ = _most_similar_recent(out2, recent_list)
    return out2 if sim2 <= sim1 else out1


def _build_yz_user_prompt(topic, tags, angle, cap, note, focus="", avoid="",
                          keywords="", structure="", opening="", max_words=MESSAGE_MAX_WORDS):
    """WebGPU ve bulut modeller için ortak kullanıcı istemini kurar."""
    parts = [
        "Konu: " + topic,
        "Hashtagler: " + (tags or "(yok)"),
        "Ana kural: Ana mesajı doğrudan Konu cümlelerinden üret; güçlü, dikkat çekici, anlamlı ve önceki üretimlerden tamamen farklı ifadelerle kısa, tam cümleler kur.",
    ]
    if focus:
        parts.append(
            "Bu paylaşımda özellikle Konu içindeki şu cümlelere odaklan (tüm maddeleri listeleme): " + focus
        )
    if keywords:
        parts.append("Öne çıkarılacak konu kelimeleri: " + keywords)
    if structure:
        parts.append("Mesaj yapısı: " + structure)
    if opening:
        parts.append("Açılış kuralı: " + opening)
    parts.append("Üslup yönergesi: " + angle)
    parts.append(
        f"Uzunluk: {note}. Kesinlikle en fazla {int(max_words)} kelime ve yaklaşık {cap} karakter; "
        "kısa cümleler kur, cümleleri ASLA yarım bırakma."
    )
    if avoid:
        parts.append("Önceki şu başlangıçları ve kalıpları TEKRARLAMA: " + avoid)
    parts.append("Çıktı:")
    return "\n".join(parts)


_IMAGE_STYLES = (
    # --- Mevcut yaratıcı & editöryal stiller (16)
    "bold high-contrast social media editorial graphic poster putting the post's main subject center-stage with crisp bold condensed sans-serif Turkish headline text",
    "futuristic AI holographic concept art blending luminous neural light geometry around the post's core subject and floating translucent display typography in crisp Turkish",
    "cinematic anamorphic wide-angle film still with dramatic storytelling light, deep atmospheric perspective, and bold clean Turkish title lettering",
    "surreal 3D editorial render (Octane-style) with tactile materials, dramatic studio rim lighting, and clean bold Turkish slogan typography",
    "intricate isometric miniature diorama photograph illuminated like a dramatic theater stage set, carrying a bold razor-sharp Turkish headline banner",
    "cyber-editorial nocturnal metropolis scene with towering translucent hologram projection bearing clean glowing Turkish lettering",
    "dramatic museum-gallery conceptual art installation photograph featuring a topic-true central piece and crisp lit Turkish title plaque",
    "bold Swiss modernist geometric Bauhaus graphic composition framing the post's central subject with razor-sharp sans-serif Turkish display text",
    "expressive painted graphic-novel noir panel illustration with rich ink shadows, selective warm amber glow, and crisp integrated Turkish typography",
    "monumental architectural projection-mapping artwork beamed onto a textured city facade at twilight displaying sharp luminous Turkish headline letters",
    "ai-augmented surreal prism & light-beam conceptual artwork where glowing digital data streams crystallize cleanly around the main human subject and Turkish slogan",
    "symbolic fine-art tabletop macro still-life photography with dramatic chiaroscuro shadows and clean stamped bold Turkish display lettering",
    "retro-futuristic vintage print archive fused with sleek glowing digital telemetry screens and a clean bold Turkish editorial banner",
    "atmospheric wide editorial scene with deep natural perspective, balanced foreground focus on the post's core subject, and crisp floating Turkish typography",
    "layered rain-streaked glass double-exposure editorial photography blending urban silhouettes with crisp luminous white Turkish display text",
    "stylized neo-fresco / modern street mural artwork stretched across a dramatic urban archway bearing clean painted bold Turkish lettering",
    # --- Gerçek dünya fotoğrafçılığı & belgesel kareler (18)
    "authentic 35mm street documentary photograph shot on Kodak Portra 400 with natural overcast daylight, real urban textures, and an illuminated street-side billboard displaying crisp Turkish headline text",
    "natural-light photojournalistic wide shot with real everyday human surroundings, honest grain, shallow depth of field, and a physical printed shopfront banner bearing bold Turkish lettering",
    "candid real-world documentary close-up photograph of authentic everyday objects directly tied to the post on a sunlit wooden table, natural window shadows, and an embossed bold Turkish card headline",
    "authentic architectural street photograph of a weathered stone and glass building facade with real weathered signage and a crisp modern poster board reading bold Turkish text",
    "unposed real-life rainy afternoon city photograph capturing genuine asphalt reflections, pedestrians blurred in motion, and a backlit bus-stop lightbox poster in bold Turkish",
    "warm golden-hour real-world outdoor photography with realistic atmospheric haze, authentic street furniture, and a hand-painted enamel wall plaque carrying crisp Turkish letters",
    "honest indoor documentary photograph lit solely by natural morning light pouring through sheer curtains onto real dust and wood grain, with framed bold Turkish typography on the wall",
    "crisp real-world macro photograph of authentic paper documents, everyday tools, and personal items under soft studio daylight with sharp stamped Turkish lettering",
    "realistic 50mm handheld urban twilight photograph showing genuine warm shop lights, soft cool air atmosphere, and a clear LED window sign displaying crisp Turkish text",
    "authentic daytime civic plaza documentary photograph with real sandstone steps, long afternoon shadows, and an architectural pedestal plaque engraved with bold Turkish lettering",
    "real-world café window reflection photograph blending genuine interior warmth with busy street silhouettes outside and crisp white frosted-glass Turkish display typography",
    "true-to-life outdoor afternoon documentary photograph on a real neighborhood street with natural open daylight, authentic urban textures, and a clean street-side placard in bold Turkish",
    "authentic courtroom-steps or public-building exterior photojournalism with crisp natural shadows, granite balustrades, and a clean vertical fabric street banner reading Turkish text",
    "realistic analog medium-format lifestyle still life inside an ordinary living room with natural household items and a crisp printed newspaper or card bearing bold Turkish words",
    "genuine overcast public-transit documentary photograph with brushed stainless pillars, damp concrete tiles, and an overhead digital information board showing crisp Turkish text",
    "natural-light artisanal workshop or desk photograph capturing authentic tools, hands at work, and a crisp printed sign reading bold Turkish typography",
    "candid real-world glass atrium photograph looking at steel walkways and overcast skylight with a suspended minimalist glass banner featuring crisp Turkish text",
    "authentic late-night wet-pavement photograph illuminated by real sodium streetlamps and brake-light bokeh, anchored by a clear street-corner display poster in bold Turkish",
    # --- Ek yaratıcı, fiziksel & YZ karma stiller (14)
    "tactile handcrafted claymation / stop-motion miniature scene photographed with soft real studio spotlights and a carved wooden Turkish headline sign",
    "split-diopter 70mm cinema frame balancing crisp foreground topic detail against supporting architectural depth and clean cinema-grade Turkish display lettering",
    "sculptural kintsugi ceramic & brushed steel conceptual photograph on dark linen with soft directional light and gold-leaf embossed Turkish typography",
    "layered backlit papercut lightbox shadow-box artwork with warm glowing depth planes and razor-sharp silhouette-cut Turkish headline text",
    "cyanotype Prussian-blue architectural blueprint illustration overlaid with crisp white technical drafting lines and bold stenciled Turkish display lettering",
    "augmented-reality smart-glass perspective photograph where real-world topic scenes are overlaid by crisp luminous cyan AI telemetry graphics and floating Turkish text",
    "stained-glass and leaded brass artisanal light panel photographed against natural morning sun, framing a short luminous Turkish slogan in clean modern lettering",
    "high-contrast monochrome silver-gelatin editorial composition featuring dramatic spotlight beam, crisp physical realism, and stark red/white Turkish headline text",
    "kinetic mechanical flip-board / split-flap display detail rendered in ultra-sharp photorealistic detail displaying a bold yellow-on-black Turkish slogan",
    "translucent frosted glass and warm amber-lit studio photography with crisp laser-etched Turkish typography framing the central subject",
    "mid-century European constructivist screenprint poster with authentic halftone paper grain, limited terracotta-cobalt palette, and bold geometric Turkish headline text",
    "editorial tilt-shift real-world overhead photograph turning a real-life street or workplace scene into a vivid diorama with crisp floating Turkish display text",
    "ai-neural luminous light-thread visual framing inside a real modern studio setting where fine glowing lines highlight crisp Turkish letters",
    "classic warm oil-and-impasto editorial canvas painting with visible brushwork, dramatic Rembrandt side-lighting, and crisp painted banner typography in Turkish",
)

_IMAGE_ENVIRONMENTS = (
    # --- Konuya uyumlu genel & belgesel arka planlar (14)
    "a subject-authentic real-world setting matching the post's exact scene under natural overcast daylight and soft shadows",
    "a realistic indoor workspace or study desk lit by a warm lamp with everyday topic-relevant items around the main subject",
    "a sunlit Istanbul neighborhood corner café terrace with cast-iron tables, plane-tree shade, and quiet morning light",
    "a worn wooden kitchen table beside a rain-spotted apartment window overlooking city rooftops at overcast dusk",
    "the wide limestone steps and tall columns of a historic public building square bathed in crisp late-afternoon sunlight",
    "a realistic glass-walled urban bus stop shelter along a damp asphalt avenue as evening headlights streak past",
    "a modest home study desk illuminated by a warm brass banker's lamp, surrounded by stacked notebooks and a wall clock",
    "a clean bright editorial studio tabletop backdrop with soft directional key light framing the central subject clearly",
    "a sleek futuristic AI-augmented studio environment with subtle dark glass reflections and crisp ambient rim lighting",
    "a quiet municipal waiting hall with rows of empty oak benches and tall windows casting diagonal sunbeams across tiles",
    "a crisp outdoor city street and sidewalk beside real storefronts in late-afternoon daylight",
    "an ordinary commuter station concourse or covered walkway with clean concrete paving and subtle natural haze",
    "a sunlit modern glass atrium with steel balconies, indoor greenery, and clean overcast skylight",
    "a dramatic minimalist art gallery pedestal lit cleanly by warm architectural spotlights",
    # --- Gerçek dünya günlük & kamusal mekânlar (18)
    "a real-world university or archive reading hall with green glass desk lamps, long oak tables, and blurred bookshelves behind",
    "a warm golden-hour neighborhood street promenade with autumn plane leaves and candid pedestrians softly out of focus",
    "an exterior downtown commercial avenue sidewalk with polished stone facade and honest city depth",
    "a quiet evening stone plaza in blue hour with warm apartment windows glowing softly in the distance",
    "an open-air city rooftop terrace overlooking mid-rise neighborhood apartments under a crisp twilight sky",
    "a realistic neighborhood shopfront or service counter interior with honest natural afternoon daylight",
    "a clean sunlit indoor conference or briefing table with natural wood grain and crisp shallow depth of field",
    "an authentic workshop, lab, clinic, or craft counter interior suited directly to the post's subject in soft background bokeh",
    "a serene dark slate studio surface lit from above by a softbox beam isolating the unmistakable primary subject",
    "a bright daylight courtyard with textured stone paving and clean diagonal shadows framing the foreground",
    "a cozy rainy twilight window view looking out toward soft blurred evening traffic lights",
    "a sleek modern digital workstation softly glowing in cool cyan and neutral white studio tones",
    "a quiet morning neighborhood market street just before rush hour with warm practical lantern glow",
    "a calm rain-washed city boulevard after a brief shower reflecting soft amber streetlamps and clear evening sky",
    "a balanced natural-and-tungsten home living room table with honest everyday domestic warmth",
    "a crisp daylight outdoor boulevard corner with clear natural perspective and subtle city depth behind the hero subject",
    "a weathered architectural doorway opening onto natural morning light with tactile plaster and stone textures",
    "a bright high-contrast editorial seamless backdrop putting 100% visual focus on concrete topic-matched props",
    # --- Ek temiz editoryal & YZ destekli ortamlar (10)
    "a translucent dark glass editorial stage where restrained luminous AI grid lines softly frame the real physical subject",
    "a misty calm early-morning city avenue where focused foreground light separates the hero subject from soft ambient fog",
    "a soft cream linen and natural oak tabletop bathed in diffused afternoon window light for crisp journalistic clarity",
    "a warm terracotta and stone urban balcony overlooking quiet city rooftops in golden hour haze",
    "a clean monochrome silver-lit architectural hall with subtle glass reflections framing the core topic",
    "a moody twilight interior corridor lit by a warm doorway glow contrasting against cool neutral ambient shadows",
    "a crisp editorial data-and-newsroom desk blending real printed pages with clean softly glowing glass panels",
    "a sunlit glass-walled public plaza walkway under fresh overcast clouds and honest everyday street rhythm",
    "an uncluttered matte slate and brushed-brass backdrop keeping all viewer focus on the main subject and Turkish title",
    "a photorealistic modern showcase room combining authentic tangible topic items with restrained holographic UI annotations",
)

_IMAGE_METAPHOR_DIRECTIONS = (
    # --- Ana konuyu ön plana çıkaran yan görsel zenginleştirme yönleri (10)
    "hero subject first, enriched with authentic everyday surrounding objects closely tied to the post's topic in soft focus",
    "supporting foreground context: include subtle real human details (hands, notes, coffee glass, or topic tools) framing the main scene",
    "subtle background storytelling: show secondary people, screens, or civic context softly blurred behind the unmistakable primary subject",
    "time and persistence accent: add natural supporting cues like a wall clock, desk calendar, or long afternoon shadows beside the core subject",
    "digital-to-real bridge: surround the primary real-world subject with crisp, subtle translucent AI data lines without obscuring it",
    "focused light contrast: cast a clear warm beam directly onto the main subject while cooler muted tones sit in the supporting background",
    "shared solidarity framing: complement the focal subject with subtle secondary figures or matching items arranged harmoniously in the midground",
    "tactile paper and document nuance: layer topic-accurate printed pages, receipts, or notebooks neatly as secondary props beside the hero subject",
    "glass reflection depth: capture honest window or surface reflections adding secondary urban or daily-life texture around the core subject",
    "candid human gesture: show expressive natural hands working, holding, or pointing calmly around the primary topic element",
    # --- Somut günlük destekleyici detay yönleri (12)
    "clean architectural framing: use natural doorways, window frames, or stone pillars as leading lines pointing straight to the hero subject",
    "warm domestic contrast: place modest warm household lighting and personal items gently beside the main subject to anchor human impact",
    "scale and perspective punch: frame tightly on the unmistakable primary subject while honest real-world surroundings establish stakes behind it",
    "focused documentary detail: highlight authentic paper grain, metal texture, or screen clarity on the main subject with clean uncluttered edges",
    "threshold & padlock accent: include a realistic closed door, glass barrier, or weathered brass padlock purely as a subtle secondary cue if fitting",
    "translucent truth-lens highlight: use a clean spotlight or optical magnifier accent drawing attention directly to the key real-world detail",
    "hopeful horizon break: open the secondary background softly toward clear daylight or morning sky behind the central subject",
    "everyday pocket & desk reality: include a worn leather wallet, house key, or pen as modest natural foreground context supporting the main scene",
    "movement vs stillness: keep the primary subject razor-sharp in front while secondary background passersby or city traffic softly blur in motion",
    "proportion and fairness cue: balance secondary background objects cleanly around the main subject to subtly echo weight, care, or accountability",
    "clear transparency accent: let clean glass panes, crystal light, or open windows reinforce honesty and clarity around the primary topic",
    "layered depth planes: pair subtle topic-matched foreground frame elements, crisp central subject, and contextual everyday background",
    # --- Ek atmosferik & YZ destekli yan görsel yönler (8)
    "morning light renewal: wash the main subject in fresh golden sunrise light casting crisp grounding shadows across real textures",
    "quiet evening vigil: bathe the outer frame in calm dusk blue while warm practical light illuminates the central subject clearly",
    "community footprint: show natural secondary signs of collective daily life—chairs, desks, footsteps, or neighborhood facades—supporting the focus",
    "journalistic witness framing: compose as a decisive real-world moment where secondary environmental signs and clocks anchor time and place",
    "clean visual echo: repeat subtle secondary shapes or light lines in the background so the eye stays locked on the hero subject",
    "tactile care & resilience: add honest small signs of maintenance, persistence, or craft as supporting details beside the primary subject",
    "bokeh subject isolation: soften busy background elements into clean creamy depth of field so the hero subject and Turkish slogan dominate",
    "futuristic AI clarity overlay: add restrained glowing wireframe or geometric light accents strictly as secondary enhancements around the real topic",
)


def _cloud_headers(api_key, is_openrouter=False):
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + api_key,
        "User-Agent": "XPoster/1.0",
    }
    if is_openrouter:
        headers["HTTP-Referer"] = "http://localhost"
        headers["X-Title"] = "X Poster"
    return headers


def _post_json_with_retry(url, payload, headers, timeout=180, advance_codes=()):
    """JSON POST isteğini 429/5xx geçici hatalarında bekleterek yineler."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    for try_idx in range(len(_CLOUD_RETRY_DELAYS) + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8")), None
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            if e.code in (429, 502, 503, 504):
                if try_idx < len(_CLOUD_RETRY_DELAYS):
                    time.sleep(_CLOUD_RETRY_DELAYS[try_idx])
                    continue
                msg = ("bulut sağlayıcı istek sınırına ulaştı (HTTP 429 — kısa süre bekleyip tekrar deneyin)"
                       if e.code == 429 else f"bulut sağlayıcı geçici hata verdi (HTTP {e.code})")
                raise RuntimeError(f"{msg}: {detail}")
            err = RuntimeError(f"bulut sağlayıcı hata verdi (HTTP {e.code}): {detail}")
            if e.code in advance_codes:
                return None, err
            raise err
        except urllib.error.URLError as e:
            raise RuntimeError(f"bulut sağlayıcıya ulaşılamadı: {e.reason}")
    raise RuntimeError("bulut çağrısı başarısız")


def _cloud_chat(base_url, api_key, model, system, user, timeout=180, temperature=1.0):
    """OpenAI uyumlu /chat/completions çağrısı (stdlib, ek bağımlılık yok).
    OpenRouter'da reasoning kapama/azaltma seçeneklerini sırayla dener;
    boş veya hata yanıtlarında teşhis bilgisini hata mesajına ekler."""
    url = base_url.strip().rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    is_or = "openrouter" in host
    temp = max(0.0, min(2.0, float(temperature)))

    msgs = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    base_payload = {
        "model": model,
        "messages": msgs,
        "temperature": round(temp, 2),
        "top_p": 0.92,
        "presence_penalty": 0.55,
        "frequency_penalty": 0.45,
        "max_tokens": 4096,   # düşünme (reasoning) zorunlu modeller için bol tutulur
    }
    stripped_payload = {
        "model": model,
        "messages": msgs,
        "temperature": round(temp, 2),
        "max_tokens": 4096,
    }
    # OpenRouter: önce reasoning'i tamamen kapat (örn. ling-3.2), reddederse minimal'e
    # düşür (örn. ernie), olmazsa exclude / sade gövdeyle devam et.
    attempts = []
    if is_or:
        for r_cfg in (
            {"enabled": False},
            {"effort": "minimal", "exclude": True},
            {"exclude": True},
        ):
            p = dict(base_payload)
            p["reasoning"] = r_cfg
            attempts.append(p)
    attempts.append(dict(base_payload))
    attempts.append(stripped_payload)

    headers = _cloud_headers(api_key, is_openrouter=is_or)
    last_err = None
    for idx, payload in enumerate(attempts):
        has_next = idx < len(attempts) - 1
        adv = (400, 404, 422) if has_next else ()
        data, err = _post_json_with_retry(url, payload, headers, timeout=timeout, advance_codes=adv)
        if data is None:
            last_err = err
            continue

        snippet = json.dumps(data, ensure_ascii=False)[:300]
        if isinstance(data, dict) and data.get("error"):
            e0 = data["error"]
            msg = e0.get("message") if isinstance(e0, dict) else str(e0)
            last_err = RuntimeError(f"sağlayıcı hata döndürdü: {str(msg)[:200]} | ham: {snippet}")
            err_code = e0.get("code") if isinstance(e0, dict) else None
            if err_code in (400, 404, 422) and has_next:
                continue
            raise last_err
        try:
            choice = data["choices"][0]
            msg = choice.get("message") or {}
            content = _extract_choice_content(msg)
        except Exception:
            raise RuntimeError("bulut yanıtı beklenmedik biçimde | ham: " + snippet)
        if content:
            return content
        reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
        extra = " (yalnızca düşünme çıktısı verdi — normal bir sohbet modeli kullanın)" if reasoning else ""
        last_err = RuntimeError("bulut model BOŞ yanıt döndürdü" + extra + " | ham: " + snippet)
        if has_next:
            continue
        raise last_err

    raise last_err or RuntimeError("bulut çağrısı başarısız")


def _openrouter_images_url(base_url):
    """OpenRouter temel adresinden /api/v1/images uç noktasını üretir."""
    u = (base_url or "").strip().rstrip("/")
    if "openrouter" not in u.lower():
        return OPENROUTER_IMAGES_URL
    if u.endswith("/chat/completions"):
        u = u[: -len("/chat/completions")]
    if u.endswith("/images"):
        return u
    if re.search(r"/v\d+$", u):
        return u + "/images"
    p = urllib.parse.urlparse(u)
    return f"{p.scheme}://{p.netloc}/api/v1/images"


def _images_endpoint_url(base_url):
    """Verilen görsel sağlayıcı temel adresinden uygun /images veya /images/generations uç noktasını çözer."""
    u = (base_url or "").strip().rstrip("/")
    if not u:
        return OPENROUTER_IMAGES_URL
    if u.endswith("/chat/completions"):
        u = u[: -len("/chat/completions")]
    if u.endswith("/images") or u.endswith("/images/generations"):
        return u
    if "openrouter" in u.lower():
        return _openrouter_images_url(u)
    return u + "/images/generations"


def _next_image_style(used_styles):
    return _pick_from_pool(_IMAGE_STYLES, used_styles, 24, _IMAGE_STYLES[0])


def _next_image_env(used_envs):
    return _pick_from_pool(_IMAGE_ENVIRONMENTS, used_envs, 21, _IMAGE_ENVIRONMENTS[0])


def _next_image_metaphor(used_metaphors):
    return _pick_from_pool(_IMAGE_METAPHOR_DIRECTIONS, used_metaphors, 15, _IMAGE_METAPHOR_DIRECTIONS[0])


def _strip_social_tokens(text):
    t = re.sub(r"https?://\S+", " ", text or "")
    t = re.sub(r"[#@][\wçğıöşüÇĞİÖŞÜ]+", " ", t)
    return " ".join(t.split()).strip()


_IMAGE_SCENE_SYSTEM = (
    "You are a visual art director creating faithful, high-impact editorial images for Turkish social media (X) posts.\n"
    "PRIMARY RULE — STAY DIRECTLY ON THE POST'S MAIN SUBJECT:\n"
    "The user's Turkish post IS the centerpiece and hero subject (~65-70% of the visual composition). "
    "Directly depict the exact topic, situation, concrete people/roles (no real politicians or celebrities), objects, "
    "tools, screens, documents, or real-world scene that the Turkish post talks about so a viewer immediately recognizes the post's exact topic.\n"
    "DO NOT drift into unrelated generic metaphors or random landscapes (no random oceans, canyons, lighthouses, mountain passes, "
    "labyrinths, or sailboats unless the post itself mentions them).\n"
    "Use the requested Style, Setting, and Supporting Direction STRICTLY as secondary enrichment (yan görseller): photographic craft, "
    "lighting, depth, subtle background life, and small complementary props framing around the unmistakable core subject.\n"
    "Rules:\n"
    "1) Distill ONE short, punchy Turkish headline/slogan directly reflecting the post's core point (2 to 4 short words MAX, "
    "under 24 characters, ALL CAPS in accurate Turkish alphabet with Ç, Ğ, İ, Ö, Ş, Ü — e.g. \"EMEĞİMİZE SAHİP ÇIK\", \"GERÇEKLER GÖRÜNÜR OLSUN\").\n"
    "2) Integrate ONLY that exact Turkish slogan naturally into the artwork inside quotes, e.g. reading \"<SLOGAN>\", "
    "displayed cleanly as bold typography, physical sign, illuminated screen/board, or editorial headline.\n"
    "3) Write ONE richly detailed 130-170 word (around 150 words) English prompt: Begin immediately in the first 1-2 sentences "
    "with the unmistakable main foreground subject directly visualizing what the Turkish post says; then enrich around it with authentic "
    "supporting details (yan görseller), layered real-world or stylistic environment, natural or dramatic lighting, lens depth, and color mood "
    "following the requested Style, Setting, and Supporting Direction while avoiding any recently used details listed below.\n"
    "4) Keep focus strongly grounded in the post's actual message; when real-world photography style is requested keep everything true-to-life, "
    "and when conceptual/AI style is requested weave sleek AI holographic, neural, or 3D accents cleanly around the post's real subject.\n"
    "5) NEVER depict real politicians/public figures; exclude hashtags, @mentions, URLs, random tiny illegible text, and watermarks.\n"
    "6) Reply ONLY with the final image prompt in one single rich paragraph — no quotes wrapping the whole response, no preamble or labels."
)

_IMAGE_SCENE_FALLBACK_MODELS = (
    "baidu/ernie-5.5-flash-preview:free",
    "inclusionai/ling-3.2-flash:free",
)


def _tr_upper(text):
    return (text or "").replace("i", "İ").replace("ı", "I").upper()


def _extract_short_turkish_headline(text):
    """Mesajdan afiş/görsel içine sığacak 2-5 kelimelik vurucu Türkçe başlık çıkarır."""
    cleaned = _strip_social_tokens(text)
    if not cleaned:
        cleaned = " ".join((text or "").replace("#", " ").replace("@", " ").split()).strip()
    parts = [p.strip(" .,!?:;\"'") for p in re.split(r"[.!?\n;]+", cleaned) if p.strip(" .,!?:;\"'")]
    pick = ""
    for p in parts:
        words = p.split()
        if 2 <= len(words) <= 5:
            pick = p
            break
    if not pick:
        words = (parts[0] if parts else cleaned).split()
        pick = " ".join(words[:4])
    return _tr_upper(pick)


def _clean_msg_for_image(message):
    msg_clean = _strip_social_tokens(message)
    if not msg_clean:
        msg_clean = " ".join((message or "").replace("#", " ").replace("@", " ").split()).strip()
    if len(msg_clean) > 560:
        msg_clean = msg_clean[:560].rsplit(" ", 1)[0]
    return msg_clean


def _build_image_prompt(message, used_styles, used_focuses=None, env="", metaphor=""):
    """Mesaj kutusundaki metni ana konu yapıp yan görseller + Türkçe sloganla yerel görsel istemi kurar."""
    style = _next_image_style(used_styles) if isinstance(used_styles, list) else str(used_styles)
    env_pick = env or random.choice(_IMAGE_ENVIRONMENTS)
    met_pick = metaphor or random.choice(_IMAGE_METAPHOR_DIRECTIONS)
    msg_clean = _clean_msg_for_image(message)
    focus_pts = _pick_focus_points(msg_clean, used_focuses, k=1) if (used_focuses is not None and msg_clean) else []
    core = focus_pts[0] if focus_pts else msg_clean
    slogan = _extract_short_turkish_headline(core)
    slogan_part = f', featuring crisp bold integrated typography reading "{slogan}"' if slogan else ""
    prompt = (
        f"Main central visual subject directly depicting the post's core message: {core[:260]}{slogan_part}. "
        f"Visual presentation: {style}, set in a topic-compatible {env_pick}, subtly expressing {met_pick}. "
        "Enriched with authentic supporting background details framing the core subject, natural lighting, ultra sharp, no watermark."
    )
    return prompt, style


def _translate_message_to_image_prompt(message, api_key, base_url="", model="",
                                       style="", focus="", log=None,
                                       env="", metaphor="", avoid_scenes=""):
    """Türkçe mesajı ana görsel özne yapıp yan görseller/YZ stiliyle zenginleştirilmiş İngilizce görsel istemine çevirir."""
    msg_clean = _clean_msg_for_image(message)
    if not msg_clean:
        return _build_image_prompt(message, style or _IMAGE_STYLES[0], env=env, metaphor=metaphor)[0]

    chosen_style = style or random.choice(_IMAGE_STYLES)
    chosen_env = env or random.choice(_IMAGE_ENVIRONMENTS)
    chosen_metaphor = metaphor or random.choice(_IMAGE_METAPHOR_DIRECTIONS)
    suggested_slogan = _extract_short_turkish_headline(focus or msg_clean)
    user = (
        f"Turkish post (MUST be the primary, unmistakable central subject of the image):\n{msg_clean}\n"
        + (f"\nCore focus line (anchor the hero foreground scene directly on this): {focus}\n" if focus else "")
        + (f"\nSuggested short Turkish headline (adjust if helpful, 2-4 words): \"{suggested_slogan}\"\n" if suggested_slogan else "")
        + "\nSecondary visual enrichment directions (enrich framing, atmosphere & supporting details around the main subject — NEVER replace the core topic with unrelated scenery):\n"
        + f"Creative medium & style: {chosen_style}\n"
        + f"Environment / setting: {chosen_env}\n"
        + f"Visual metaphor direction: {chosen_metaphor}\n"
        + (f"\nDo NOT repeat scenes, secondary objects, or layouts from recent images:\n{avoid_scenes}\n" if avoid_scenes else "")
        + "\nWrite one richly detailed (~150 words) Recraft image prompt. Open immediately with concrete depictions of what the Turkish post is literally about as the dominant subject, "
          "then weave in supporting props/background detail, lighting, texture, ONE short uppercase Turkish slogan in quotes, and no watermark:"
    )

    candidates = []
    b_clean = (base_url or "").strip().rstrip("/") or DEFAULT_IMAGES_BASE_URL
    m_clean = (model or "").strip()
    if m_clean:
        candidates.append((b_clean, m_clean))
    b_low = b_clean.lower()
    if "openrouter" in b_low:
        for fb in _IMAGE_SCENE_FALLBACK_MODELS:
            pair = (b_clean, fb)
            if pair not in candidates:
                candidates.append(pair)
    elif "api.openai.com" in b_low and not m_clean:
        candidates.append((b_clean, "gpt-4o-mini"))

    for c_base, c_model in candidates:
        try:
            raw = _cloud_chat(c_base, api_key, c_model, _IMAGE_SCENE_SYSTEM, user, timeout=45, temperature=1.0)
            cleaned = re.sub(r"^(?:image\s*)?prompt\s*:\s*", "", (raw or "").strip(), flags=re.I)
            cleaned = " ".join(cleaned.strip('` ').split())
            if cleaned.startswith('"') and cleaned.endswith('"') and cleaned.count('"') == 2:
                cleaned = cleaned[1:-1].strip()
            if len(cleaned) >= 20:
                if "watermark" not in cleaned.lower():
                    cleaned += ", ultra sharp, no watermark"
                if len(cleaned) > 1500:
                    cleaned = cleaned[:1500].rsplit(" ", 1)[0]
                return cleaned
        except Exception as e:
            if log:
                log(f"Sahne çevirisi ({c_model}) atlandı: {str(e)[:80]}")
            continue

    if log:
        log("İngilizce sahne çevirisi alınamadı — doğrudan mesajla görsel üretiliyor.")
    return _build_image_prompt(msg_clean, chosen_style, env=chosen_env, metaphor=chosen_metaphor)[0]


def _decode_data_uri(uri):
    m = re.match(r"^data:([^;]+);base64,(.+)$", uri or "", re.S)
    if not m:
        return None, ""
    return base64.b64decode(m.group(2)), m.group(1).lower()


def _extract_generated_image_bytes(data):
    """OpenRouter /images (veya multimodal chat) yanıtından ham görsel baytlarını çıkarır."""
    snippet = json.dumps(data, ensure_ascii=False)[:300]
    if isinstance(data, dict) and data.get("error"):
        e0 = data["error"]
        msg = e0.get("message") if isinstance(e0, dict) else str(e0)
        raise RuntimeError(f"görsel sağlayıcı hata döndürdü: {str(msg)[:200]} | ham: {snippet}")
    items = data.get("data") if isinstance(data, dict) else None
    if isinstance(items, list) and items:
        d0 = items[0] if isinstance(items[0], dict) else {}
        mtype = (d0.get("media_type") or "").lower()
        if d0.get("b64_json"):
            return base64.b64decode(d0["b64_json"]), (mtype or "image/webp")
        url_val = d0.get("url") or ""
        if url_val.startswith("data:"):
            raw, dtype = _decode_data_uri(url_val)
            if raw:
                return raw, (dtype or mtype or "image/png")
        if url_val.startswith("http"):
            with urllib.request.urlopen(urllib.request.Request(url_val, headers={"User-Agent": "XPoster/1.0"}), timeout=60) as r:
                return r.read(), (r.headers.get_content_type() or mtype or "image/png").lower()
    # Alternatif multimodal chat biçimi desteği
    try:
        imgs = data["choices"][0]["message"].get("images") or []
        u = (imgs[0].get("image_url") or {}).get("url") or ""
        if u.startswith("data:"):
            raw, dtype = _decode_data_uri(u)
            if raw:
                return raw, dtype
    except Exception:
        pass
    raise RuntimeError("görsel API çıktısında resim verisi bulunamadı | ham: " + snippet)


def _detect_image_ext(raw_bytes, media_type=""):
    mt = (media_type or "").lower()
    if "png" in mt or raw_bytes.startswith(b"\x89PNG"):
        return ".png"
    if "jpeg" in mt or "jpg" in mt or raw_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if "gif" in mt or raw_bytes.startswith(b"GIF8"):
        return ".gif"
    if "webp" in mt or (len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP"):
        return ".webp"
    return ".png"


def _prune_generated_dir(out_dir, keep=12):
    try:
        files = [os.path.join(out_dir, n) for n in os.listdir(out_dir)]
        files = [p for p in files if os.path.isfile(p)]
        if len(files) <= keep:
            return
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for old in files[keep:]:
            try:
                os.remove(old)
            except Exception:
                pass
    except Exception:
        pass


def _save_generated_image(raw_bytes, media_type="", out_dir=GENERATED_DIR):
    os.makedirs(out_dir, exist_ok=True)
    ext = _detect_image_ext(raw_bytes, media_type)
    size = None
    if _PIL_OK:
        try:
            with _PilImage.open(io.BytesIO(raw_bytes)) as im:
                size = im.size
                if len(raw_bytes) > MAX_MEDIA_BYTES:
                    buf = io.BytesIO()
                    im.convert("RGB").save(buf, format="JPEG", quality=90, optimize=True)
                    raw_bytes = buf.getvalue()
                    ext = ".jpg"
        except Exception:
            pass
    name = f"yz_img_{time.strftime('%Y%m%d_%H%M%S')}_{random.randint(1000, 9999)}{ext}"
    path = os.path.join(out_dir, name)
    with open(path, "wb") as f:
        f.write(raw_bytes)
    _prune_generated_dir(out_dir, keep=12)
    return path, size


def _generate_cloud_image(api_key, prompt, aspect_ratio, base_url=OPENROUTER_IMAGES_URL,
                          model=IMAGE_MODEL, out_dir=GENERATED_DIR, timeout=120):
    """Görsel API (/api/v1/images veya OpenAI uyumlu /images/generations) ile görsel üretir ve diske kaydeder."""
    url = _images_endpoint_url(base_url)
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    is_or = "openrouter" in host
    headers = _cloud_headers(api_key, is_openrouter=is_or)
    chosen_model = (model or "").strip() or IMAGE_MODEL
    if is_or or url.endswith("/images"):
        payloads = [{
            "model": chosen_model,
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
        }]
    else:
        sz_std = "1024x1536" if aspect_ratio == "9:16" else "1536x1024"
        sz_alt = "1024x1792" if aspect_ratio == "9:16" else "1792x1024"
        payloads = [
            {"model": chosen_model, "prompt": prompt, "size": sz_std, "n": 1},
            {"model": chosen_model, "prompt": prompt, "size": sz_alt, "n": 1},
            {"model": chosen_model, "prompt": prompt, "aspect_ratio": aspect_ratio},
        ]
    data = None
    last_err = None
    for idx, payload in enumerate(payloads):
        adv = (400, 422) if idx < len(payloads) - 1 else ()
        data, err = _post_json_with_retry(url, payload, headers, timeout=timeout, advance_codes=adv)
        if data is not None:
            break
        last_err = err
    if data is None:
        raise last_err or RuntimeError("görsel API çağrısı başarısız")
    raw_bytes, mtype = _extract_generated_image_bytes(data)
    path, size = _save_generated_image(raw_bytes, mtype, out_dir=out_dir)
    return {"path": path, "aspect_ratio": aspect_ratio, "size": size, "model": chosen_model}


class _SttCancelled(Exception):
    pass


def _find_local_tab(context, path_prefix):
    base = local_base_url()
    for p in getattr(context, "pages", ()):
        if p.is_closed():
            continue
        parsed = urllib.parse.urlparse(p.url or "")
        if f"{parsed.scheme}://{parsed.netloc}" == base and (parsed.path or "").startswith(path_prefix):
            return p
    return None


def _close_local_tabs(context, path_prefix, keep_sid=None):
    """Chrome'da kalmış/askıda yerel uygulama sekmelerini temizle (yalnızca 127.0.0.1/<path_prefix>)."""
    closed = 0
    for p in list(getattr(context, "pages", ())):
        try:
            if p.is_closed():
                continue
            parsed = urllib.parse.urlparse(p.url or "")
            if parsed.hostname != "127.0.0.1" or not (parsed.path or "").startswith(path_prefix):
                continue
            if keep_sid is not None:
                try:
                    sid = p.evaluate("() => window._xpostSid ?? null")
                    if sid == keep_sid:
                        continue
                except Exception:
                    pass
            p.close()
            closed += 1
        except Exception:
            pass
    return closed


WEB_TAB_STALL_TIMEOUT = 180.0   # İlerleme değişmeden en fazla 3 dk bekle
WEB_TAB_MAX_TIMEOUT = 1800.0    # Azami toplam yükleme süresi (30 dk)


def _ensure_web_tab(
    context,
    log,
    *,
    url,
    path_prefix,
    ready_fn_js,
    version_var,
    version,
    is_ready_js,
    start_load_js,
    get_error_js,
    get_progress_js,
    prep_msg,
    ready_msg,
    err_prefix,
    tab_closed_msg,
    cancel_cb=None,
    stall_timeout=None,
    max_timeout=None,
):
    """YZ veya STT WebGPU sekmesini açar/bulur ve modeli yükler."""
    if not _ensure_local_server():
        raise RuntimeError(f"Yerel HTTP sunucusu başlatılamadı (port {YZ_PORT}): {_yz_server_err}")
    if cancel_cb and cancel_cb():
        raise _SttCancelled()

    def _wait_ready_fn(page):
        for _ in range(25):
            if cancel_cb and cancel_cb():
                try:
                    page.close()
                except Exception:
                    pass
                raise _SttCancelled()
            try:
                page.wait_for_function(ready_fn_js, timeout=1000)
                return
            except PWTimeout:
                if page.is_closed():
                    raise RuntimeError(tab_closed_msg)
                continue
        raise RuntimeError(f"{err_prefix}: sayfa betiği zamanında yüklenemedi")

    tab = _find_local_tab(context, path_prefix)
    try:
        if tab is None:
            tab = context.new_page()
            if cancel_cb and cancel_cb():
                try:
                    tab.close()
                except Exception:
                    pass
                raise _SttCancelled()
            tab.goto(url, wait_until="domcontentloaded", timeout=15000)
            _wait_ready_fn(tab)
        elif tab.evaluate(f"window.{version_var} || 0") < version:
            tab.reload(wait_until="domcontentloaded", timeout=15000)
            _wait_ready_fn(tab)
    except _SttCancelled:
        raise
    except Exception as e:
        if _yz_server_err:
            raise RuntimeError(f"Yerel YZ sunucusu başlatılamadı (port {YZ_PORT}): {_yz_server_err}") from e
        raise
    if cancel_cb and cancel_cb():
        try:
            tab.close()
        except Exception:
            pass
        raise _SttCancelled()
    if tab.evaluate(is_ready_js):
        return tab
    log(prep_msg)
    tab.evaluate(start_load_js)
    stall_lim = WEB_TAB_STALL_TIMEOUT if stall_timeout is None else float(stall_timeout)
    max_lim = WEB_TAB_MAX_TIMEOUT if max_timeout is None else float(max_timeout)
    started_at = time.monotonic()
    last_progress_at = started_at
    last = ""
    while True:
        if cancel_cb and cancel_cb():
            try:
                tab.close()
            except Exception:
                pass
            raise _SttCancelled()
        if tab.is_closed():
            raise RuntimeError(tab_closed_msg)
        if tab.evaluate(is_ready_js):
            log(ready_msg)
            return tab
        err = tab.evaluate(get_error_js)
        if err:
            raise RuntimeError(f"{err_prefix}: {str(err)[:160]}")
        prog = tab.evaluate(get_progress_js)
        now = time.monotonic()
        if prog and prog != last:
            log(prog[:110])
            last = prog
            last_progress_at = now
        if stall_lim > 0 and (now - last_progress_at) >= stall_lim:
            try:
                tab.close()
            except Exception:
                pass
            raise RuntimeError(
                f"{err_prefix}: yükleme {int(round(stall_lim))} sn boyunca ilerlemedi (zaman aşımı). "
                "Sekme sıfırlandı; tekrar deneyin."
            )
        if max_lim > 0 and (now - started_at) >= max_lim:
            try:
                tab.close()
            except Exception:
                pass
            raise RuntimeError(
                f"{err_prefix}: yükleme azami süreyi ({int(round(max_lim))} sn) aştı. "
                "Sekme sıfırlandı; tekrar deneyin."
            )
        time.sleep(0.4)


def _ensure_model_tab(context, log, cancel_cb=None):
    """YZ sekmesini açar/bulur ve modeli yükler; ilerleme durum satırına akar.
    Model, otomasyon Chrome'unun önbelleğine (ChromeProfile/) iner."""
    return _ensure_web_tab(
        context,
        log,
        url=_yz_url(),
        path_prefix="/model.html",
        ready_fn_js="() => typeof window.loadModel === 'function'",
        version_var="YZ_VERSION",
        version=YZ_VERSION,
        is_ready_js="window.isReady ? window.isReady() : false",
        start_load_js="() => { window._err = null; window.loadModel().catch(e => { window._err = String(e); }); }",
        get_error_js="window.lastError ? window.lastError() : null",
        get_progress_js="(document.getElementById('s')||{}).textContent || ''",
        prep_msg="YZ modeli hazırlanıyor (ilk seferde ~2 GB iner; sonrasında saniyeler)...",
        ready_msg="YZ modeli hazır ✓",
        err_prefix="YZ modeli yüklenemedi (WebGPU desteklenmiyor olabilir)",
        tab_closed_msg="YZ model sekmesi kapatıldı",
        cancel_cb=cancel_cb,
    )


# ---------------------------------------------------------------- x.com işlemleri

X_HOSTS = {
    "x.com", "www.x.com", "mobile.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com",
}


def find_x_page(context):
    for page in context.pages:
        if page.is_closed():
            continue
        host = (urllib.parse.urlparse(page.url).hostname or "").lower()
        if host in X_HOSTS:
            return page
    page = context.new_page()
    page.goto(HOME_URL, wait_until="domcontentloaded")
    return page


def is_logged_in(page, timeout=1500):
    try:
        page.locator(
            f'{SEL_ACCOUNT}, [data-testid="AppTabBar_Profile_Link"]'
        ).first.wait_for(state="visible", timeout=timeout)
        return True
    except PWTimeout:
        return False


_TR_MATH_DECOMP = {
    "ç": ("c", "\u0327"), "Ç": ("C", "\u0327"),
    "ğ": ("g", "\u0306"), "Ğ": ("G", "\u0306"),
    "ö": ("o", "\u0308"), "Ö": ("O", "\u0308"),
    "ş": ("s", "\u0327"), "Ş": ("S", "\u0327"),
    "ü": ("u", "\u0308"), "Ü": ("U", "\u0308"),
    "İ": ("I", "\u0307"),
}


def _style_text_unicode(text, bold=False, italic=False):
    """Metni (URL, #hashtag ve @mention hariç) Unicode Sans-Serif Bold/Italic karakterlere dönüştür."""
    if not text or (not bold and not italic):
        return text or ""
    parts = re.split(r"(https?://\S+|[#@][\wçğıöşüÇĞİÖŞÜ]+)", text)
    out = []
    for part in parts:
        if not part:
            continue
        if part.startswith(("http://", "https://", "#", "@")):
            out.append(part)
            continue
        for ch in part:
            base, mark = _TR_MATH_DECOMP.get(ch, (ch, ""))
            o = ord(base)
            if "A" <= base <= "Z":
                start = 0x1D63C if (bold and italic) else (0x1D5D4 if bold else 0x1D608)
                out.append(chr(start + (o - ord("A"))) + mark)
            elif "a" <= base <= "z":
                start = 0x1D656 if (bold and italic) else (0x1D5EE if bold else 0x1D622)
                out.append(chr(start + (o - ord("a"))) + mark)
            elif "0" <= base <= "9" and bold:
                out.append(chr(0x1D7EC + (o - ord("0"))))
            else:
                out.append(ch)
    return "".join(out)


def _runs_to_unicode(runs):
    return "".join(_style_text_unicode(txt, bold=b, italic=it) for txt, b, it in (runs or ()))


X_URL_WEIGHT = 23

_X_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}]+", re.I)
_X_EMOJI_BASE = (
    r"(?:[\U0001F000-\U0001FAFF]"
    r"|[\u2600-\u27BF]"
    r"|[\u231A-\u23FF]"
    r"|[\u2B05-\u2B55]"
    r"|[\u203C\u2049\u2122\u2139\u2194-\u21AA\u2934-\u2935\u3030\u303D\u3297\u3299])"
)
_X_EMOJI_MOD = r"(?:\ufe0f?[\U0001F3FB-\U0001F3FF]?(?:[\U000E0020-\U000E007E]+\U000E007F)?)"
_X_EMOJI_RE = re.compile(
    r"[#*0-9]\ufe0f?\u20e3"
    r"|[\U0001F1E6-\U0001F1FF]{2}"
    r"|[\u00A9\u00AE]\ufe0f"
    + r"|" + _X_EMOJI_BASE + _X_EMOJI_MOD + r"(?:\u200d" + _X_EMOJI_BASE + _X_EMOJI_MOD + r")*"
)


def _x_char_weight(ch):
    """twitter-text v3 ağırlık tablosu: ASCII/Latin/Türkçe 1, emoji/CJK/Unicode stil harfleri 2."""
    cp = ord(ch)
    if (
        0x0000 <= cp <= 0x10FF
        or 0x2000 <= cp <= 0x200D
        or 0x2010 <= cp <= 0x201F
        or 0x2032 <= cp <= 0x2037
    ):
        return 1
    return 2


def _x_iter_weighted_units(text):
    """Metni (düz_uzunluk, x_ağırlığı) çiftleri halinde dolaşır (URL=23, emoji=2, diğerleri v3 ağırlığı)."""
    s = text or ""
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if ch in ("h", "H") and s[i:i + 8].lower().startswith(("http://", "https://")):
            m_url = _X_URL_RE.match(s, i)
            if m_url:
                u_end = m_url.end()
                while u_end > i and s[u_end - 1] in ".,!?;:":
                    u_end -= 1
                if u_end > i + 7:
                    yield (u_end - i), X_URL_WEIGHT
                    i = u_end
                    continue
        m_em = _X_EMOJI_RE.match(s, i)
        if m_em:
            yield (m_em.end() - i), 2
            i = m_em.end()
            continue
        yield 1, _x_char_weight(ch)
        i += 1


def x_weighted_length(text):
    """X (twitter-text v3) kurallarına göre ağırlıklı karakter uzunluğunu hesapla."""
    if not text:
        return 0
    normed = unicodedata.normalize("NFC", text)
    return sum(w for _, w in _x_iter_weighted_units(normed))


def _x_over_limit_offset(runs, max_weight):
    """Biçimli mesaj run'larında X ağırlıklı sınırı aşan ilk düz-metin karakter indeksini döndür."""
    used = 0
    char_pos = 0
    for seg, bold, italic in (runs or ()):
        if not seg:
            continue
        if not bold and not italic:
            for u_len, w in _x_iter_weighted_units(seg):
                if used + w > max_weight:
                    return char_pos
                used += w
                char_pos += u_len
            continue
        parts = re.split(r"(https?://\S+|[#@][\wçğıöşüÇĞİÖŞÜ]+)", seg)
        for part in parts:
            if not part:
                continue
            if part.startswith(("http://", "https://", "#", "@")):
                for u_len, w in _x_iter_weighted_units(part):
                    if used + w > max_weight:
                        return char_pos
                    used += w
                    char_pos += u_len
            else:
                pos = 0
                n_part = len(part)
                while pos < n_part:
                    m_em = _X_EMOJI_RE.match(part, pos)
                    if m_em:
                        u_len = m_em.end() - pos
                        w = 2
                    else:
                        u_len = 1
                        styled_ch = _style_text_unicode(part[pos], bold=bold, italic=italic)
                        w = x_weighted_length(styled_ch)
                    if used + w > max_weight:
                        return char_pos
                    used += w
                    char_pos += u_len
                    pos += u_len
    return None


def _norm(s):
    """Karşılaştırma için boşlukları, sıfır-genişlik karakterlerini ve Unicode farklarını yok say."""
    s = unicodedata.normalize("NFC", s or "")
    s = s.replace("\u200b", "").replace("\ufeff", "").replace("\ufe0f", "")
    return "".join(s.split())


_LEADING_MENTION_RE = re.compile(r"^@[A-Za-z0-9_]+\s+")


def _published_matches(body, expected, urls=None, media_urls=None, has_media=False, quoted_sid=None):
    """X'in döndürdüğü/gösterdiği metni beklenenle karşılaştır (HTML entity, t.co, medya, alıntı ve baştaki @mention destekli)."""
    exp_n = _norm(expected)
    if not exp_n:
        return False
    raw = html.unescape(body or "")
    for m_url in (media_urls or ()):
        if m_url:
            raw = raw.replace(m_url, "")
    if quoted_sid and urls:
        for u in urls:
            short = u.get("url") or ""
            exp_u = u.get("expanded_url") or ""
            if short and f"/status/{quoted_sid}" in exp_u:
                raw = raw.replace(short, "")
    variants = [raw]
    if has_media or quoted_sid:
        trimmed = re.sub(
            r"(?:\s+https?://(?:t\.co/[A-Za-z0-9]+|(?:x|twitter)\.com/\S+/status(?:es)?/\d+\S*))+$",
            "", raw,
        ).strip()
        if trimmed != raw:
            variants.append(trimmed)
    candidates = list(variants)
    if urls:
        for base in variants:
            expanded = base
            display = base
            no_scheme = base
            for u in urls:
                short = u.get("url") or ""
                if not short:
                    continue
                exp_u = u.get("expanded_url") or ""
                disp_u = u.get("display_url") or ""
                if exp_u:
                    expanded = expanded.replace(short, exp_u)
                    no_scheme = no_scheme.replace(short, re.sub(r"^https?://", "", exp_u))
                if disp_u:
                    display = display.replace(short, disp_u)
            candidates.extend([expanded, display, no_scheme])
    for cand in candidates:
        if _norm(cand) == exp_n:
            return True
        stripped = (cand or "").lstrip()
        while True:
            m = _LEADING_MENTION_RE.match(stripped)
            if not m:
                break
            stripped = stripped[m.end():]
            if _norm(stripped) == exp_n:
                return True
    return False


def _get_composer(page):
    """Kutu + Gönder butonu: önce mesaj penceresine (dialog) özgü, yoksa genel seçici."""
    box = page.locator(SEL_DIALOG_TEXTAREA).first
    btn = page.locator(SEL_DIALOG_POST).first
    try:
        if box.count() and btn.count():
            return box, btn
    except Exception:
        pass
    box = page.locator('[data-testid="tweetTextarea_0"]').first
    btn = page.locator('[data-testid="tweetButton"]').first
    try:
        if btn.count():
            return box, btn
    except Exception:
        pass
    return box, page.locator('[data-testid="tweetButtonInline"]').first


def _dismiss_discard_dialog(page):
    """Açık kalmış 'Taslağı sil / Discard' onay penceresini kapat."""
    try:
        cancel = page.locator('[data-testid="confirmationSheetCancel"]').first
        if cancel.count() and cancel.is_visible():
            cancel.click(timeout=2000)
            time.sleep(0.4)
    except Exception:
        pass


def open_composer(page):
    """Mesaj penceresini aç: zaten açık -> kenar çubuğu butonu -> 'n' kısayolu -> compose adresi."""
    _dismiss_discard_dialog(page)
    try:
        if page.locator(SEL_DIALOG_TEXTAREA).first.is_visible():
            return
    except Exception:
        pass
    try:
        page.click(SEL_SIDEBAR_POST, timeout=2000)
        page.locator(SEL_DIALOG_TEXTAREA).first.wait_for(state="visible", timeout=2000)
        return
    except Exception:
        pass
    try:
        page.evaluate("() => document.activeElement && document.activeElement.blur && document.activeElement.blur()")
        page.keyboard.press("n")
        page.locator(SEL_DIALOG_TEXTAREA).first.wait_for(state="visible", timeout=2500)
        return
    except Exception:
        pass
    page.goto(COMPOSE_URL, wait_until="domcontentloaded")
    try:
        page.locator(f'{SEL_DIALOG_TEXTAREA}, [data-testid="tweetTextarea_0"]').first.wait_for(
            state="visible", timeout=10000
        )
    except Exception:
        pass


class ApiRejected(RuntimeError):
    """X'in gönderimi açıkça reddetmesi (yeniden deneme anlamsız)."""


class SubmitAttempted(RuntimeError):
    """Gönderim bir kez denendi; ne olursa olsun otomatik tekrar YAPILMAZ."""


class VerificationError(RuntimeError):
    """Gönderi/yanıt doğrulaması sırasında geçici ağ veya tarayıcı hatası oluştu (bulunamadı değildir)."""


def _box_text(box):
    try:
        return box.inner_text().replace("\u200b", "")
    except Exception:
        return ""


_CLIP_LOCAL = threading.local()
_CLIP_INIT_LOCK = threading.Lock()
_CLIP_WIN32 = None
_CLIP_FORMATS_SAFE = None


def _init_win32_clipboard():
    global _CLIP_WIN32, _CLIP_FORMATS_SAFE
    if os.name != "nt":
        return None, None
    if _CLIP_WIN32 is not None:
        return _CLIP_WIN32
    with _CLIP_INIT_LOCK:
        if _CLIP_WIN32 is not None:
            return _CLIP_WIN32
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        u32.OpenClipboard.argtypes = [ctypes.wintypes.HWND]
        u32.OpenClipboard.restype = ctypes.wintypes.BOOL
        u32.CloseClipboard.argtypes = []
        u32.CloseClipboard.restype = ctypes.wintypes.BOOL
        u32.EmptyClipboard.argtypes = []
        u32.EmptyClipboard.restype = ctypes.wintypes.BOOL
        u32.CountClipboardFormats.argtypes = []
        u32.CountClipboardFormats.restype = ctypes.c_int
        u32.GetClipboardSequenceNumber.argtypes = []
        u32.GetClipboardSequenceNumber.restype = ctypes.wintypes.DWORD
        u32.IsClipboardFormatAvailable.argtypes = [ctypes.wintypes.UINT]
        u32.IsClipboardFormatAvailable.restype = ctypes.wintypes.BOOL
        u32.RegisterClipboardFormatW.argtypes = [ctypes.wintypes.LPCWSTR]
        u32.RegisterClipboardFormatW.restype = ctypes.wintypes.UINT
        u32.GetClipboardData.argtypes = [ctypes.wintypes.UINT]
        u32.GetClipboardData.restype = ctypes.c_void_p
        u32.SetClipboardData.argtypes = [ctypes.wintypes.UINT, ctypes.c_void_p]
        u32.SetClipboardData.restype = ctypes.c_void_p

        k32.GlobalAlloc.argtypes = [ctypes.wintypes.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [ctypes.c_void_p]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        k32.GlobalUnlock.restype = ctypes.wintypes.BOOL
        k32.GlobalSize.argtypes = [ctypes.c_void_p]
        k32.GlobalSize.restype = ctypes.c_size_t
        k32.GlobalFree.argtypes = [ctypes.c_void_p]
        k32.GlobalFree.restype = ctypes.c_void_p

        # Yalnızca güvenli HGLOBAL bellek biçimleri: Unicode metin, DIB görsel, dosya listesi, HTML/RTF
        fmts = [13, 8, 15]
        for reg_name in ("HTML Format", "Rich Text Format"):
            try:
                fid = int(u32.RegisterClipboardFormatW(reg_name))
                if fid:
                    fmts.append(fid)
            except Exception:
                pass
        _CLIP_FORMATS_SAFE = tuple(fmts)
        _CLIP_WIN32 = (u32, k32)
        return _CLIP_WIN32


def _open_clipboard_retry(u32, attempts=6):
    for _ in range(attempts):
        if u32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def _clipboard_seq():
    if os.name != "nt":
        return None
    try:
        u32, _ = _init_win32_clipboard()
        return int(u32.GetClipboardSequenceNumber())
    except Exception:
        return None


def _snapshot_clipboard(max_bytes=32 * 1024 * 1024):
    """Mevcut Windows sistem panosunu (metin, görsel, dosya listesi, HTML/RTF) yedekle."""
    if os.name != "nt":
        return None
    try:
        u32, k32 = _init_win32_clipboard()
        if not _open_clipboard_retry(u32):
            return None
        try:
            if int(u32.CountClipboardFormats()) == 0:
                return {"empty": True, "formats": []}
            saved = []
            for fmt in (_CLIP_FORMATS_SAFE or (13,)):
                if not u32.IsClipboardFormatAvailable(fmt):
                    continue
                h = u32.GetClipboardData(fmt)
                if not h:
                    continue
                sz = int(k32.GlobalSize(h))
                if sz <= 0 or sz > max_bytes:
                    continue
                ptr = k32.GlobalLock(h)
                if not ptr:
                    continue
                try:
                    raw = ctypes.string_at(ptr, sz)
                finally:
                    k32.GlobalUnlock(h)
                saved.append((fmt, raw))
            if not saved:
                return None
            return {"empty": False, "formats": saved}
        finally:
            u32.CloseClipboard()
    except Exception:
        return None


def _restore_clipboard(snap):
    """Yedeklenmiş Windows sistem panosunu geri yükle."""
    if os.name != "nt" or not isinstance(snap, dict):
        return False
    try:
        u32, k32 = _init_win32_clipboard()
        if not _open_clipboard_retry(u32):
            return False
        try:
            if not u32.EmptyClipboard():
                return False
            if snap.get("empty"):
                return True
            ok_any = False
            for fmt, raw in snap.get("formats") or ():
                if not raw:
                    continue
                hmem = k32.GlobalAlloc(0x0002, len(raw))  # GMEM_MOVEABLE
                if not hmem:
                    continue
                ptr = k32.GlobalLock(hmem)
                if not ptr:
                    k32.GlobalFree(hmem)
                    continue
                try:
                    ctypes.memmove(ptr, raw, len(raw))
                finally:
                    k32.GlobalUnlock(hmem)
                if u32.SetClipboardData(fmt, hmem):
                    ok_any = True
                else:
                    k32.GlobalFree(hmem)
            return ok_any
        finally:
            u32.CloseClipboard()
    except Exception:
        return False


class _preserve_clipboard:
    """Yapıştırma öncesi sistem panosunu yedekler; işlem bitince (hata olsa da) geri yükler.
    İşlem sırasında kullanıcı yeni bir veri kopyaladıysa onu ezmez."""

    def __init__(self):
        self._snap = None
        self._seq_before = None
        self.written_seq = None
        self._prev_guard = None

    def mark_written(self):
        self.written_seq = _clipboard_seq()

    def __enter__(self):
        self._snap = _snapshot_clipboard()
        self._seq_before = _clipboard_seq()
        self._prev_guard = getattr(_CLIP_LOCAL, "guard", None)
        _CLIP_LOCAL.guard = self
        return self

    def __exit__(self, exc_type, exc, tb):
        _CLIP_LOCAL.guard = self._prev_guard
        if self._snap is None:
            return False
        seq_now = _clipboard_seq()
        if self._seq_before is not None and seq_now == self._seq_before:
            return False
        if self.written_seq is not None and seq_now is not None and seq_now != self.written_seq:
            return False
        _restore_clipboard(self._snap)
        return False


def _set_clipboard(page, text):
    """Metni sistem panosuna koy (gerçek Ctrl+V yapıştırması için)."""
    page.bring_to_front()
    last = None
    for _ in range(2):
        try:
            page.evaluate("t => navigator.clipboard.writeText(t)", text)
            guard = getattr(_CLIP_LOCAL, "guard", None)
            if guard is not None:
                guard.mark_written()
            return
        except Exception as e:
            last = e
            time.sleep(0.5)
    raise RuntimeError(f"panoya yazılamadı ({last})")


_ACTION_BURST_TIMES = []


def _human_pause(lo, hi=None):
    """Belirtilen aralıkta rastgele insansı bekleme uygula (testlerde time.sleep ile uyumlu)."""
    dur = random.uniform(lo, hi) if hi is not None else float(lo)
    if dur > 0:
        time.sleep(dur)


def _human_click(page, loc, timeout=8000, force=False, fast=False):
    """Öğenin içine yumuşak fare hareketi ve rastgele merkez-dışı koordinatla tıkla.
    fast=True (toplu hashtag işaretleme) bounding_box/animasyon/stability beklemelerini
    atlayıp doğrudan gerçek tıklama göndererek ~10x hız sağlar."""
    if fast:
        try:
            loc.click(timeout=min(timeout, 3000), force=True, no_wait_after=True)
            return
        except TypeError:
            loc.click(timeout=min(timeout, 3000))
            return
    if not force:
        try:
            loc.scroll_into_view_if_needed(timeout=2500)
        except Exception:
            pass
        bbox = None
        if page is not None and hasattr(loc, "bounding_box"):
            try:
                bbox = loc.bounding_box()
            except Exception:
                bbox = None
        if (
            isinstance(bbox, dict)
            and bbox.get("width", 0) >= 6
            and bbox.get("height", 0) >= 6
        ):
            dx = round(bbox["width"] * random.uniform(0.30, 0.70), 1)
            dy = round(bbox["height"] * random.uniform(0.30, 0.70), 1)
            mouse = getattr(page, "mouse", None)
            if mouse is not None:
                try:
                    mouse.move(bbox["x"] + dx, bbox["y"] + dy, steps=random.randint(4, 9))
                    _human_pause(0.05, 0.15)
                except Exception:
                    pass
            try:
                loc.click(position={"x": dx, "y": dy}, timeout=timeout)
                return
            except TypeError:
                pass
    loc.click(timeout=timeout, **({"force": True} if force else {}))


def _simulate_reading_glance(page):
    """Sayfaya girildiğinde insansı kısa göz gezdirme/kaydırma ve okuma beklemesi üret."""
    try:
        if hasattr(page, "evaluate"):
            dy = random.randint(85, 210)
            page.evaluate(f"() => window.scrollBy(0, {dy})")
            _human_pause(0.55, 1.25)
            return
    except Exception:
        pass
    _human_pause(0.65, 1.35)


def _note_action_burst(log=None, burst_limit=24, window_sec=300.0):
    """Kısa sürede çok sık işlem yapılırsa X hız/spam riskini azaltmak için kısa nefes arası ver."""
    now = time.monotonic()
    cutoff = now - float(window_sec)
    _ACTION_BURST_TIMES[:] = [ts for ts in _ACTION_BURST_TIMES if ts >= cutoff]
    _ACTION_BURST_TIMES.append(now)
    if len(_ACTION_BURST_TIMES) > burst_limit:
        if log:
            log("X yoğunluk koruması: doğal kısa nefes arası veriliyor...")
        _human_pause(2.0, 4.0)


def _insert_with(page, box, text, strat):
    """Metni verilen yöntemle yerleştir ve doğrula:
      paste = gerçek pano yapıştırması (Ctrl+V, en insansı ve atomik),
      exec  = execCommand insertText (atomik, IME durumu bırakmaz),
      type  = yavaş tuşlama (son çare)."""
    page.bring_to_front()
    box.focus()  # fare tıklaması DEĞİL: X bazen görünmez bir sabit katman binip
                 # tıklamaları yutuyor (Playwright: "intercepts pointer events").
                 # JS odaklaması katmanlardan etkilenmez.
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    _human_pause(0.22, 0.45)
    if strat == "paste":
        with _preserve_clipboard():
            _set_clipboard(page, text)
            box.focus()
            page.keyboard.press("Control+v")
            _human_pause(0.65, 1.15)
    elif strat == "exec":
        ok = page.evaluate("t => document.execCommand('insertText', false, t)", text)
        if not ok:
            raise RuntimeError("execCommand insertText desteklenmedi")
        _human_pause(0.65, 1.15)
    else:
        page.keyboard.type(text, delay=random.randint(38, 82))
        _human_pause(0.65, 1.15)
    if _norm(_box_text(box)) != _norm(text):
        raise RuntimeError("kutu içeriği beklenen metinle eşleşmedi")


def _extract_tweet_from_response(data):
    """CreateTweet / CreateNoteTweet GraphQL yanıtından tam metin, kimlik ve linkleri çıkar."""
    if not isinstance(data, dict):
        return None
    d = data.get("data")
    if not isinstance(d, dict):
        return None
    node = (
        d.get("create_tweet")
        or d.get("tweet_create")
        or d.get("notetweet_create")
        or d.get("create_note_tweet")
    )
    if not isinstance(node, dict):
        for val in d.values():
            if isinstance(val, dict) and "tweet_results" in val:
                node = val
                break
    if not isinstance(node, dict):
        return None
    result = (node.get("tweet_results") or {}).get("result")
    if not isinstance(result, dict):
        return None
    if result.get("__typename") == "TweetWithVisibilityResults" and isinstance(result.get("tweet"), dict):
        result = result["tweet"]

    legacy = result.get("legacy") if isinstance(result.get("legacy"), dict) else {}
    tid = result.get("rest_id") or result.get("id") or legacy.get("id_str")

    # Uzun gönderilerde (NoteTweet >280 karakter) legacy.full_text KISALTILMIŞTIR;
    # tam metin note_tweet.note_tweet_results.result.text içindedir.
    note_res = (((result.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result")) or {}
    if not isinstance(note_res, dict):
        note_res = {}
    note_text = note_res.get("text")
    full_text = note_text if note_text is not None else legacy.get("full_text", result.get("text"))

    urls = []
    media_urls = []
    for ent in (note_res.get("entity_set"), legacy.get("entities")):
        if not isinstance(ent, dict):
            continue
        if isinstance(ent.get("urls"), list):
            urls.extend(u for u in ent["urls"] if isinstance(u, dict))
        if isinstance(ent.get("media"), list):
            for m in ent["media"]:
                if isinstance(m, dict) and m.get("url"):
                    media_urls.append(m["url"])

    if not tid and full_text is None:
        return None
    return {"text": full_text, "id": tid, "urls": urls, "media_urls": media_urls}


def _check_create_response(resp, text):
    """X'in gönderim yanıtını denetle; yayınlanan metin + gönderi kimliğini döndür."""
    if resp.status < 200 or resp.status >= 300:
        raise ApiRejected(f"X gönderimi reddetti (HTTP {resp.status}).")
    try:
        data = resp.json()
    except Exception:
        return None
    posted = _extract_tweet_from_response(data)
    # Gönderi gerçekten oluştuysa (tid/result varsa), tali GraphQL errors uyarısıyla
    # başarısız sayma; yalnızca sonuç yokken hata varsa reddet.
    if posted and posted.get("id"):
        return posted
    if isinstance(data, dict) and data.get("errors"):
        e0 = data["errors"][0]
        msg = e0.get("message") if isinstance(e0, dict) else str(e0)
        raise ApiRejected(f"X gönderimi reddetti: {str(msg)[:150]}")
    return posted


def _wait_button_enabled(btn, text, timeout=8.0):
    """Gönder butonunun görünür ve aktif olmasını bekle; pasif kalırsa sebebini hemen açıkla."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if btn.is_visible() and btn.is_enabled():
                return
        except Exception:
            pass
        time.sleep(0.2)
    w_len = x_weighted_length(text)
    if w_len > LIMIT:
        raise ApiRejected(
            f"X bu mesajı kabul etmiyor: X ağırlıklı toplam {w_len}/{LIMIT} karakter. "
            "Hesabın 280 karakterle sınırlıysa limit üstü mesaj yayınlanamaz.")
    raise RuntimeError("Gönder butonu aktifleşmedi (X editörü metni işlemedi).")


def _click_post(page, btn, text):
    """Butonun aktifleşmesini bekle ve tıkla; katman engellerse zorla/JS ile dene."""
    _wait_button_enabled(btn, text)
    try:
        _human_click(page, btn, timeout=5000)
        return
    except PWTimeout:
        pass
    try:
        btn.click(timeout=4000, force=True)
        return
    except Exception:
        pass
    btn.evaluate("el => el.click()")


def _wait_posted(page):
    """Gönderimi doğrula: mesaj penceresinin kapanması veya onay baloncuğu."""
    btn = page.locator(SEL_DIALOG_POST).first
    toast = page.locator(SEL_TOAST).first
    for _ in range(125):  # ~25 sn
        try:
            if btn.count() == 0 or not btn.is_visible():
                return  # pencere kapandı = gönderildi
        except Exception:
            return
        try:
            if toast.count() > 0 and toast.is_visible():
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError("X gönderimi onaylamadı (mesaj penceresi açık kaldı). "
                       "Bağlantı yavaşsa tekrar deneyin; sürerse hata mesajını iletin.")


def _modal_gone(page, box=None, btn=None, had_text=True):
    try:
        target = btn if btn is not None else page.locator(SEL_DIALOG_POST).first
        if target.count() == 0 or not target.is_visible():
            return True
        if box is not None and had_text:
            # Satır-içi composer gönderim sonrası görünür kalır ama kutu boşalır
            try:
                testid = target.get_attribute("data-testid")
            except Exception:
                testid = None
            if testid == "tweetButtonInline" and not target.is_enabled() and not _box_text(box).strip():
                return True
        return False
    except Exception:
        return True


def _is_create_request(req):
    if req.method != "POST":
        return False
    return bool(re.search(r"/(CreateTweet|CreateNoteTweet|CreatePost)(?:[/?#]|$)", req.url))


def _submit_and_confirm(page, box, btn, text, media_timeout=False):
    """Ctrl+Enter ile gönder; X'in onayını bekle.
    Dönüş: (posted_dict_veya_None, how) — how: confirmed / modal_closed / still_open.
    Ağ isteği izlenir: Ctrl+Enter isteği başlattığı an buton ASLA ikinci kez
    tıklanmaz (çift paylaşım yasağı). Yalnızca Ctrl+Enter 5 sn boyunca hiçbir
    gönderim isteği başlatmadıysa buton TEK KEZ tıklanır."""
    _wait_button_enabled(btn, text, timeout=(25.0 if media_timeout else 8.0))
    had_text = bool((text or "").strip() or media_timeout)

    started_reqs = []
    responses = []
    failed_reqs = []

    def on_request(req):
        if _is_create_request(req):
            started_reqs.append(req)

    def on_response(resp):
        if _is_create_request(resp.request):
            responses.append(resp)

    def on_failed(req):
        if _is_create_request(req):
            failed_reqs.append(req.failure or "request failed")

    page.on("request", on_request)
    page.on("response", on_response)
    page.on("requestfailed", on_failed)
    try:
        page.bring_to_front()
        try:
            box.focus()
        except Exception:
            pass
        page.keyboard.press("Control+Enter")

        # 5 sn içinde gönderim isteğinin başlamasını veya pencerenin kapanmasını bekle
        trigger_deadline = time.time() + 5.0
        while time.time() < trigger_deadline:
            if responses:
                return _check_create_response(responses[0], text), "confirmed"
            if started_reqs or _modal_gone(page, box, btn, had_text):
                break
            time.sleep(0.15)

        # Ctrl+Enter hiçbir istek başlatmadıysa ve pencere hâlâ açıksa TEK KEZ butona bas
        if not started_reqs and not responses and not _modal_gone(page, box, btn, had_text):
            try:
                still_enabled = btn.is_enabled()
            except Exception:
                still_enabled = False
            if still_enabled:
                _click_post(page, btn, text)

        # Yanıtı bekle (en fazla 25 sn); istek zaten gittiyse asla tekrar gönderme
        resp_deadline = time.time() + 25.0
        modal_closed_at = None
        fail_seen_at = None
        while time.time() < resp_deadline:
            if responses:
                return _check_create_response(responses[0], text), "confirmed"
            if _modal_gone(page, box, btn, had_text):
                if modal_closed_at is None:
                    modal_closed_at = time.time()
                elif time.time() - modal_closed_at >= 3.0:
                    return None, "modal_closed"
            if failed_reqs and len(failed_reqs) >= max(1, len(started_reqs)):
                if fail_seen_at is None:
                    fail_seen_at = time.time()
                elif time.time() - fail_seen_at >= 1.5:
                    if _modal_gone(page, box, btn, had_text):
                        return None, "modal_closed"
                    raise RuntimeError(f"X gönderim isteği ağ hatası verdi: {failed_reqs[0]}")
            time.sleep(0.2)

        # Son bir kontrol: pencere kapandıysa gönderim büyük olasılıkla tamamlandı
        close_deadline = time.time() + 5.0
        while time.time() < close_deadline:
            if responses:
                return _check_create_response(responses[0], text), "confirmed"
            if _modal_gone(page, box, btn, had_text):
                return None, "modal_closed"
            time.sleep(0.3)
        return None, ("modal_closed" if _modal_gone(page, box, btn, had_text) else "still_open")
    finally:
        for ev, fn in (("request", on_request), ("response", on_response), ("requestfailed", on_failed)):
            try:
                page.remove_listener(ev, fn)
            except Exception:
                pass


def _find_tweet_article(page, status_id=None, timeout=15000):
    """Sayfadaki hedef gönderi kartını (article) bul; hedef kimlik eşleşmezse asla ilk tweeti dönmez."""
    page.locator('article[data-testid="tweet"]').first.wait_for(state="visible", timeout=timeout)
    if status_id:
        deadline = time.time() + max(0.5, min(timeout / 1000.0, 5.0))
        while True:
            for sel in (
                f'article[data-testid="tweet"]:has(a[href*="/status/{status_id}"] time)',
                f'article[data-testid="tweet"]:has(a[href*="/status/{status_id}"])',
            ):
                loc = page.locator(sel).first
                try:
                    if loc.count() and loc.is_visible():
                        return loc
                except Exception:
                    pass
            if time.time() >= deadline:
                break
            time.sleep(0.2)
        raise RuntimeError(
            f"Hedef gönderi (status/{status_id}) sayfada bulunamadı; yanlış gönderiye işlem yapılmadı."
        )
    return page.locator('article[data-testid="tweet"]').first


def _retract(page, tweet_id):
    """Yayımlanan gönderiyi kendi kalıcı bağlantısından açıp SİLER (geri çeker)."""
    try:
        page.goto(f"https://x.com/i/web/status/{tweet_id}", wait_until="domcontentloaded")
        time.sleep(2.5)
        art = _find_tweet_article(page, tweet_id, timeout=10000)
        art.locator('[data-testid="caret"]').first.click(timeout=5000)
        time.sleep(1)
        items = page.locator('[role="menuitem"]')
        for j in range(items.count()):
            label = items.nth(j).inner_text().strip().lower()
            if label.startswith("delete") or label.startswith("sil"):
                items.nth(j).click()
                time.sleep(1)
                page.locator('[data-testid="confirmationSheetConfirm"]').first.click(timeout=5000)
                time.sleep(1)
                return True
    except Exception:
        return False
    return False


def _profile_path(page):
    """Oturum açmış kullanıcının profil yolunu (/kullanici) al."""
    loc = page.locator('[data-testid="AppTabBar_Profile_Link"]').first
    try:
        if loc.count():
            href = loc.get_attribute("href")
            if href:
                return href
    except Exception:
        pass
    page.goto(HOME_URL, wait_until="domcontentloaded")
    loc = page.locator('[data-testid="AppTabBar_Profile_Link"]').first
    loc.wait_for(state="visible", timeout=10000)
    return loc.get_attribute("href")


def _check_tweet_articles(page, text, max_items=6, has_media=False, quoted_sid=None):
    """Mevcut sayfadaki gönderi kartlarında beklenen metni ara; uzunsa adayları kalıcı linkten doğrula."""
    try:
        page.locator('article[data-testid="tweet"]').first.wait_for(state="visible", timeout=10000)
    except Exception:
        return False
    time.sleep(0.8)
    arts = page.locator('article[data-testid="tweet"]')
    count = min(arts.count(), max_items)
    exp_n = _norm(text)
    candidates = []
    for i in range(count):
        try:
            art = arts.nth(i)
            txt_loc = art.locator('[data-testid="tweetText"]').first
            if not txt_loc.count():
                continue
            t_raw = txt_loc.inner_text()
            if _published_matches(t_raw, text, has_media=has_media, quoted_sid=quoted_sid):
                return True
            show_more = art.locator('[data-testid="tweet-text-show-more-link"]').first
            has_more = bool(show_more.count())
            if has_more or len(exp_n) > 240:
                t_prefix = _norm(t_raw).rstrip(".…")
                probe = t_prefix[:min(len(t_prefix), 50)]
                if len(probe) >= 20 and (probe in exp_n or exp_n.startswith(probe[:25])):
                    href = art.locator('a[href*="/status/"]:has(time)').first.get_attribute("href")
                    if href:
                        candidates.append(href)
        except Exception:
            continue
    for href in candidates:
        try:
            url = href if href.startswith("http") else f"https://x.com{href}"
            m = re.search(r"/status(?:es)?/(\d+)", url)
            sid = m.group(1) if m else None
            page.goto(url, wait_until="domcontentloaded")
            focal = _find_tweet_article(page, sid, timeout=10000)
            full_loc = focal.locator('[data-testid="tweetText"]').first
            full_loc.wait_for(state="visible", timeout=8000)
            if _published_matches(full_loc.inner_text(), text, has_media=has_media, quoted_sid=quoted_sid):
                return True
        except Exception:
            continue
    return False


def _latest_post_has_media(page, max_items=3):
    try:
        page.locator('article[data-testid="tweet"]').first.wait_for(state="visible", timeout=10000)
    except Exception:
        return False
    arts = page.locator('article[data-testid="tweet"]')
    for i in range(min(arts.count(), max_items)):
        try:
            if arts.nth(i).locator('[data-testid="tweetPhoto"]').count():
                return True
        except Exception:
            continue
    return False


def _post_exists(page, text, has_media=False, quoted_sid=None):
    """Gönderinin GERÇEKTEN yayımlanıp yayımlanmadığını profilin en üstünden doğrula.
    X gönderiyi profilde işlemesi birkaç saniye sürebilir -> üç tur bakılır."""
    try:
        prof = _profile_path(page)
        if not prof:
            return False
        has_text = bool((text or "").strip())
        for _ in range(3):
            page.goto(f"https://x.com{prof}", wait_until="domcontentloaded")
            if has_text and _check_tweet_articles(page, text, max_items=6,
                                                 has_media=has_media, quoted_sid=quoted_sid):
                return True
            if not has_text and has_media and _latest_post_has_media(page, max_items=3):
                return True
            time.sleep(3)
    except Exception:
        return False
    return False


def _dismiss_composer(page):
    """Açık mesaj penceresini YAYINLAMADAN temizle-kapat (en iyi çaba)."""
    try:
        box = page.locator(f'{SEL_DIALOG_TEXTAREA}, [data-testid="tweetTextarea_0"]').first
        if box.count():
            box.focus()
            page.keyboard.press("Control+a")
            page.keyboard.press("Delete")
    except Exception:
        pass
    try:
        close = page.locator('[data-testid="app-bar-close"]')
        if close.count():
            close.first.click(timeout=2000)
            time.sleep(0.5)
    except Exception:
        pass
    _dismiss_discard_dialog(page)


def _verify_composed(page, posted, text, log, how, has_media=False, quoted_sid=None):
    """X yanıtı yakalandıysa: yayınlanan içeriği beklenenle karşılaştır,
    bozuksa otomatik geri çek; pencere açıksa temizle."""
    body = posted.get("text") if posted else None
    if posted is None or body is None:
        tid = posted.get("id") if posted else None
        extra = f" (id: {tid})" if tid else " (içerik okunamadı)"
        log(f"X gönderim yanıtını doğruladı ({how}) ✓{extra}")
    elif not (text or "").strip() and has_media:
        tid = posted.get("id")
        extra = f" (id: {tid})" if tid else ""
        log(f"X görselli gönderiyi onayladı ({how}) ✓{extra}")
    else:
        if not _published_matches(body, text, posted.get("urls"),
                                  posted.get("media_urls"), has_media=has_media, quoted_sid=quoted_sid):
            tid = posted.get("id")
            if tid and _retract(page, tid):
                raise RuntimeError(
                    f"X mesajı bozuk yayımladı ama OTOMATİK GERİ ÇEKİLDİ. "
                    f"Yayınlanan: {body[:60]!r} — lütfen tekrar deneyin.")
            raise RuntimeError(
                f"DİKKAT: X mesajı bozuk yayımladı ve geri çekilemedi! "
                f"Yayınlanan: {body[:60]!r} — profilinizden elle silin.")
        log(f"X gönderimi onayladı ve içerik doğrulandı ({how}) ✓")
    time.sleep(1.2)
    try:
        if not _modal_gone(page):
            page.locator('[data-testid="app-bar-close"]').first.click(timeout=3000)
    except Exception:
        pass


def _attach_image(page, image_path, log):
    """Açık mesaj/yanıt penceresindeki fileInput üzerinden görseli yükler ve önizlemeyi bekler."""
    if not image_path or not os.path.isfile(image_path):
        raise RuntimeError(f"Seçilen görsel dosyası bulunamadı: {image_path}")
    log("Görsel gönderiye ekleniyor...")
    fi = None
    for sel in ('[role="dialog"] input[data-testid="fileInput"]', 'input[data-testid="fileInput"]'):
        loc = page.locator(sel).first
        try:
            if loc.count():
                fi = loc
                break
        except Exception:
            pass
    if fi is None:
        raise RuntimeError("X penceresinde görsel yükleme alanı bulunamadı.")
    fi.set_input_files(os.path.abspath(image_path))
    try:
        page.locator('[role="dialog"] [data-testid="attachments"], [data-testid="attachments"]').first.wait_for(
            state="visible", timeout=15000
        )
    except Exception as e:
        raise RuntimeError(f"X görseli pencereye yükleyemedi: {e}")
    time.sleep(0.8)


_X_BOLD_SELECTORS = (
    '[role="dialog"] button[data-testid*="bold" i]',
    '[role="dialog"] button[aria-label*="Bold" i]',
    '[role="dialog"] button[aria-label*="Kalın" i]',
)
_X_ITALIC_SELECTORS = (
    '[role="dialog"] button[data-testid*="italic" i]',
    '[role="dialog"] button[aria-label*="Italic" i]',
    '[role="dialog"] button[aria-label*="İtalik" i]',
)


def _find_x_format_btns(page):
    """X Premium zengin metin araç çubuğunda görünür Bold ve Italic düğmeleri varsa döndür."""
    def _first_vis(sels):
        for sel in sels:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    return loc
            except Exception:
                pass
        return None

    b_btn = _first_vis(_X_BOLD_SELECTORS)
    i_btn = _first_vis(_X_ITALIC_SELECTORS)
    if b_btn is not None and i_btn is not None:
        return b_btn, i_btn
    return None


def _insert_rich_runs(page, box, styled_runs, plain_text, fmt_btns):
    bold_btn, italic_btn = fmt_btns
    page.bring_to_front()
    box.focus()
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    time.sleep(0.25)

    def _pressed(btn):
        try:
            return (btn.get_attribute("aria-pressed") or "").lower() == "true"
        except Exception:
            return False

    cur_b = _pressed(bold_btn)
    cur_i = _pressed(italic_btn)
    with _preserve_clipboard():
        for chunk, want_b, want_i in styled_runs:
            if not chunk:
                continue
            if bool(want_b) != cur_b:
                bold_btn.click(timeout=2000)
                cur_b = bool(want_b)
                time.sleep(0.05)
            if bool(want_i) != cur_i:
                italic_btn.click(timeout=2000)
                cur_i = bool(want_i)
                time.sleep(0.05)
            box.focus()
            _set_clipboard(page, chunk)
            page.keyboard.press("Control+v")
            time.sleep(0.1)
        if cur_b:
            try:
                bold_btn.click(timeout=1500)
            except Exception:
                pass
        if cur_i:
            try:
                italic_btn.click(timeout=1500)
            except Exception:
                pass
        time.sleep(0.8)
    expected = plain_text if plain_text is not None else "".join(c for c, _, _ in styled_runs)
    if _norm(_box_text(box)) != _norm(expected):
        raise RuntimeError("zengin metin kutu doğrulaması tutmadı")


def _prepare_and_submit(page, open_fn, text, log, image_path=None, reset_fn=None,
                        fail_prefix="Metin kutuya yerleştirilemedi",
                        styled_runs=None, plain_text=None):
    """Açılan mesaj/yanıt/alıntı penceresine metni ve varsa görseli koyar, TEK KEZ gönderir."""
    has_text = bool((text or "").strip())
    has_rich = bool(has_text and styled_runs and any(b or it for _, b, it in styled_runs))
    has_media = bool(image_path)
    last_err = None
    box = btn = None
    strat = "media-only"
    submit_text = text
    if has_text:
        placed = False
        if has_rich:
            try:
                box, btn = open_fn()
                box.wait_for(state="visible", timeout=10000)
                fmt_btns = _find_x_format_btns(page)
                if fmt_btns is not None:
                    _insert_rich_runs(page, box, styled_runs, plain_text, fmt_btns)
                    _human_pause(0.85, 1.45)
                    strat = "rich"
                    submit_text = plain_text or text
                    placed = True
            except Exception as e:
                last_err = e
                log(f"Yerleşik zengin metin uygulanamadı, Unicode biçime geçiliyor: {e}")
                _dismiss_composer(page)
                if reset_fn:
                    reset_fn()
        if not placed:
            for strat in ("paste", "exec", "type"):
                try:
                    box, btn = open_fn()
                    box.wait_for(state="visible", timeout=10000)
                    _insert_with(page, box, text, strat)
                    _human_pause(1.1, 2.1)  # insansı bekleme + editör otursun
                    if _norm(_box_text(box)) != _norm(text):
                        raise RuntimeError("kutu doğrulaması tutmadı")
                    submit_text = text
                    break
                except Exception as e:
                    last_err = e
                    log(f"Yerleştirme yöntemi '{strat}' başarısız: {e}")
                    _dismiss_composer(page)
                    if reset_fn:
                        reset_fn()
            else:
                raise RuntimeError(f"{fail_prefix} ({last_err}).")
    else:
        box, btn = open_fn()
        box.wait_for(state="visible", timeout=10000)

    if has_media:
        try:
            _attach_image(page, image_path, log)
        except Exception:
            _dismiss_composer(page)
            raise

    posted, how = _submit_and_confirm(page, box, btn, submit_text, media_timeout=has_media)
    return posted, how, strat


def _try_send(page, text, log, image_path=None, styled_runs=None, plain_text=None):
    """GÖNDER BAŞINA EN FAZLA BİR GÖNDERİM garantisi:
    * Yerleştirme stratejileri (paste/exec/type) yalnızca metni kutuya koymak
      içindir; yerleştirme başarısızsa gönderim HİÇ yapılmadan sıradaki denenir.
    * Metin yerleştiği an (varsa görsel yüklenip) TEK gönderim yapılır; sonucu sabırla doğrulanır.
    * Gönderim denendikten sonra ne olursa olsun OTOMATİK tekrar gönderilmez."""
    page.bring_to_front()
    has_media = bool(image_path)

    def _open_new():
        open_composer(page)
        return _get_composer(page)

    posted, how, strat = _prepare_and_submit(
        page, _open_new, text, log, image_path=image_path,
        fail_prefix="Metin kutuya yerleştirilemedi",
        styled_runs=styled_runs, plain_text=plain_text,
    )
    check_text = (plain_text or text) if strat == "rich" else text
    if how == "confirmed":
        _verify_composed(page, posted, check_text, log, strat, has_media=has_media)
        return
    if how == "modal_closed":
        # gönderim olmuş olabilir; sabırla kanıtla — ASLA tekrar gönderme
        if _post_exists(page, check_text, has_media=has_media):
            log("Gönderi profilinde doğrulandı ✓")
            return
        raise SubmitAttempted("Pencere kapandı ancak gönderi doğrulanamadı. "
                              "TEKRAR GÖNDERMEDEN önce profilini kontrol et (çift paylaşım olmasın).")
    raise SubmitAttempted("X gönderim isteği başlatmadı (pencere açık kaldı). "
                          "Tekrar denemek için Gönder'e tekrar bas.")


def do_send(page, text, log, image_path=None, styled_runs=None, plain_text=None):
    """Tek gönderim garantisiyle gönderir. Gönderim bir kez denendikten sonra
    ne olursa olsun OTOMATİK tekrar yapılmaz; hatalar olduğu gibi yükseltilir."""
    try:
        _try_send(page, text, log, image_path=image_path, styled_runs=styled_runs, plain_text=plain_text)
    except ApiRejected as e:
        raise RuntimeError(str(e))
    # SubmitAttempted bilinçli olarak RuntimeError'a çevrilmiyor: üst katman
    # "gönderim denendi, otomatik tekrar YOK" bilgisini görmek zorunda.


# ---------------------------------------------------------------- arka plan işleri

def extract_status_id(link):
    """'https://x.com/kullanici/status/123...' biçimli linkten gönderi kimliğini al."""
    m = re.search(r"/status(?:es)?/(\d+)", link)
    return m.group(1) if m else None


def _do_like(tweet, log, quiet=False, pause=None, page=None, fast=False, prechecked=False):
    if not prechecked and tweet.locator('[data-testid="unlike"]').count():
        if not quiet:
            log("Bu gönderi zaten beğenilmiş — Like atlandı.")
        return False
    _human_click(page, tweet.locator('[data-testid="like"]').first, timeout=8000, fast=fast)
    if pause is None:
        _human_pause(0.85, 1.75)
    elif pause > 0:
        _human_pause(pause * 0.75, pause * 1.35)
    if not quiet:
        log("Like ✓")
    return True


def _do_repost(page, tweet, log, quiet=False, pause=None, fast=False, prechecked=False):
    if not prechecked:
        un = tweet.locator('[data-testid="unretweet"]')
        if un.count() and un.first.is_visible():
            if not quiet:
                log("Bu gönderi zaten repost edilmiş — Repost atlandı.")
            return False
    _human_click(page, tweet.locator('[data-testid="retweet"]').first, timeout=8000, fast=fast)
    confirm = page.locator('[data-testid="retweetConfirm"]').first
    confirm.wait_for(state="visible", timeout=(3000 if fast else 5000))
    if pause is None:
        _human_pause(0.22, 0.58)
    elif fast:
        _human_pause(0.01, 0.02)
    else:
        _human_pause(0.08, 0.18)
    _human_click(page, confirm, timeout=5000, fast=fast)
    if pause is None:
        _human_pause(0.85, 1.75)
    elif pause > 0:
        _human_pause(pause * 0.75, pause * 1.35)
    if not quiet:
        log("Repost ✓")
    return True


HASHTAG_MARK_TARGET = 30


def _extract_hash_words(tags_text):
    """Hashtag kutusundan yalnızca '#' ile başlayan benzersiz kelimeleri sırasıyla çıkarır."""
    found = re.findall(r"(?<!\S)#[^\s#,.;:!?()\[\]\"']+", tags_text or "")
    seen = set()
    out = []
    for tag in found:
        if len(tag) <= 1:
            continue
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            out.append(tag)
    return out


def hashtag_search_url(tag):
    """Verilen hashtag için X canlı (En Son) arama adresini döndürür."""
    return f"https://x.com/search?q={urllib.parse.quote(tag)}&src=hashtag_click&f=live"


def _tweet_status_key(art):
    for sel in ('a[href*="/status/"]:has(time)', 'a[href*="/status/"]'):
        loc = art.locator(sel).first
        try:
            if loc.count():
                href = loc.get_attribute("href")
                sid = extract_status_id(href or "")
                if sid:
                    return f"id:{sid}"
        except Exception:
            pass
    try:
        t = art.locator('[data-testid="tweetText"]').first
        if t.count():
            txt = _norm(t.inner_text())[:80]
            if txt:
                return f"txt:{txt}"
    except Exception:
        pass
    return None


def _inspect_tweet_fast(art):
    """Tek bir CDP/JS çağrısıyla reklam, status kimliği ve mevcut like/repost durumunu oku."""
    try:
        info = art.evaluate(
            """el => {
                const isAd = !!el.querySelector('[data-testid="placementTracking"]');
                let href = '';
                const a1 = el.querySelector('a[href*="/status/"] time');
                if (a1 && a1.closest('a')) href = a1.closest('a').getAttribute('href') || '';
                if (!href) {
                    const a2 = el.querySelector('a[href*="/status/"]');
                    if (a2) href = a2.getAttribute('href') || '';
                }
                const txtEl = el.querySelector('[data-testid="tweetText"]');
                const txt = txtEl ? (txtEl.innerText || '').slice(0, 120) : '';
                const liked = !!el.querySelector('[data-testid="unlike"]');
                const unrt = el.querySelector('[data-testid="unretweet"]');
                const reposted = !!(unrt && (unrt.offsetWidth > 0 || unrt.offsetHeight > 0));
                return {isAd, href, txt, liked, reposted};
            }"""
        )
        if isinstance(info, dict):
            return info
    except Exception:
        pass
    return None


def _click_tweet_action_safe(page, art, fn, is_done=None, cleanup=None, pre_scrolled=False):
    """Sanal listedeki karta odaklanıp işlemi uygular; ilk deneme istisna verirse önce
    işlemin zaten uygulanıp uygulanmadığını kontrol eder, uygulanmadıysa kaydırıp dener."""
    if not pre_scrolled:
        try:
            art.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
    try:
        return fn()
    except Exception:
        if cleanup is not None:
            try:
                cleanup()
            except Exception:
                pass
        try:
            time.sleep(0.20)
        except Exception:
            pass
        if is_done is not None:
            try:
                if is_done():
                    return True
            except Exception:
                pass
        try:
            page.evaluate("() => window.scrollBy(0, -100)")
            time.sleep(0.15)
        except Exception:
            pass
        if is_done is not None:
            try:
                if is_done():
                    return True
            except Exception:
                pass
        return fn()


def _ensure_latest_tab(page, tag, log=None):
    """Hashtag arama sayfasında 'Latest / En son' sekmesinin gerçekten seçili olmasını sağlar."""
    for sel in (
        'a[role="tab"][href*="f=live"]',
        '[role="tab"]:has-text("Latest")',
        '[role="tab"]:has-text("En son")',
    ):
        try:
            tab = page.locator(sel).first
            if tab.count() and tab.is_visible():
                sel_attr = (tab.get_attribute("aria-selected") or "").lower()
                if sel_attr != "true":
                    if log:
                        log(f"{tag}: 'Latest / En son' sekmesine geçiliyor...")
                    try:
                        tab.click(timeout=2500, no_wait_after=True)
                    except TypeError:
                        tab.click(timeout=2500)
                    _human_pause(0.20, 0.35)
                return True
        except Exception:
            pass
    return False


def _wait_search_tweets_or_empty(page, timeout=10.0):
    """Arama sayfasında ilk tweeti bekle; boş sonuç (emptyState) görülürse beklemeden dön."""
    tweet_loc = page.locator('article[data-testid="tweet"]')
    empty_loc = page.locator('[data-testid="emptyState"]')
    deadline = time.monotonic() + float(timeout)
    while True:
        try:
            if hasattr(page, "is_closed") and page.is_closed():
                return False
        except Exception:
            pass
        try:
            if empty_loc.count() and empty_loc.first.is_visible():
                return False
        except Exception:
            pass
        rem_ms = max(200, min(1500, int((deadline - time.monotonic()) * 1000)))
        try:
            tweet_loc.first.wait_for(state="visible", timeout=rem_ms)
            return True
        except Exception:
            if time.monotonic() >= deadline:
                return False


def mark_hashtag_posts(page, tag, like=False, repost=False, log=print, target=HASHTAG_MARK_TARGET,
                       max_duration=35.0):
    """Hashtag'in Latest (En son) sayfasında seçili Like ve/veya Repost işlemini uygular.
    İşaretlenecek yeni gönderi kalmadığında veya sayfa sonuna ulaşıldığında beklemeden/döngüye
    girmeden işlemi temizce sonlandırır."""
    if not like and not repost:
        raise RuntimeError(f"{tag} için en az bir işlem seç (Like ve/veya Repost).")
    page.bring_to_front()
    log(f"{tag} (Latest / En son) sayfası açılıyor...")
    try:
        page.goto(hashtag_search_url(tag), wait_until="domcontentloaded", timeout=15000)
    except TypeError:
        page.goto(hashtag_search_url(tag), wait_until="domcontentloaded")
    _ensure_latest_tab(page, tag, log=log)
    if not _wait_search_tweets_or_empty(page, timeout=10.0):
        log(f"{tag} (Latest) için işaretlenecek mesaj bulunamadı — işlem bitirildi.", error=True)
        return {"acted": 0, "skipped": 0, "seen": 0, "exhausted": True}
    _human_pause(0.05, 0.10)

    seen = set()
    acted = 0
    skipped = 0
    consec_skipped = 0
    idle_scrolls = 0
    no_action_passes = 0
    consec_errs = 0
    passes = 0
    next_break = random.randint(10, 14)
    max_seen = max(target * 4, 120)
    max_passes = max(25, target + 8)
    consec_skipped_limit = 8
    deadline = time.monotonic() + float(max_duration)
    exhausted = False

    while acted < target and idle_scrolls < 2 and no_action_passes < 2 and len(seen) < max_seen and passes < max_passes:
        if time.monotonic() >= deadline:
            exhausted = True
            break
        try:
            if hasattr(page, "is_closed") and page.is_closed():
                exhausted = True
                break
        except Exception:
            pass
        passes += 1
        arts = page.locator('article[data-testid="tweet"]')
        count = arts.count()
        new_in_pass = False
        acted_in_pass = 0
        for i in range(count):
            if acted >= target or time.monotonic() >= deadline:
                break
            art = arts.nth(i)
            fast_info = _inspect_tweet_fast(art)
            if fast_info is not None:
                if fast_info.get("isAd"):
                    continue
                sid = extract_status_id(fast_info.get("href") or "")
                if sid:
                    key = f"id:{sid}"
                else:
                    t_norm = _norm(fast_info.get("txt") or "")[:80]
                    key = f"txt:{t_norm}" if t_norm else None
            else:
                try:
                    if art.locator('[data-testid="placementTracking"]').count():
                        continue
                except Exception:
                    pass
                key = _tweet_status_key(art)
            if not key:
                continue
            if key in seen:
                continue
            seen.add(key)
            new_in_pass = True

            need_like = bool(like and not (fast_info and fast_info.get("liked")))
            need_repost = bool(repost and not (fast_info and fast_info.get("reposted")))
            if not need_like and not need_repost:
                skipped += 1
                consec_skipped += 1
                if consec_skipped >= consec_skipped_limit:
                    exhausted = True
                    break
                continue

            # Kartı tek seferde ekran ortasına getir (üst sabit başlık engelini ve 2x scroll maliyetini önler)
            pre_scrolled = False
            try:
                art.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
                pre_scrolled = True
            except Exception:
                pass

            did_any = False
            try:
                if need_like:
                    if _click_tweet_action_safe(
                        page,
                        art,
                        lambda a=art, pc=(fast_info is not None): _do_like(
                            a, log, quiet=True, pause=0.01, page=page, fast=True, prechecked=pc,
                        ),
                        is_done=lambda a=art: bool(a.locator('[data-testid="unlike"]').count()),
                        pre_scrolled=pre_scrolled,
                    ):
                        did_any = True
                if need_repost:
                    if need_like and did_any:
                        _human_pause(0.01, 0.02)
                    if _click_tweet_action_safe(
                        page,
                        art,
                        lambda a=art, pc=(fast_info is not None): _do_repost(
                            page, a, log, quiet=True, pause=0.01, fast=True, prechecked=pc,
                        ),
                        is_done=lambda a=art: bool(
                            a.locator('[data-testid="unretweet"]').count()
                            and a.locator('[data-testid="unretweet"]').first.is_visible()
                        ),
                        cleanup=lambda p=page: p.keyboard.press("Escape"),
                        pre_scrolled=pre_scrolled,
                    ):
                        did_any = True
                consec_errs = 0
            except Exception as e:
                consec_errs += 1
                log(f"{tag} bir mesajda atlandı: {str(e)[:80]}")
                if consec_errs >= 5:
                    raise RuntimeError(f"{tag} işaretlenirken art arda hatalar oluştu: {e}")
                continue

            if did_any:
                acted += 1
                acted_in_pass += 1
                consec_skipped = 0
                if acted % 5 == 0 or acted == target:
                    log(f"{tag}: {acted}/{target} mesaj işaretlendi...")
                if acted < target and acted >= next_break:
                    log(f"{tag}: doğal okuma molası...")
                    _human_pause(0.15, 0.28)
                    next_break = acted + random.randint(10, 14)
                _human_pause(0.01, 0.025)
            else:
                skipped += 1
                consec_skipped += 1
                if consec_skipped >= consec_skipped_limit:
                    exhausted = True
                    break

        if acted >= target or exhausted or time.monotonic() >= deadline:
            break
        if new_in_pass:
            idle_scrolls = 0
        else:
            idle_scrolls += 1
        if acted_in_pass > 0:
            no_action_passes = 0
        else:
            no_action_passes += 1
        if idle_scrolls >= 2 or no_action_passes >= 2:
            exhausted = True
            break
        try:
            ratio = round(random.uniform(0.70, 0.98), 2)
            scroll_res = page.evaluate(
                f"() => {{ const y0 = window.scrollY || 0; "
                f"window.scrollBy(0, Math.max(640, Math.floor((window.innerHeight || 800) * {ratio}))); "
                f"return {{y0, y1: window.scrollY || 0}}; }}"
            )
            if (
                not new_in_pass
                and isinstance(scroll_res, dict)
                and scroll_res.get("y1") == scroll_res.get("y0")
            ):
                exhausted = True
                break
        except Exception:
            exhausted = True
            break
        _human_pause(0.22, 0.35) if not new_in_pass else _human_pause(0.14, 0.24)

    _human_pause(0.05, 0.10)
    try:
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=8000)
        except TypeError:
            page.goto(HOME_URL, wait_until="domcontentloaded")
    except Exception:
        pass
    if acted >= target:
        log(f"{tag} (Latest): {acted} mesaj işaretlendi ✓" + (f" ({skipped} zaten işaretli atlandı)" if skipped else ""))
    elif acted == 0 and skipped > 0:
        log(
            f"{tag} (Latest): incelenen {len(seen)} mesajın tamamı ({skipped}) zaten işaretli; "
            "işaretlenecek yeni mesaj kalmadı, işlem bitirildi.",
            error=True,
        )
    elif acted > 0:
        log(
            f"{tag} (Latest): işaretlenecek başka mesaj kalmadı — {acted}/{target} mesaj işaretlendi ✓ "
            f"(sayfada {len(seen)} mesaj incelendi"
            + (f", {skipped} zaten işaretli" if skipped else "") + ")"
        )
    else:
        log(
            f"{tag} (Latest): işaretlenecek yeni mesaj kalmadı "
            f"(sayfada {len(seen)} mesaj incelendi"
            + (f", {skipped} zaten işaretli" if skipped else "") + ")",
            error=True,
        )
    return {"acted": acted, "skipped": skipped, "seen": len(seen), "exhausted": bool(exhausted or acted < target)}


def mark_hashtag_plan(tag, like, repost, log, done, target=HASHTAG_MARK_TARGET):
    try:
        if not ensure_chrome(log):
            done(False)
            return
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(CDP_URL)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = find_x_page(context)
            if not is_logged_in(page, timeout=3000):
                log("X'e giriş yapılmamış. Lütfen açılan Chrome penceresinde giriş yap, sonra tekrar dene.", error=True)
                done(False)
                return
            res = mark_hashtag_posts(page, tag, like=like, repost=repost, log=log, target=target)
            acted = int((res or {}).get("acted", 0))
            seen = int((res or {}).get("seen", 0))
            done(seen > 0 and acted >= target)
    except Exception as e:
        traceback.print_exc()
        log(f"Hashtag işaretleme hatası: {e}", error=True)
        done(False)


def _open_url_in_chrome_or_browser(url, log=None, label="", on_page=None, fallback_url=None):
    """URL'yi CDP Chrome açıksa yeni sekmede, değilse varsayılan tarayıcıda aç."""
    dest = label or url
    if cdp_alive():
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(CDP_URL)
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                page = context.new_page()
                page.bring_to_front()
                page.goto(url, wait_until="domcontentloaded")
                if on_page is not None:
                    res = on_page(page)
                    if res:
                        return res
                if log:
                    log(f"{dest} açıldı.")
                return "chrome"
        except Exception as e:
            if log:
                log(f"Chrome sekmesi açılamadı ({e}); varsayılan tarayıcı deneniyor...")
    target = fallback_url or url
    if webbrowser.open(target):
        if log:
            log(f"{dest} varsayılan tarayıcıda açıldı.")
        return "browser"
    if log:
        log(f"{dest} açılamadı.", error=True)
    return None


def _open_x_message_screen(handle=AUTHOR_X_HANDLE, log=None):
    """@handle için X mesaj/DM ekranını aç (CDP Chrome açıksa yeni sekmede, değilse tarayıcıda)."""
    handle = (handle or AUTHOR_X_HANDLE).lstrip("@").strip()
    q_handle = urllib.parse.quote(handle, safe="")
    intent_url = f"https://x.com/intent/post?text=%40{q_handle}%20"
    profile_url = f"https://x.com/{q_handle}"

    def _route_dm_or_compose(page):
        dm_btn = page.locator('[data-testid="sendDMFromProfile"]').first
        try:
            page.locator(
                '[data-testid="sendDMFromProfile"], [data-testid="editProfileButton"]'
            ).first.wait_for(state="visible", timeout=3500)
        except Exception:
            pass
        if dm_btn.count() and dm_btn.is_visible():
            dm_btn.click(timeout=5000)
            if log:
                log(f"@{handle} için X mesaj (DM) ekranı açıldı.")
            return "dm"
        # Kendi profili veya DM kapalıysa doğrudan @handle etiketli mesaj yazma ekranına geç
        page.goto(intent_url, wait_until="domcontentloaded")
        if log:
            log(f"@{handle} için X mesaj yazma ekranı açıldı.")
        return "compose"

    return _open_url_in_chrome_or_browser(
        profile_url,
        log=log,
        label=f"@{handle} için X mesaj ekranı",
        on_page=_route_dm_or_compose,
        fallback_url=intent_url,
    )


def _open_youtube_channel(handle=AUTHOR_YT_HANDLE, log=None):
    """@handle YouTube kanalını aç (CDP Chrome açıksa yeni sekmede, değilse tarayıcıda)."""
    handle = (handle or AUTHOR_YT_HANDLE).lstrip("@").strip()
    q_handle = urllib.parse.quote(handle, safe="")
    channel_url = f"https://www.youtube.com/@{q_handle}"
    return _open_url_in_chrome_or_browser(
        channel_url,
        log=log,
        label=f"YouTube: @{handle} kanalı",
    )


def _do_bookmark(tweet, log, page=None):
    rm = tweet.locator('[data-testid="removeBookmark"]')
    if rm.count() and rm.first.is_visible():
        log("Bu gönderi zaten yer imlerine ekli — Bookmark atlandı.")
        return
    _human_click(page, tweet.locator('[data-testid="bookmark"]').first, timeout=8000)
    _human_pause(0.85, 1.75)
    log("Bookmark ✓")


def _dialog_textarea_visible(page):
    try:
        loc = page.locator(SEL_DIALOG_TEXTAREA).first
        return bool(loc.count() and loc.is_visible())
    except Exception:
        return False


def _dialog_belongs_to_status(page, sid):
    if not sid:
        return False
    for sel in (
        f'[role="dialog"] a[href*="/status/{sid}"]',
        f'[role="dialog"] [data-testid="tweet"] a[href*="/status/{sid}"]',
    ):
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return True
        except Exception:
            pass
    return False


def _dismiss_stale_dialog_for_status(page, sid):
    """Açık bir compose dialog'u varsa hedef sid ile doğrula; değilse kapat.
    Hedef sid'e ait doğrulanmış bir dialog zaten açıksa True döner."""
    if not _dialog_textarea_visible(page):
        return False
    if _dialog_belongs_to_status(page, sid):
        return True
    _dismiss_composer(page)
    if _dialog_textarea_visible(page):
        try:
            page.keyboard.press("Escape")
            time.sleep(0.3)
            _dismiss_discard_dialog(page)
        except Exception:
            pass
    return False


def _reply_exists_on_profile(page, text, has_media=False):
    """Yanıt hedef sayfada sıralama yüzünden görünmüyorsa kullanıcının /with_replies sekmesinden doğrula.
    Geçici CDP/ağ/profil hatalarını 'bulunamadı' ile karıştırmamak için VerificationError yükseltir."""
    try:
        prof = _profile_path(page)
        if not prof:
            raise VerificationError("Profil bağlantısı okunamadı.")
        page.goto(f"https://x.com{prof}/with_replies", wait_until="domcontentloaded")
        if (text or "").strip():
            return _check_tweet_articles(page, text, max_items=6, has_media=has_media)
        return bool(has_media and _latest_post_has_media(page, max_items=3))
    except VerificationError:
        raise
    except Exception as e:
        raise VerificationError(f"Profil yanıtları kontrol edilirken hata oluştu: {e}") from e


def _do_reply(page, tweet, sid, text, log, image_path=None, styled_runs=None, plain_text=None):
    log("Yanıt penceresi açılıyor...")
    has_text = bool((text or "").strip())
    has_media = bool(image_path)
    r_state = {"tweet": tweet, "opened": False}

    def _open_reply_box():
        if r_state["opened"] and _dialog_textarea_visible(page):
            return _get_composer(page)
        if _dismiss_stale_dialog_for_status(page, sid):
            r_state["opened"] = True
            return _get_composer(page)
        target = _find_tweet_article(page, sid, timeout=10000) if r_state["tweet"] is None else r_state["tweet"]
        _human_click(page, target.locator('[data-testid="reply"]').first, timeout=8000)
        page.locator(SEL_DIALOG_TEXTAREA).first.wait_for(state="visible", timeout=10000)
        r_state["opened"] = True
        return _get_composer(page)

    posted, how, strat = _prepare_and_submit(
        page, _open_reply_box, text, log, image_path=image_path,
        reset_fn=lambda: r_state.update(tweet=None), fail_prefix="Yanıt metni yerleştirilemedi",
        styled_runs=styled_runs, plain_text=plain_text,
    )
    check_text = (plain_text or text) if strat == "rich" else text
    if how == "confirmed":
        _verify_composed(page, posted, check_text, log, f"reply/{strat}", has_media=has_media)
        log("Reply ✓")
        return
    if how == "modal_closed":
        # pencere kapandı: yanıt büyük olasılıkla gitti. Önce mevcut sayfaya, ardından
        # sıralama/kısaltma nedeniyle bulunmazsa kullanıcının Yanıtlar sekmesine bak.
        verify_err = None
        for wait in (2, 4):
            time.sleep(wait)
            if has_text and _check_tweet_articles(page, check_text, max_items=15, has_media=has_media):
                log("Reply ✓ (yanıt sayfada doğrulandı)")
                return
            try:
                page.reload(wait_until="domcontentloaded")
            except Exception as e:
                verify_err = e
        try:
            if _reply_exists_on_profile(page, check_text, has_media=has_media):
                log("Reply ✓ (yanıt profilinde doğrulandı)")
                return
        except VerificationError as ve:
            raise SubmitAttempted(
                f"Yanıt penceresi kapandı ancak doğrulama tamamlanamadı ({ve}). "
                "TEKRAR GÖNDERMEDEN önce profilini kontrol et (çift paylaşım olmasın)."
            ) from ve
        if verify_err is not None:
            raise SubmitAttempted(
                f"Yanıt penceresi kapandı ancak sayfa doğrulaması hata verdi ({verify_err}). "
                "TEKRAR GÖNDERMEDEN önce profilini kontrol et (çift paylaşım olmasın)."
            )
        raise SubmitAttempted(
            "Yanıt penceresi kapandı ama yanıt sayfada doğrulanamadı "
            "(profil yanıtlarında da bulunamadı). TEKRAR GÖNDERMEDEN önce profilini kontrol et (çift paylaşım olmasın)."
        )
    raise SubmitAttempted("X yanıt isteği başlatmadı (pencere açık kaldı). "
                          "TEKRAR GÖNDERMEDEN önce profilini kontrol et (çift paylaşım olmasın).")


_QUOTE_MENU_SELECTORS = (
    '[role="menuitem"] a[href="/compose/post"]',
    'a[role="menuitem"][href="/compose/post"]',
    '[role="menuitem"]:has(a[href="/compose/post"])',
    '[role="menuitem"]:has-text("Quote")',
    '[role="menuitem"]:has-text("Alıntı")',
)


def _do_quote(page, tweet, sid, text, log, image_path=None, styled_runs=None, plain_text=None):
    log("Alıntı (Quote) penceresi açılıyor...")
    has_media = bool(image_path)
    q_state = {"tweet": tweet, "opened": False}

    def _open_quote_box():
        if q_state["opened"] and (_dialog_textarea_visible(page) or "/compose/post" in (page.url or "")):
            return _get_composer(page)
        if _dismiss_stale_dialog_for_status(page, sid):
            q_state["opened"] = True
            return _get_composer(page)
        if f"/status/{sid}" not in (page.url or ""):
            page.goto(f"https://x.com/i/web/status/{sid}", wait_until="domcontentloaded")
            q_state["tweet"] = None
        target = q_state["tweet"] if q_state["tweet"] is not None else _find_tweet_article(page, sid, timeout=10000)
        rt_btn = None
        for r_sel in ('[data-testid="retweet"]', '[data-testid="unretweet"]'):
            cand = target.locator(r_sel).first
            try:
                if cand.count() and cand.is_visible():
                    rt_btn = cand
                    break
            except Exception:
                pass
        if rt_btn is None:
            raise RuntimeError("Alıntılama (Quote) için Repost/Quote menü butonu bulunamadı.")
        _human_click(page, rt_btn, timeout=8000)
        combined_q = ", ".join(_QUOTE_MENU_SELECTORS)
        page.locator(combined_q).first.wait_for(state="visible", timeout=6000)
        q_item = None
        for q_sel in _QUOTE_MENU_SELECTORS:
            loc = page.locator(q_sel).first
            try:
                if loc.count() and loc.is_visible():
                    q_item = loc
                    break
            except Exception:
                pass
        if q_item is None:
            raise RuntimeError("Açılan menüde Quote (Alıntıla) seçeneği bulunamadı.")
        _human_pause(0.20, 0.50)
        _human_click(page, q_item, timeout=5000)
        page.locator(f'{SEL_DIALOG_TEXTAREA}, [data-testid="tweetTextarea_0"]').first.wait_for(
            state="visible", timeout=10000
        )
        q_state["opened"] = True
        return _get_composer(page)

    posted, how, strat = _prepare_and_submit(
        page, _open_quote_box, text, log, image_path=image_path,
        reset_fn=lambda: q_state.update(tweet=None), fail_prefix="Alıntı metni yerleştirilemedi",
        styled_runs=styled_runs, plain_text=plain_text,
    )
    check_text = (plain_text or text) if strat == "rich" else text
    if how == "confirmed":
        _verify_composed(page, posted, check_text, log, f"quote/{strat}", has_media=has_media, quoted_sid=sid)
        log("Quote ✓")
        return
    if how == "modal_closed":
        if _post_exists(page, check_text, has_media=has_media, quoted_sid=sid):
            log("Quote ✓ (alıntı profilinde doğrulandı)")
            return
        raise SubmitAttempted("Alıntı penceresi kapandı ama alıntı profilde doğrulanamadı. "
                              "TEKRAR GÖNDERMEDEN önce profilini kontrol et (çift paylaşım olmasın).")
    raise SubmitAttempted("X alıntı isteği başlatmadı (pencere açık kaldı). "
                          "TEKRAR GÖNDERMEDEN önce profilini kontrol et (çift paylaşım olmasın).")


def do_link_actions(page, plan, log):
    """Linkteki gönderiye seçilen işlemleri uygula: Like / Bookmark / Repost / Reply / Quote."""
    sid = extract_status_id(plan["link"])
    if not sid:
        raise RuntimeError("Linkten gönderi kimliği çözülemedi. Örnek biçim: "
                           "https://x.com/kullanici/status/1234567890123456789")
    page.bring_to_front()
    log("İşlem yapılacak gönderi açılıyor...")
    page.goto(f"https://x.com/i/web/status/{sid}", wait_until="domcontentloaded")
    tweet = _find_tweet_article(page, sid, timeout=15000)
    _simulate_reading_glance(page)

    passive_steps = []
    if plan.get("like"):
        passive_steps.append(lambda: _do_like(tweet, log, page=page))
    if plan.get("bookmark"):
        passive_steps.append(lambda: _do_bookmark(tweet, log, page=page))
    if plan.get("repost"):
        passive_steps.append(lambda: _do_repost(page, tweet, log))
    if len(passive_steps) > 1:
        random.shuffle(passive_steps)
    for idx, step_fn in enumerate(passive_steps):
        if idx:
            _human_pause(0.5, 1.2)
        step_fn()

    runs = plan.get("styled_runs")
    plain = plan.get("plain_text")
    extra_kw = {"styled_runs": runs, "plain_text": plain} if runs else {}
    if plan.get("reply"):
        if passive_steps:
            _human_pause(0.6, 1.4)
        _do_reply(page, tweet, sid, plan["text"], log, image_path=plan.get("image"), **extra_kw)
        track_counter(COUNTER_POST)
    if plan.get("quote"):
        if passive_steps or plan.get("reply"):
            _human_pause(0.8, 1.6)
        _do_quote(page, tweet, sid, plan["text"], log, image_path=plan.get("image"), **extra_kw)
        track_counter(COUNTER_POST)
    _human_pause(1.0, 2.2)
    try:
        page.goto(HOME_URL, wait_until="domcontentloaded")
    except Exception:
        pass


def send_plan(plan, log, done):
    """Planı sırayla uygula: (yeni gönderi) + (link işlemleri: Like/Bookmark/Repost/Reply/Quote)."""
    try:
        if not ensure_chrome(log):
            done(False)
            return
        _note_action_burst(log)
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(CDP_URL)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = find_x_page(context)
            if not is_logged_in(page, timeout=3000):
                log("X'e giriş yapılmamış. Lütfen açılan Chrome penceresinde giriş yap, sonra tekrar dene.", error=True)
                done(False)
                return
            img = plan.get("image") or None
            if plan.get("post_new"):
                log("Yeni gönderi atılıyor...")
                runs = plan.get("styled_runs")
                plain = plan.get("plain_text")
                extra_kw = {"styled_runs": runs, "plain_text": plain} if runs else {}
                do_send(page, plan["text"], log, image_path=img, **extra_kw)
                track_counter(COUNTER_POST)
                if plan.get("do_link") and plan.get("link"):
                    _human_pause(1.2, 2.5)
            if plan.get("do_link") and plan.get("link"):
                do_link_actions(page, plan, log)
            log("Tüm işlemler tamam ✓")
            done(True)
    except SubmitAttempted as e:
        # Gönderim bir kez denendi; doğrulama başarısız olsa bile TEKRAR yapılmaz.
        log(f"Gönderim denendi ama doğrulanamadı — otomatik tekrar YOK: {e}", error=True)
        done(False, no_retry=True)
    except ApiRejected as e:
        log(f"Hata: {e}", error=True)
        done(False)
    except Exception as e:
        traceback.print_exc()
        log(f"Hata: {e}", error=True)
        done(False)


# ---------------------------------------------------------------- arayüz temaları

_THEMES = {
    "light": {
        "bg": "#f1f5f9",
        "sash": "#cbd5e1",
        "card": "#ffffff",
        "card_border": "#e2e8f0",
        "sub": "#f8fafc",
        "input_border": "#cbd5e1",
        "pill": "#f1f5f9",
        "fg": "#0f172a",
        "muted": "#64748b",
        "primary": "#1d9bf0",
        "primary_hover": "#1a8cd8",
        "emerald": "#059669",
        "emerald_hover": "#047857",
        "violet": "#6d4fc2",
        "violet_hover": "#5b3fb3",
        "teal": "#0f766e",
        "teal_hover": "#0d5f58",
        "danger": "#e0245e",
        "danger_bg": "#ffe4e6",
        "ok": "#16a34a",
        "ok_bg": "#dcfce7",
        "ok_fg": "#166534",
        "warn_bg": "#fef3c7",
        "warn_fg": "#92400e",
        "over_bg": "#dc2626",
        "over_fg": "#ffffff",
        "sel_bg": "#1e3a8a",
        "sel_fg": "#ffffff",
        "btn_sec_bg": "#eef2f6",
        "btn_sec_fg": "#1e293b",
        "btn_sec_hover": "#e2e8f0",
        "meter_track": "#e2e8f0",
        "meter_low": "#38bdf8",
        "meter_idle": "#94a3b8",
        "link_x": "#1d9bf0",
        "link_yt": "#d93025",
        "chk_select": "#ffffff",
        "ring_track": "#e2e8f0",
    },
    "dark": {
        "bg": "#0b1120",
        "sash": "#1e293b",
        "card": "#111827",
        "card_border": "#1f2937",
        "sub": "#0f172a",
        "input_border": "#334155",
        "pill": "#1e293b",
        "fg": "#f1f5f9",
        "muted": "#94a3b8",
        "primary": "#1d9bf0",
        "primary_hover": "#38bdf8",
        "emerald": "#10b981",
        "emerald_hover": "#059669",
        "violet": "#7c5ce0",
        "violet_hover": "#6d4fc2",
        "teal": "#0d9488",
        "teal_hover": "#0f766e",
        "danger": "#f43f5e",
        "danger_bg": "#4c0519",
        "ok": "#22c55e",
        "ok_bg": "#064e3b",
        "ok_fg": "#86efac",
        "warn_bg": "#451a03",
        "warn_fg": "#fcd34d",
        "over_bg": "#f43f5e",
        "over_fg": "#0b1120",
        "sel_bg": "#38bdf8",
        "sel_fg": "#0b1120",
        "btn_sec_bg": "#1e293b",
        "btn_sec_fg": "#e2e8f0",
        "btn_sec_hover": "#334155",
        "meter_track": "#0f172a",
        "meter_low": "#38bdf8",
        "meter_idle": "#475569",
        "link_x": "#38bdf8",
        "link_yt": "#f87171",
        "chk_select": "#1e293b",
        "ring_track": "#334155",
    },
}


_DEFAULT_RECENT_EMOJIS = ("🔥", "✅", "👇", "📢", "🇹🇷", "❤️", "🙏", "💡", "👏", "🚀", "⚠️", "🤔")

_EMOJI_CATALOG = (
    ("Duygu", (
        ("😀", "gülümse mutlu neşe sevinç smile"),
        ("😄", "kahkaha gülüş neşe joy"),
        ("😁", "sırıtma diş mutlu grin"),
        ("😂", "gülmek ağla kahkaha komik lol"),
        ("🤣", "kahkaha yerlere yat komik"),
        ("😊", "tebessüm sıcak samimi utangaç"),
        ("😉", "göz kırpma ima"),
        ("😍", "kalp göz aşk hayran sevgi"),
        ("🥳", "kutlama parti doğum günü tebrik"),
        ("🤔", "düşünce soru merak sorgu"),
        ("😮", "şaşkınlık şok hayret"),
        ("😢", "üzgün ağla hüzün gözyaşı"),
        ("😭", "çok üzgün ağlama feryat"),
        ("😡", "kızgın öfke sinir tepki"),
        ("🤯", "şok akıl patlama şaşırtıcı"),
        ("🫡", "selam saygı görev hazır"),
        ("🙏", "dua rica teşekkür lütfen"),
        ("🙌", "yaşasın kutlama el kaldır"),
    )),
    ("Vurgu", (
        ("✅", "onay tamam doğru yeşil tik"),
        ("❌", "hayır iptal yanlış çarpı ret"),
        ("⚠️", "uyarı dikkat tehlike ikaz"),
        ("❗", "ünlem önemli acil dikkat"),
        ("‼️", "çift ünlem çok acil kritik"),
        ("❓", "soru işareti neden nasıl"),
        ("💡", "fikir ampul öneri çözüm zeka"),
        ("🔥", "ateş sıcak gündem bomba popüler"),
        ("⚡", "şimşek hızlı flaş son dakika enerji"),
        ("💥", "patlama flaş büyük olay"),
        ("✨", "parıltı yeni güzel temiz özel"),
        ("⭐", "yıldız favori önemli iyi"),
        ("🌟", "parlak yıldız öne çıkan"),
        ("🎯", "hedef tam isabet amaç odak"),
        ("📌", "iğne sabit önemli not duyuru"),
        ("📍", "konum adres yer nokta"),
        ("👉", "işaret bak sağ yön"),
        ("👇", "aşağı bak devamı yorum oku"),
    )),
    ("El & Kalp", (
        ("👍", "beğen onay tamam güzel like"),
        ("👎", "beğenme ret kötü dislike"),
        ("👌", "tamam harika ok"),
        ("✌️", "zafer barış iki"),
        ("🤝", "anlaşma el sıkış destek birlik"),
        ("💪", "güç kuvvet destek başarabiliriz"),
        ("✊", "dayanışma kararlılık hak mücadele"),
        ("👏", "alkış tebrik bravo helal"),
        ("🫶", "sevgi eller kalp destek"),
        ("❤️", "kalp aşk sevgi kırmızı"),
        ("🧡", "turuncu kalp samimi"),
        ("💙", "mavi kalp güven"),
        ("🤍", "beyaz kalp barış temiz"),
        ("💔", "kırık kalp hüzün hayal kırıklığı"),
        ("💯", "yüzde yüz tam haklı kesin"),
        ("🏆", "kupa ödül şampiyon başarı"),
    )),
    ("Gündem", (
        ("📢", "duyuru megafon çağrı ses"),
        ("📣", "ilan anons kampanya"),
        ("📰", "haber gazete basın medya"),
        ("📝", "not yazı dilekçe yazı metin"),
        ("📊", "grafik veri istatistik rapor"),
        ("📈", "artış yükseliş büyüme borsa"),
        ("📉", "düşüş azalış kriz ekonomi"),
        ("💰", "para bütçe kazanç finans"),
        ("💵", "nakit dolar maaş ödeme"),
        ("🏦", "banka kurum resmi ekonomi"),
        ("⚖️", "adalet hukuk terazi mahkeme hak"),
        ("🏛️", "meclis devlet kamu bina"),
        ("🇹🇷", "türkiye türk bayrak vatan ankara"),
        ("🌍", "dünya küresel evren çevre"),
        ("🚀", "roket hız yükseliş fırlatma"),
        ("⏳", "zaman kum saati bekleme süre"),
    )),
    ("Teknoloji", (
        ("🤖", "robot yapay zeka ai bot"),
        ("💻", "bilgisayar yazılım kod ekran"),
        ("📱", "telefon mobil uygulama sosyal"),
        ("🧠", "beyin zeka akıl model"),
        ("🔍", "arama inceleme araştırma büyüteç"),
        ("🔒", "kilit güvenlik gizlilik şifre"),
        ("🔑", "anahtar erişim şifre çözüm"),
        ("📸", "kamera fotoğraf görsel ekran"),
        ("🎬", "video film yayın klip"),
        ("🎙️", "mikrofon ses podcast konuşma"),
        ("🔗", "link bağlantı adres url"),
        ("🧵", "flood zincir seri iplik"),
        ("💬", "yorum mesaj sohbet yanıt"),
        ("🔁", "repost retweet paylaşım tekrar"),
        ("🕒", "saat zaman tarih vakit"),
        ("📅", "takvim tarih gün etkinlik"),
    )),
)


# ---------------------------------------------------------------- arayüz

class XPoster:
    def __init__(self, root):
        self.root = root
        root.title("X Poster")
        root.geometry("1040x680")
        root.minsize(880, 600)

        self.q = queue.Queue()
        self.busy = False
        self.gen_busy = False
        self._yz_running = False
        self._yz_gen_token = 0
        self._yz_cancel_ev = None
        self.img_busy = False
        self.stt_state = "idle"
        self._stt_cancel = False
        self._stt_accept_text = False
        self._stt_run_id = 0
        self._stt_perm_granted = False   # Her uygulama açılışında arayüzden temiz izin ister
        self._stt_device_index = None
        self._stt_devices = []
        self._stt_perm_win = None
        self._stt_dict_win = None
        self._stt_active_model_key = _DEFAULT_STT_MODEL
        self.stt_glossary = ""
        self.stt_controller = NativeSTTController(emit_cb=self._on_stt_event)
        self.theme = "light"
        self._t_items = []
        self._conn_state = "connecting"
        self._status_err = False
        self._last_meter = (0.0, 0.0012, False, False)
        self._char_count = 0
        self._fmt_bold = False
        self._fmt_italic = False
        self.used_angles = []
        self.used_focuses = []
        self.used_keywords = []
        self.used_structures = []
        self.used_openings = []
        self.used_img_styles = []
        self.used_img_focuses = []
        self.used_img_envs = []
        self.used_img_metaphors = []
        self.recent_image_prompts = []
        self.recent_outputs = []
        self.ht_vars = {}
        self._ht_pending_prefs = {}
        self._ht_rendered_tags = None
        self._ht_mark_btns = []
        self._ht_canvas_w = 0
        self._auto_phase = "idle"
        self._auto_sent_count = 0
        self._auto_next_at = None
        self._auto_after_id = None
        self._auto_token = 0
        self._auto_cycle_token = None
        self._auto_gen_ok = False
        self._batch_active = False
        self._batch_phase = "idle"
        self._batch_total = 0
        self._batch_done = 0
        self._batch_token = 0
        self._batch_cycle_token = None
        self._batch_gen_ok = False
        self._batch_after_id = None
        self._recent_emojis = list(_DEFAULT_RECENT_EMOJIS)
        self._emoji_win = None
        self._emoji_cat = "Tümü"
        self._emoji_refs = {}
        self.image_path = ""
        self.image_meta = ""
        self._thumb_photo = None
        self._preview_win = None
        self.last_send_sig = None
        self.last_send_time = 0.0
        self._last_link_clicks = {}
        self._resend_armed = False
        self._loaded = False   # Kritik: state yüklenmeden _save_state YAZMAZ (boşaltma bug'ı)
        self._login_done = threading.Event()
        threading.Thread(target=_serve_yz, daemon=True).start()

        def reg(w, role):
            self._t_items.append((w, role))
            return w

        def make_card(parent, padx=10, pady=8):
            return reg(tk.Frame(parent, highlightthickness=1, bd=0, padx=padx, pady=pady), "card")

        # --- Üst Tek-Sayfa Başlık Şeridi
        header_card = make_card(root, padx=12, pady=6)
        header_card.pack(side="top", fill="x", padx=14, pady=(10, 4))
        hdr_left = reg(tk.Frame(header_card), "card_plain")
        hdr_left.pack(side="left")
        reg(tk.Label(hdr_left, text="𝕏", font=("Segoe UI", 10, "bold"), padx=7, pady=1), "badge_primary").pack(side="left")
        reg(tk.Label(hdr_left, text="X Poster", font=("Segoe UI", 11, "bold")), "lbl").pack(side="left", padx=(8, 6))
        reg(tk.Label(hdr_left, text="Tek Sayfa Stüdyo", font=("Segoe UI", 8), padx=7, pady=2), "pill_muted").pack(side="left")

        hdr_right = reg(tk.Frame(header_card), "card_plain")
        hdr_right.pack(side="right")
        self.var_xuy = tk.BooleanVar(value=True)
        self.xuy_chk = reg(
            tk.Checkbutton(
                hdr_right, text="X-UY (≤ 280 krk)", variable=self.var_xuy,
                command=self.update_count, font=("Segoe UI", 8, "bold"),
                padx=8, pady=2, bd=0, highlightthickness=1, cursor="hand2",
            ),
            "chk_pill",
        )
        self.xuy_chk.pack(side="left", padx=(0, 8))
        self.theme_btn = reg(
            tk.Button(
                hdr_right, text="🌙 Koyu", command=self.toggle_theme,
                relief="flat", bd=0, highlightthickness=1,
                font=("Segoe UI", 8, "bold"), cursor="hand2", padx=9, pady=2,
            ),
            "btn_sec",
        )
        self.theme_btn.pack(side="left", padx=(0, 8))
        self.conn_pill = tk.Label(hdr_right, text="● Chrome bağlanıyor...", font=("Segoe UI", 8, "bold"), padx=8, pady=2)
        self.conn_pill.pack(side="left")

        # Alt sabit şerit ÖNCE side="bottom" ile yerleştirilir -> bölmeler oynatılsa da
        # Gönder / Durum / Sağ alt profil linkleri asla ekrandan taşmaz.
        bottom_wrap = reg(tk.Frame(root), "bg")
        bottom_wrap.pack(side="bottom", fill="x", padx=14, pady=(4, 10))
        bottom_card = make_card(bottom_wrap, padx=12, pady=7)
        bottom_card.pack(fill="x")

        bottom = reg(tk.Frame(bottom_card), "card_plain")
        bottom.pack(fill="x")
        reg(tk.Label(bottom, text="Ctrl+Enter ile hızlı gönder", font=("Segoe UI", 8)), "muted").pack(side="left")
        self.send_btn = reg(
            tk.Button(
                bottom, text="Gönder ↗", width=15, command=self.on_send,
                relief="flat", bd=0, font=("Segoe UI", 10, "bold"),
                cursor="hand2", pady=3, state="disabled",
            ),
            "btn_primary",
        )
        self.send_btn.pack(side="right")

        status_row = reg(tk.Frame(bottom_card), "card_plain")
        status_row.pack(fill="x", pady=(4, 0))
        self.status = reg(
            tk.Label(
                status_row, text="Chrome'a bağlanılıyor...", anchor="w", justify="left",
                font=("Segoe UI", 9), wraplength=580,
            ),
            "muted",
        )
        self.status.pack(side="left", fill="x", expand=True)
        links_box = reg(tk.Frame(status_row), "card_plain")
        links_box.pack(side="right", anchor="se", padx=(10, 0))
        link_specs = (
            ("author_link", f"x: @{AUTHOR_X_HANDLE}", "link_x", self.on_open_author_x),
            ("yt_link", f"YouTube: @{AUTHOR_YT_HANDLE}", "link_yt", self.on_open_youtube),
        )
        for idx, (attr, text, role, handler) in enumerate(link_specs):
            if idx:
                reg(tk.Label(links_box, text="|", font=("Segoe UI", 8)), "muted").pack(side="left", padx=6)
            lbl = reg(tk.Label(links_box, text=text, font=("Segoe UI", 8, "underline"), cursor="hand2"), role)
            lbl.pack(side="left")
            lbl.bind("<Button-1>", handler)
            setattr(self, attr, lbl)
        bottom_card.bind(
            "<Configure>",
            lambda e: self.status.config(
                wraplength=max(240, e.width - max(150, links_box.winfo_reqwidth() + 44))
            ),
        )

        # Ana yatay bölme: Sol = Mesaj / Hashtag / Konu, Sağ = Üretim & İşlemler
        self.main_pane = reg(
            tk.PanedWindow(
                root, orient="horizontal", sashwidth=7, sashpad=2,
                showhandle=False, sashrelief="flat", bd=0,
            ),
            "sash",
        )
        self.main_pane.pack(fill="both", expand=True, padx=14, pady=(2, 2))

        self._saved_sashes = None
        self.editor_pane = reg(
            tk.PanedWindow(
                self.main_pane, orient="vertical", sashwidth=7, sashpad=2,
                showhandle=False, sashrelief="flat", bd=0,
            ),
            "sash",
        )

        # 1) Mesaj Kartı + Alt Mikrofon Çubuğu
        pane_msg = make_card(self.editor_pane, padx=10, pady=5)
        msg_hdr = reg(tk.Frame(pane_msg), "card_plain")
        msg_hdr.pack(fill="x", pady=(0, 2))
        reg(tk.Label(msg_hdr, text="Ne paylaşmak istersin?", font=("Segoe UI", 9, "bold")), "lbl").pack(side="left")
        msg_hdr_r = reg(tk.Frame(msg_hdr), "card_plain")
        msg_hdr_r.pack(side="right")
        self.bold_btn = tk.Button(
            msg_hdr_r, text="B", command=self.toggle_bold,
            relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 9, "bold"),
            cursor="hand2", padx=5, pady=1,
        )
        self.bold_btn.pack(side="left", padx=(0, 3))
        self.italic_btn = tk.Button(
            msg_hdr_r, text="I", command=self.toggle_italic,
            relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 9, "italic"),
            cursor="hand2", padx=6, pady=1,
        )
        self.italic_btn.pack(side="left", padx=(0, 3))
        self.emoji_btn = reg(
            tk.Button(
                msg_hdr_r, text="😀", command=self.toggle_emoji_picker,
                relief="flat", bd=0, highlightthickness=1, font=("Segoe UI Emoji", 9),
                cursor="hand2", padx=5, pady=0,
            ),
            "btn_sec",
        )
        self.emoji_btn.pack(side="left", padx=(0, 5))
        self.clear_msg_btn = reg(
            tk.Button(
                msg_hdr_r, text="Temizle", command=self._on_clear_message,
                relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 8), cursor="hand2", padx=6, pady=1,
            ),
            "btn_sec",
        )
        self.clear_msg_btn.pack(side="left", padx=(0, 6))
        self._char_ring = tk.Canvas(msg_hdr_r, width=18, height=18, highlightthickness=0, bd=0)
        self._char_ring.pack(side="left", padx=(0, 5))
        self._ring_bg_id = self._char_ring.create_oval(2, 2, 16, 16, width=2)
        self._ring_arc_id = self._char_ring.create_arc(2, 2, 16, 16, start=90, extent=0, style="arc", width=2)
        self.counter = reg(tk.Label(msg_hdr_r, text=f"0/{LIMIT}", font=("Segoe UI", 9, "bold"), padx=7, pady=1), "pill_muted")
        self.counter.pack(side="left")

        # Her zaman görünür mikrofon + model + sözlük + imla şeridi en altta -> dar ekranda da taşmaz
        mic_dev_bar = reg(tk.Frame(pane_msg, highlightthickness=1, bd=0, padx=5, pady=1), "pill")
        mic_dev_bar.pack(side="bottom", fill="x", pady=(2, 0))
        reg(tk.Label(mic_dev_bar, text="🎙", font=("Segoe UI", 8)), "pill_muted").pack(side="left")
        self.mic_refresh_btn = reg(
            tk.Button(
                mic_dev_bar, text="↻", command=self._refresh_stt_devices,
                relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 8, "bold"), cursor="hand2", padx=5, pady=0,
            ),
            "btn_sec",
        )
        self.mic_refresh_btn.pack(side="right", padx=(3, 0))
        self.mic_fix_btn = reg(
            tk.Button(
                mic_dev_bar, text="İmla", command=self.on_fix_stt_spelling,
                relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 8, "bold"), cursor="hand2", padx=6, pady=0,
            ),
            "btn_sec",
        )
        self.mic_fix_btn.pack(side="right", padx=(3, 0))
        self.mic_dict_btn = reg(
            tk.Button(
                mic_dev_bar, text="Sözlük", command=self.open_stt_glossary_dialog,
                relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 8), cursor="hand2", padx=6, pady=0,
            ),
            "btn_sec",
        )
        self.mic_dict_btn.pack(side="right", padx=(3, 0))
        self.var_stt_model = tk.StringVar(value=_STT_MODEL_KEYS[_DEFAULT_STT_MODEL])
        self.mic_model_menu = reg(
            tk.OptionMenu(
                mic_dev_bar, self.var_stt_model, *_STT_MODEL_LABELS.keys(),
                command=self._on_stt_model_change,
            ),
            "opt",
        )
        self.mic_model_menu.config(font=("Segoe UI", 8), relief="flat", highlightthickness=1, bd=0, pady=0, padx=3)
        self.mic_model_menu.pack(side="right", padx=(4, 0))
        self.var_stt_dev = tk.StringVar(value="Mikrofonlar yükleniyor...")
        self.mic_dev_menu = reg(
            tk.OptionMenu(mic_dev_bar, self.var_stt_dev, "Mikrofonlar yükleniyor..."),
            "opt",
        )
        self.mic_dev_menu.config(font=("Segoe UI", 8), relief="flat", highlightthickness=1, bd=0, pady=0, anchor="w", width=10)
        self.mic_dev_menu.pack(side="left", fill="x", expand=True, padx=(4, 4))

        # Mikrofon şeridi side="bottom" ile yerleşir -> bölme küçültülse de gizlenmez.
        mic_bar = reg(tk.Frame(pane_msg, highlightthickness=1, bd=0, padx=6, pady=2), "pill")
        mic_bar.pack(side="bottom", fill="x", pady=(3, 0))
        self.mic_btn = tk.Button(
            mic_bar, text="🎤 Sesle Yaz", command=self.on_stt_toggle,
            relief="flat", bd=0, font=("Segoe UI", 9, "bold"), cursor="hand2", padx=9, pady=1,
        )
        self.mic_btn.pack(side="left")
        self.var_stt_sens = tk.StringVar(value="Normal")
        self.mic_sens = reg(
            tk.OptionMenu(
                mic_bar, self.var_stt_sens, *_STT_SENS_LABELS.keys(),
                command=self._on_stt_sens_change,
            ),
            "opt",
        )
        self.mic_sens.config(font=("Segoe UI", 8), relief="flat", highlightthickness=1, bd=0, pady=1)
        self.mic_sens.pack(side="left", padx=(6, 0))
        self.mic_meter = tk.Canvas(mic_bar, width=96, height=14, highlightthickness=1, bd=0)
        self.mic_meter.pack(side="left", padx=(6, 0))
        self._meter_fill = self.mic_meter.create_rectangle(0, 0, 0, 14, fill="#94a3b8", width=0)
        self._meter_thr = self.mic_meter.create_line(-10, 0, -10, 14, fill="#dc2626", width=2)
        self.mic_status = reg(
            tk.Label(mic_bar, text="Türkçe STT • tıkla ve konuş", anchor="w", font=("Segoe UI", 8)),
            "pill_muted",
        )
        self.mic_status.pack(side="left", fill="x", expand=True, padx=(8, 0))

        self.text = reg(
            scrolledtext.ScrolledText(
                pane_msg, height=4, wrap="word", font=("Segoe UI", 11),
                undo=True, exportselection=False, relief="flat", bd=0, highlightthickness=1, padx=6, pady=4,
            ),
            "text",
        )
        self.text.tag_configure("fmt_bold", font=("Segoe UI", 11, "bold"))
        self.text.tag_configure("fmt_italic", font=("Segoe UI", 11, "italic"))
        self.text.tag_configure("fmt_bi", font=("Segoe UI", 11, "bold italic"))
        self.text.pack(fill="both", expand=True)
        self.text.bind("<KeyPress>", self._on_text_key_press)
        self.text.bind("<KeyRelease>", self._on_text_key_release)
        self.text.bind("<ButtonRelease-1>", self._sync_cursor_format)
        self.text.bind("<<Paste>>", lambda e: self.root.after_idle(self.update_count))
        self.text.bind("<FocusOut>", self.update_count)
        self.text.bind("<Control-b>", lambda e: (self.toggle_bold(), "break")[1])
        self.text.bind("<Control-B>", lambda e: (self.toggle_bold(), "break")[1])
        self.text.bind("<Control-i>", lambda e: (self.toggle_italic(), "break")[1])
        self.text.bind("<Control-I>", lambda e: (self.toggle_italic(), "break")[1])
        self.text.bind("<Control-a>", lambda e: (self._text_select_all(self.text), "break")[1])
        self.text.bind("<Control-A>", lambda e: (self._text_select_all(self.text), "break")[1])
        self.text.bind("<Control-Return>", lambda e: (self.on_send(), "break")[1])
        self._attach_context_menu(self.text, allow_format=True, on_change=self.update_count)

        # 2) Hashtag Kartı
        pane_tags = make_card(self.editor_pane, padx=10, pady=7)
        tags_hdr = reg(tk.Frame(pane_tags), "card_plain")
        tags_hdr.pack(fill="x", pady=(0, 4))
        reg(tk.Label(tags_hdr, text="Hashtag'ler", font=("Segoe UI", 9, "bold")), "lbl").pack(side="left")
        self.var_send_hashtags = tk.BooleanVar(value=True)
        self.send_hashtags_chk = reg(
            tk.Checkbutton(
                tags_hdr, text="Hashtag Gönder", variable=self.var_send_hashtags,
                command=self.toggle_send_hashtags, font=("Segoe UI", 8, "bold"),
                padx=4, pady=0, bd=0, highlightthickness=0, cursor="hand2",
            ),
            "chk",
        )
        self.send_hashtags_chk.pack(side="left", padx=(8, 0))
        self.tags_hint_lbl = reg(
            tk.Label(tags_hdr, text="Her mesajın altına eklenir", font=("Segoe UI", 8)),
            "muted",
        )
        self.tags_hint_lbl.pack(side="right")
        self.tags = reg(
            scrolledtext.ScrolledText(
                pane_tags, height=3, wrap="word", font=("Segoe UI", 10),
                undo=True, relief="flat", bd=0, highlightthickness=1, padx=6, pady=4,
            ),
            "text",
        )
        self.tags.pack(fill="both", expand=True)
        self.tags.bind("<KeyRelease>", self.update_count)
        self.tags.bind("<<Paste>>", lambda e: self.root.after_idle(self.update_count))
        self.tags.bind("<FocusOut>", self._on_tags_focus_out)
        try:
            if os.path.exists(HASHTAGS_FILE):
                with open(HASHTAGS_FILE, "r", encoding="utf-8") as f:
                    saved = f.read().strip()
                if saved:
                    self.tags.insert("1.0", saved)
        except Exception:
            pass

        # 3) Konu Kartı
        pane_topic = make_card(self.editor_pane, padx=10, pady=7)
        topic_hdr = reg(tk.Frame(pane_topic), "card_plain")
        topic_hdr.pack(fill="x", pady=(0, 4))
        reg(tk.Label(topic_hdr, text="Konu (YZ Mesaj Üretimi)", font=("Segoe UI", 9, "bold")), "lbl").pack(side="left")
        reg(tk.Label(topic_hdr, text="Otomatik kaydedilir", font=("Segoe UI", 8)), "muted").pack(side="right")
        self.topic = reg(
            scrolledtext.ScrolledText(
                pane_topic, height=3, wrap="word", font=("Segoe UI", 10),
                undo=True, relief="flat", bd=0, highlightthickness=1, padx=6, pady=4,
            ),
            "text",
        )
        self.topic.pack(fill="both", expand=True)
        self.topic.bind("<KeyRelease>", lambda e: self._save_state())
        self.topic.bind("<<Paste>>", lambda e: self.root.after_idle(self._save_state))
        self.topic.bind("<FocusOut>", self._on_topic_focus_out)

        self.editor_pane.add(pane_msg, minsize=96, stretch="always")
        self.editor_pane.add(pane_tags, minsize=68, stretch="always")
        self.editor_pane.add(pane_topic, minsize=68, stretch="always")
        self.editor_pane.bind("<ButtonRelease-1>", lambda e: self.root.after_idle(self._save_state))

        # --- SAĞ SÜTUN (Tek bakışta tüm araçlar: YZ + Tek-Satır Bulut + İşlemler & Görsel + Hashtag İşaretleme)
        right_col = reg(tk.Frame(self.main_pane, padx=2), "bg")

        # Kart 1: YZ Mesaj Üretimi + Tek Satır Bulut API
        yzbox = make_card(right_col, padx=10, pady=6)
        yzbox.pack(fill="x", pady=(0, 5))
        yzhdr = reg(tk.Frame(yzbox), "card_plain")
        yzhdr.pack(fill="x", pady=(0, 5))
        reg(tk.Label(yzhdr, text="YZ Mesaj Üretimi", font=("Segoe UI", 9, "bold")), "lbl").pack(side="left")
        self.var_temp = tk.DoubleVar(value=1.0)
        trow = reg(tk.Frame(yzhdr), "card_plain")
        trow.pack(side="right")
        reg(tk.Label(trow, text="Çeşitlilik:", font=("Segoe UI", 8)), "muted").pack(side="left")
        self.temp_scale = reg(
            tk.Scale(
                trow, from_=0.3, to=1.3, resolution=0.1, orient="horizontal",
                variable=self.var_temp, showvalue=False, length=100,
                sliderlength=12, width=8, highlightthickness=0, bd=0,
                command=self._on_temp_change,
            ),
            "scale",
        )
        self.temp_scale.pack(side="left", padx=(4, 4))
        self.temp_val_lbl = reg(tk.Label(trow, text="1.0", font=("Segoe UI", 8, "bold"), padx=6, pady=1), "pill_lbl")
        self.temp_val_lbl.pack(side="left")

        yzbtns = reg(tk.Frame(yzbox), "card_plain")
        yzbtns.pack(fill="x")
        yzbtns.grid_columnconfigure(0, weight=1)
        yzbtns.grid_columnconfigure(1, weight=1)
        self.yz_btn = reg(
            tk.Button(
                yzbtns, text="✦ WebGPU Mesaj Üret", command=self.on_yz,
                relief="flat", bd=0, font=("Segoe UI", 9, "bold"), cursor="hand2", pady=4,
            ),
            "btn_emerald",
        )
        self.yz_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.cloud_btn = reg(
            tk.Button(
                yzbtns, text="⚡ Bulut Model Üret", command=self.on_cloud,
                relief="flat", bd=0, font=("Segoe UI", 9, "bold"), cursor="hand2", pady=4,
            ),
            "btn_violet",
        )
        self.cloud_btn.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self.yz_cancel_btn = tk.Button(
            yzbtns, text="✕ İptal", command=self.cancel_webgpu,
            relief="flat", bd=0, font=("Segoe UI", 8, "bold"),
            cursor="hand2", padx=8, pady=4,
        )

        cloud_grid = reg(tk.Frame(yzbox), "card_plain")
        cloud_grid.pack(fill="x", pady=(6, 0))
        cloud_grid.grid_columnconfigure(0, weight=5)
        cloud_grid.grid_columnconfigure(1, weight=4)
        cloud_grid.grid_columnconfigure(2, weight=3)
        reg(tk.Label(cloud_grid, text="Mesaj Base URL (OpenAI/OpenRouter)", font=("Segoe UI", 8)), "muted").grid(row=0, column=0, sticky="w", padx=(0, 5))
        reg(tk.Label(cloud_grid, text="Mesaj Model", font=("Segoe UI", 8)), "muted").grid(row=0, column=1, sticky="w", padx=(0, 5))
        reg(tk.Label(cloud_grid, text="Mesaj API Key", font=("Segoe UI", 8)), "muted").grid(row=0, column=2, sticky="w")
        self.cloud_url = reg(tk.Entry(cloud_grid, font=("Segoe UI", 9), relief="flat", bd=0, highlightthickness=1), "entry")
        self.cloud_url.grid(row=1, column=0, sticky="ew", padx=(0, 5), ipady=3)
        self.cloud_model = reg(tk.Entry(cloud_grid, font=("Segoe UI", 9), relief="flat", bd=0, highlightthickness=1), "entry")
        self.cloud_model.grid(row=1, column=1, sticky="ew", padx=(0, 5), ipady=3)
        self.cloud_key = reg(tk.Entry(cloud_grid, show="•", font=("Segoe UI", 9), relief="flat", bd=0, highlightthickness=1), "entry")
        self.cloud_key.grid(row=1, column=2, sticky="ew", ipady=3)
        for w in (self.cloud_url, self.cloud_key, self.cloud_model):
            w.bind("<KeyRelease>", lambda e: self._save_state())
            w.bind("<<Paste>>", lambda e: self.root.after_idle(self._save_state))
            w.bind("<FocusOut>", lambda e: self._save_state())

        # Kart 2: İşlemler & Görsel Ekleme
        self.ops_frame = make_card(right_col, padx=10, pady=6)
        self.ops_frame.pack(fill="x")
        opshdr = reg(tk.Frame(self.ops_frame), "card_plain")
        opshdr.pack(fill="x", pady=(0, 4))
        reg(tk.Label(opshdr, text="İşlemler & Medya", font=("Segoe UI", 9, "bold")), "lbl").pack(side="left")

        linkrow = reg(tk.Frame(self.ops_frame), "card_plain")
        linkrow.pack(fill="x")
        self.var_post = tk.BooleanVar(value=True)
        reg(
            tk.Checkbutton(
                linkrow, text="Yeni Gönderi", variable=self.var_post,
                command=self.update_count, font=("Segoe UI", 9, "bold"), cursor="hand2",
            ),
            "chk",
        ).pack(side="left")
        reg(tk.Label(linkrow, text="|", font=("Segoe UI", 8)), "muted").pack(side="left", padx=4)
        self.var_link = tk.BooleanVar(value=False)
        reg(
            tk.Checkbutton(
                linkrow, text="Link:", variable=self.var_link,
                command=self.toggle_link, font=("Segoe UI", 9), cursor="hand2",
            ),
            "chk",
        ).pack(side="left")
        self.link_entry = reg(tk.Entry(linkrow, font=("Segoe UI", 9), relief="flat", bd=0, highlightthickness=1), "entry")
        self.link_entry.pack(side="left", fill="x", expand=True, padx=(4, 0), ipady=3)
        self.link_entry.bind("<KeyRelease>", self.update_count)
        self.link_entry.bind("<<Paste>>", lambda e: self.root.after_idle(self.update_count))

        acts = reg(tk.Frame(self.ops_frame), "card_plain")
        acts.pack(fill="x", pady=(6, 0))
        self.var_reply = tk.BooleanVar(value=True)
        self.var_quote = tk.BooleanVar(value=False)
        self.var_like = tk.BooleanVar(value=False)
        self.var_repost = tk.BooleanVar(value=False)
        self.var_bookmark = tk.BooleanVar(value=False)
        chip_specs = (
            ("ck_reply", "Reply", self.var_reply),
            ("ck_quote", "Quote", self.var_quote),
            ("ck_like", "Like", self.var_like),
            ("ck_repost", "Repost", self.var_repost),
            ("ck_bookmark", "Bookmark", self.var_bookmark),
        )
        self._action_chips = []
        for idx, (attr, text, var) in enumerate(chip_specs):
            ck = tk.Checkbutton(
                acts, text=text, variable=var, indicatoron=False,
                command=self._on_chip_toggle, relief="flat", bd=0,
                highlightthickness=1, padx=9, pady=2,
                font=("Segoe UI", 8, "bold"), cursor="hand2",
            )
            ck.pack(side="left", padx=(0 if idx == 0 else 5, 0))
            setattr(self, attr, ck)
            self._action_chips.append((ck, var))

        reg(tk.Frame(self.ops_frame, height=1), "divider").pack(fill="x", pady=(7, 6))

        imgbox = reg(tk.Frame(self.ops_frame), "card_plain")
        imgbox.pack(fill="x")
        img_cloud_grid = reg(tk.Frame(imgbox), "card_plain")
        img_cloud_grid.pack(fill="x", pady=(0, 6))
        img_cloud_grid.grid_columnconfigure(0, weight=5)
        img_cloud_grid.grid_columnconfigure(1, weight=4)
        img_cloud_grid.grid_columnconfigure(2, weight=3)
        reg(tk.Label(img_cloud_grid, text="Resim Base URL", font=("Segoe UI", 8)), "muted").grid(row=0, column=0, sticky="w", padx=(0, 5))
        reg(tk.Label(img_cloud_grid, text="Resim Model", font=("Segoe UI", 8)), "muted").grid(row=0, column=1, sticky="w", padx=(0, 5))
        reg(tk.Label(img_cloud_grid, text="Resim API Key", font=("Segoe UI", 8)), "muted").grid(row=0, column=2, sticky="w")
        self.img_url = reg(tk.Entry(img_cloud_grid, font=("Segoe UI", 9), relief="flat", bd=0, highlightthickness=1), "entry")
        self.img_url.grid(row=1, column=0, sticky="ew", padx=(0, 5), ipady=3)
        self.img_model = reg(tk.Entry(img_cloud_grid, font=("Segoe UI", 9), relief="flat", bd=0, highlightthickness=1), "entry")
        self.img_model.grid(row=1, column=1, sticky="ew", padx=(0, 5), ipady=3)
        self.img_key = reg(tk.Entry(img_cloud_grid, show="•", font=("Segoe UI", 9), relief="flat", bd=0, highlightthickness=1), "entry")
        self.img_key.grid(row=1, column=2, sticky="ew", ipady=3)
        for w in (self.img_url, self.img_key, self.img_model):
            w.bind("<KeyRelease>", lambda e: self._save_state())
            w.bind("<<Paste>>", lambda e: self.root.after_idle(self._save_state))
            w.bind("<FocusOut>", lambda e: self._save_state())

        imgrow = reg(tk.Frame(imgbox), "card_plain")
        imgrow.pack(fill="x")
        self.var_img = tk.BooleanVar(value=False)
        reg(
            tk.Checkbutton(
                imgrow, text="Resim Ekle", variable=self.var_img,
                command=self.toggle_img, font=("Segoe UI", 9, "bold"), cursor="hand2",
            ),
            "chk",
        ).pack(side="left")
        self.img_pick_btn = reg(
            tk.Button(
                imgrow, text="Dosya Seç...", command=self.on_pick_image,
                relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 8, "bold"), cursor="hand2", padx=8, pady=2,
            ),
            "btn_sec",
        )
        self.img_pick_btn.pack(side="left", padx=(8, 4))
        self.img_ai_btn = reg(
            tk.Button(
                imgrow, text="✦ YZ Resim Üret", command=self.on_gen_image,
                relief="flat", bd=0, font=("Segoe UI", 8, "bold"), cursor="hand2", padx=9, pady=2,
            ),
            "btn_violet",
        )
        self.img_ai_btn.pack(side="left", padx=(0, 4))
        self.img_clear_btn = reg(
            tk.Button(
                imgrow, text="✕", width=3, command=self.on_clear_image,
                relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 8, "bold"), cursor="hand2", pady=2,
            ),
            "btn_sec",
        )
        self.img_clear_btn.pack(side="left")

        imgprev = reg(tk.Frame(imgbox), "card_plain")
        imgprev.pack(fill="x", pady=(6, 0))
        thumb_holder = reg(tk.Frame(imgprev, width=92, height=50, highlightthickness=1, bd=0), "thumb_box")
        thumb_holder.pack_propagate(False)
        thumb_holder.pack(side="left")
        self.img_thumb = reg(tk.Label(thumb_holder, text="Görsel yok", font=("Segoe UI", 8)), "thumb")
        self.img_thumb.pack(fill="both", expand=True)
        self.img_thumb.bind("<Button-1>", self.on_preview_large_image)
        self.img_info = reg(
            tk.Label(
                imgprev, text="Görsel seçili değil (Dosya Seç veya YZ Resim Üret)",
                anchor="w", justify="left", font=("Segoe UI", 8), wraplength=310,
            ),
            "muted",
        )
        self.img_info.pack(side="left", fill="x", expand=True, padx=(8, 0))

        # Kart 4: Otomatik Mesaj & Çoklu Mesaj (Hashtag İşaretleme altında sabit kalır)
        self.auto_frame = make_card(right_col, padx=10, pady=5)
        self.auto_frame.pack(side="bottom", fill="x", pady=(4, 0))
        auto_row = reg(tk.Frame(self.auto_frame), "card_plain")
        auto_row.pack(fill="x")
        self.var_auto = tk.BooleanVar(value=False)
        self.auto_chk = reg(
            tk.Checkbutton(
                auto_row, text="Otomatik Mesaj At", variable=self.var_auto,
                command=self.toggle_auto, font=("Segoe UI", 9, "bold"), cursor="hand2",
            ),
            "chk",
        )
        self.auto_chk.pack(side="left")
        reg(tk.Label(auto_row, text="Süre:", font=("Segoe UI", 8)), "muted").pack(side="left", padx=(5, 2))
        self.var_auto_min = tk.StringVar(value="10")
        self.auto_min_spin = reg(
            tk.Spinbox(
                auto_row, from_=1, to=1440, increment=1, textvariable=self.var_auto_min,
                width=4, font=("Segoe UI", 9, "bold"), justify="center",
                relief="flat", bd=0, highlightthickness=1,
                command=self._on_auto_min_change,
            ),
            "spin",
        )
        self.auto_min_spin.pack(side="left", ipady=1)
        self.auto_min_spin.bind("<KeyRelease>", self._on_auto_min_change)
        self.auto_min_spin.bind("<FocusOut>", self._on_auto_min_change)
        reg(tk.Label(auto_row, text="dk", font=("Segoe UI", 8)), "muted").pack(side="left", padx=(2, 0))
        self.var_auto_cloud = tk.BooleanVar(value=False)
        self._last_gen_engine = "WebGPU"
        self.auto_cloud_chk = reg(
            tk.Checkbutton(
                auto_row, text="Bulut Model", variable=self.var_auto_cloud,
                command=self._on_auto_cloud_toggle, font=("Segoe UI", 8, "bold"), cursor="hand2",
            ),
            "chk",
        )
        self.auto_cloud_chk.pack(side="left", padx=(6, 0))
        self.auto_info_lbl = reg(
            tk.Label(auto_row, text="Kapalı • 0/10", font=("Segoe UI", 8, "bold"), padx=6, pady=1),
            "pill_muted",
        )
        self.auto_info_lbl.pack(side="right")

        batch_row = reg(tk.Frame(self.auto_frame), "card_plain")
        batch_row.pack(fill="x", pady=(3, 0))
        self.var_batch = tk.BooleanVar(value=False)
        self.batch_chk = reg(
            tk.Checkbutton(
                batch_row, text="Çoklu Mesaj At", variable=self.var_batch,
                command=self.toggle_batch, font=("Segoe UI", 9, "bold"), cursor="hand2",
            ),
            "chk",
        )
        self.batch_chk.pack(side="left")
        reg(tk.Label(batch_row, text="Adet:", font=("Segoe UI", 8)), "muted").pack(side="left", padx=(10, 3))
        self.var_batch_count = tk.StringVar(value="3")
        vcmd_batch = (root.register(self._validate_batch_input), "%P")
        self.batch_count_spin = reg(
            tk.Spinbox(
                batch_row, from_=1, to=5, increment=1, textvariable=self.var_batch_count,
                width=3, font=("Segoe UI", 9, "bold"), justify="center",
                relief="flat", bd=0, highlightthickness=1,
                validate="key", validatecommand=vcmd_batch,
                command=self._on_batch_count_change,
            ),
            "spin",
        )
        self.batch_count_spin.pack(side="left", ipady=1)
        self.batch_count_spin.bind("<KeyRelease>", self._on_batch_count_change)
        self.batch_count_spin.bind("<FocusOut>", self._on_batch_count_change)
        reg(tk.Label(batch_row, text="(en fazla 5)", font=("Segoe UI", 8)), "muted").pack(side="left", padx=(4, 0))
        self.batch_info_lbl = reg(
            tk.Label(batch_row, text="Hazır", font=("Segoe UI", 8, "bold"), padx=6, pady=1),
            "pill_muted",
        )
        self.batch_info_lbl.pack(side="right")
        self.batch_stop_btn = tk.Button(
            batch_row, text="Durdur", command=self.cancel_batch,
            relief="flat", bd=0, font=("Segoe UI", 8, "bold"),
            cursor="hand2", padx=7, pady=1,
        )

        # Kart 3: Hashtag İşaretleme (en az 30 mesaj)
        self.ht_frame = make_card(right_col, padx=10, pady=5)
        self.ht_frame.pack(fill="both", expand=True, pady=(5, 0))
        ht_hdr = reg(tk.Frame(self.ht_frame), "card_plain")
        ht_hdr.pack(fill="x", pady=(0, 3))
        reg(tk.Label(ht_hdr, text="Hashtag İşaretleme", font=("Segoe UI", 9, "bold")), "lbl").pack(side="left")
        reg(tk.Label(ht_hdr, text="'#' kelimeler • en az 30 mesaj", font=("Segoe UI", 8)), "muted").pack(side="right")

        self.ht_canvas = reg(tk.Canvas(self.ht_frame, height=40, highlightthickness=0, bd=0), "ht_canvas")
        ht_sb = tk.Scrollbar(self.ht_frame, orient="vertical", command=self.ht_canvas.yview)
        self.ht_rows_frame = reg(tk.Frame(self.ht_canvas), "card_plain")
        self.ht_rows_frame.grid_columnconfigure(0, weight=1)
        self._ht_win_id = self.ht_canvas.create_window((0, 0), window=self.ht_rows_frame, anchor="nw")
        self.ht_canvas.configure(yscrollcommand=ht_sb.set)
        ht_sb.pack(side="right", fill="y")
        self.ht_canvas.pack(side="left", fill="both", expand=True)
        self.ht_rows_frame.bind(
            "<Configure>",
            lambda e: self.ht_canvas.configure(scrollregion=self.ht_canvas.bbox("all")),
        )
        self.ht_canvas.bind("<Configure>", self._on_ht_canvas_configure)
        self.ht_canvas.bind("<MouseWheel>", self._on_ht_mousewheel)
        self.ht_rows_frame.bind("<MouseWheel>", self._on_ht_mousewheel)

        self.main_pane.add(self.editor_pane, minsize=340, stretch="always")
        self.main_pane.add(right_col, minsize=465, stretch="never")

        self.toggle_link()
        self.toggle_img()
        self._load_state()
        self._refresh_stt_devices(initial=True)
        self.apply_theme(self.theme)
        self._attach_context_menu(self.tags, on_change=self.update_count)
        self._attach_context_menu(self.topic, on_change=self._save_state)
        self._attach_context_menu(self.link_entry, on_change=self.update_count)
        self._attach_context_menu(self.cloud_url, on_change=self._save_state)
        self._attach_context_menu(self.cloud_model, on_change=self._save_state)
        self._attach_context_menu(self.cloud_key, on_change=self._save_state)
        self._attach_context_menu(self.img_url, on_change=self._save_state)
        self._attach_context_menu(self.img_model, on_change=self._save_state)
        self._attach_context_menu(self.img_key, on_change=self._save_state)
        self._attach_context_menu(self.auto_min_spin, on_change=self._on_auto_min_change)
        self._attach_context_menu(self.batch_count_spin, on_change=self._on_batch_count_change)
        self._refresh_hashtag_rows()
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.text.focus_set()

        self._closing = False
        self._poll_after_id = None
        self.update_count()
        self._poll_after_id = self.root.after(150, self.poll_queue)
        threading.Thread(target=self.startup_connect, daemon=True).start()
        _stats_sync.reopen_and_flush()

    # --- arayüz yardımcıları

    def toggle_theme(self):
        new_theme = "dark" if self.theme == "light" else "light"
        self.apply_theme(new_theme)
        self._save_state()

    def _sync_conn_pill(self):
        t = _THEMES[self.theme]
        specs = {
            "ready": ("● Chrome Bağlı", t["ok_bg"], t["ok_fg"]),
            "login": ("● X Girişi Gerekli", t["danger_bg"], t["danger"]),
            "connecting": ("● Bağlanıyor...", t["warn_bg"], t["warn_fg"]),
        }
        txt, bg, fg = specs.get(self._conn_state, specs["connecting"])
        self.conn_pill.config(text=txt, bg=bg, fg=fg)

    def _update_char_ring(self, n):
        t = _THEMES[self.theme]
        over = n > LIMIT
        ratio = min(1.0, max(0.0, n / float(LIMIT)))
        extent = -max(1, round(359 * ratio)) if ratio > 0 else 0
        self._char_ring.config(bg=t["card"])
        self._char_ring.itemconfig(self._ring_bg_id, outline=t["ring_track"])
        self._char_ring.itemconfig(
            self._ring_arc_id,
            outline=(t["danger"] if over else t["primary"]),
            extent=extent,
        )

    def _on_chip_toggle(self):
        self._sync_action_chips()
        self.update_count()

    def _sync_action_chips(self):
        t = _THEMES[self.theme]
        enabled = bool(self.var_link.get())
        for ck, var in getattr(self, "_action_chips", ()):
            on = bool(var.get())
            if not enabled:
                ck.config(
                    bg=t["pill"], fg=t["muted"], selectcolor=t["pill"],
                    highlightbackground=t["card_border"], disabledforeground=t["muted"],
                    activebackground=t["pill"], activeforeground=t["muted"],
                )
            elif on:
                ck.config(
                    bg=t["primary"], fg="white", selectcolor=t["primary"],
                    highlightbackground=t["primary"],
                    activebackground=t["primary_hover"], activeforeground="white",
                )
            else:
                ck.config(
                    bg=t["sub"], fg=t["fg"], selectcolor=t["sub"],
                    highlightbackground=t["input_border"],
                    activebackground=t["pill"], activeforeground=t["fg"],
                )

    def _apply_hashtag_rows_theme(self):
        t = _THEMES[self.theme]
        for child in self.ht_rows_frame.winfo_children():
            cls = child.winfo_class()
            if cls == "Label":
                txt = str(child.cget("text") or "")
                child.config(bg=t["card"], fg=(t["link_x"] if txt.startswith("#") else t["muted"]))
            elif cls == "Checkbutton":
                child.config(
                    bg=t["card"], fg=t["fg"], activebackground=t["card"],
                    activeforeground=t["fg"], selectcolor=t["chk_select"],
                )
            elif cls == "Button":
                child.config(
                    bg=t["teal"], fg="white", activebackground=t["teal_hover"],
                    activeforeground="white",
                )

    def apply_theme(self, theme="light"):
        self.theme = "dark" if theme == "dark" else "light"
        t = _THEMES[self.theme]
        self.root.configure(bg=t["bg"])
        for w, role in self._t_items:
            try:
                if role == "bg":
                    w.config(bg=t["bg"])
                elif role == "sash":
                    w.config(bg=t["sash"])
                elif role == "card":
                    w.config(bg=t["card"], highlightbackground=t["card_border"])
                elif role == "card_plain":
                    w.config(bg=t["card"])
                elif role == "pill":
                    w.config(bg=t["pill"], highlightbackground=t["card_border"])
                elif role == "pill_lbl":
                    w.config(bg=t["pill"], fg=t["fg"])
                elif role == "pill_muted":
                    w.config(bg=t["pill"], fg=t["muted"])
                elif role == "badge_primary":
                    w.config(bg=t["primary"], fg="white")
                elif role == "lbl":
                    w.config(bg=t["card"], fg=t["fg"])
                elif role == "muted":
                    w.config(bg=t["card"], fg=t["muted"])
                elif role == "divider":
                    w.config(bg=t["card_border"])
                elif role == "ht_canvas":
                    w.config(bg=t["card"])
                elif role == "thumb_box":
                    w.config(bg=t["sub"], highlightbackground=t["input_border"])
                elif role == "thumb":
                    w.config(bg=t["sub"], fg=t["muted"])
                elif role == "entry":
                    w.config(
                        bg=t["sub"], fg=t["fg"], insertbackground=t["fg"],
                        disabledbackground=t["pill"], disabledforeground=t["muted"],
                        highlightbackground=t["input_border"], highlightcolor=t["primary"],
                    )
                elif role == "spin":
                    w.config(
                        bg=t["sub"], fg=t["fg"], insertbackground=t["fg"],
                        buttonbackground=t["btn_sec_bg"],
                        disabledbackground=t["pill"], disabledforeground=t["muted"],
                        highlightbackground=t["input_border"], highlightcolor=t["primary"],
                    )
                elif role == "text":
                    w.config(
                        bg=t["sub"], fg=t["fg"], insertbackground=t["fg"],
                        selectbackground=t["sel_bg"], selectforeground=t["sel_fg"],
                        highlightbackground=t["input_border"], highlightcolor=t["primary"],
                    )
                    if hasattr(w, "frame"):
                        w.frame.config(bg=t["card"])
                    w.tag_configure("over", background=t["over_bg"], foreground=t["over_fg"])
                    w.tag_configure("sel", background=t["sel_bg"], foreground=t["sel_fg"])
                    w.tag_raise("sel")
                elif role == "chk":
                    w.config(
                        bg=t["card"], fg=t["fg"], activebackground=t["card"],
                        activeforeground=t["fg"], selectcolor=t["chk_select"],
                    )
                elif role == "chk_pill":
                    w.config(
                        bg=t["pill"], fg=t["fg"], activebackground=t["pill"],
                        activeforeground=t["fg"], selectcolor=t["chk_select"],
                        highlightbackground=t["card_border"],
                    )
                elif role == "btn_sec":
                    w.config(
                        bg=t["btn_sec_bg"], fg=t["btn_sec_fg"],
                        activebackground=t["btn_sec_hover"], activeforeground=t["btn_sec_fg"],
                        highlightbackground=t["card_border"],
                    )
                elif role == "btn_primary":
                    w.config(
                        bg=t["primary"], fg="white",
                        activebackground=t["primary_hover"], activeforeground="white",
                    )
                elif role == "btn_emerald":
                    w.config(
                        bg=t["emerald"], fg="white",
                        activebackground=t["emerald_hover"], activeforeground="white",
                    )
                elif role == "btn_violet":
                    w.config(
                        bg=t["violet"], fg="white",
                        activebackground=t["violet_hover"], activeforeground="white",
                    )
                elif role == "scale":
                    w.config(
                        bg=t["card"], fg=t["fg"], troughcolor=t["pill"],
                        activebackground=t["primary"],
                    )
                elif role == "opt":
                    w.config(
                        bg=t["card"], fg=t["fg"],
                        activebackground=t["btn_sec_hover"], activeforeground=t["fg"],
                        highlightbackground=t["input_border"],
                    )
                    w["menu"].config(
                        bg=t["card"], fg=t["fg"],
                        activebackground=t["primary"], activeforeground="white",
                    )
                elif role == "link_x":
                    w.config(bg=t["card"], fg=t["link_x"])
                elif role == "link_yt":
                    w.config(bg=t["card"], fg=t["link_yt"])
            except Exception:
                pass
        self.theme_btn.config(text=("☀️ Açık" if self.theme == "dark" else "🌙 Koyu"))
        self.mic_meter.config(bg=t["meter_track"], highlightbackground=t["input_border"])
        self._sync_conn_pill()
        self._sync_action_chips()
        self._sync_fmt_buttons()
        self._update_mic_ui()
        self._update_mic_meter(*self._last_meter)
        self._update_char_ring(self._char_count)
        self._apply_hashtag_rows_theme()
        self._sync_auto_ui()
        self._sync_batch_ui()
        self._style_emoji_picker()
        over = self._char_count > LIMIT
        self.counter.config(
            fg=(t["danger"] if over else t["muted"]),
            bg=(t["danger_bg"] if over else t["pill"]),
        )
        self.set_status(self.status.cget("text"), error=self._status_err)

    _FMT_TAGS = ("fmt_bold", "fmt_italic", "fmt_bi")

    def _sync_fmt_buttons(self):
        if not hasattr(self, "bold_btn") or not hasattr(self, "italic_btn"):
            return
        t = _THEMES[self.theme]
        for btn, active in ((self.bold_btn, self._fmt_bold), (self.italic_btn, self._fmt_italic)):
            if active:
                btn.config(
                    bg=t["primary"], fg="white",
                    activebackground=t["primary_hover"], activeforeground="white",
                    highlightbackground=t["primary"],
                )
            else:
                btn.config(
                    bg=t["btn_sec_bg"], fg=t["btn_sec_fg"],
                    activebackground=t["btn_sec_hover"], activeforeground=t["btn_sec_fg"],
                    highlightbackground=t["card_border"],
                )

    @staticmethod
    def _tags_to_style(tags):
        ts = set(tags or ())
        if "fmt_bi" in ts:
            return True, True
        return ("fmt_bold" in ts), ("fmt_italic" in ts)

    def _apply_span_format(self, start, end, bold, italic):
        if self.text.compare(start, ">=", end):
            return
        for tag in self._FMT_TAGS:
            self.text.tag_remove(tag, start, end)
        if bold and italic:
            self.text.tag_add("fmt_bi", start, end)
        elif bold:
            self.text.tag_add("fmt_bold", start, end)
        elif italic:
            self.text.tag_add("fmt_italic", start, end)
        self.text.tag_raise("over")
        self.text.tag_raise("sel")

    def _toggle_fmt(self, attr):
        ranges = self.text.tag_ranges("sel")
        if ranges:
            sel_start = self.text.index(ranges[0])
            sel_end = self.text.index(ranges[1])
            chars = []
            cur = sel_start
            while self.text.compare(cur, "<", sel_end):
                b, it = self._tags_to_style(self.text.tag_names(cur))
                nxt = self.text.index(f"{cur}+1c")
                chars.append((cur, nxt, b, it))
                cur = nxt
            if chars:
                all_has = all((b if attr == "bold" else it) for _, _, b, it in chars)
                new_val = not all_has
                run_start = chars[0][0]
                run_b = new_val if attr == "bold" else chars[0][2]
                run_it = new_val if attr == "italic" else chars[0][3]
                prev_end = chars[0][1]
                for c_start, c_end, b, it in chars[1:]:
                    nb = new_val if attr == "bold" else b
                    ni = new_val if attr == "italic" else it
                    if (nb, ni) == (run_b, run_it):
                        prev_end = c_end
                    else:
                        self._apply_span_format(run_start, prev_end, run_b, run_it)
                        run_start, prev_end, run_b, run_it = c_start, c_end, nb, ni
                self._apply_span_format(run_start, prev_end, run_b, run_it)
                if attr == "bold":
                    self._fmt_bold = new_val
                    self._fmt_italic = all(it for _, _, _, it in chars)
                else:
                    self._fmt_italic = new_val
                    self._fmt_bold = all(b for _, _, b, _ in chars)
                self._sync_fmt_buttons()
                self.update_count()
                self.text.focus_set()
                return
        if attr == "bold":
            self._fmt_bold = not self._fmt_bold
        else:
            self._fmt_italic = not self._fmt_italic
        self._sync_fmt_buttons()
        self.text.focus_set()

    def toggle_bold(self, event=None):
        self._toggle_fmt("bold")
        return "break"

    def toggle_italic(self, event=None):
        self._toggle_fmt("italic")
        return "break"

    def clear_formatting(self):
        ranges = self.text.tag_ranges("sel")
        if ranges:
            self._apply_span_format(ranges[0], ranges[1], False, False)
        else:
            self._apply_span_format("1.0", "end-1c", False, False)
        self._fmt_bold = False
        self._fmt_italic = False
        self._sync_fmt_buttons()
        self.update_count()
        self.text.focus_set()
        self.set_status("Yazı biçimlendirmesi temizlendi.")

    def insert_emoji(self, emoji_ch):
        if not emoji_ch or str(self.text.cget("state")) != "normal":
            return
        try:
            if self.text.tag_ranges("sel"):
                anchor = self.text.index("sel.first")
                self.text.delete("sel.first", "sel.last")
            else:
                anchor = self.text.index("insert")
            self.text.insert(anchor, emoji_ch)
            end_idx = self.text.index(f"{anchor}+{len(emoji_ch)}c")
            if self._fmt_bold or self._fmt_italic:
                self._apply_span_format(anchor, end_idx, self._fmt_bold, self._fmt_italic)
            self.text.mark_set("insert", end_idx)
            self.text.see(end_idx)
            self._recent_emojis = [emoji_ch] + [e for e in self._recent_emojis if e != emoji_ch]
            self._recent_emojis = self._recent_emojis[:12]
            if self._emoji_win is not None and self._emoji_win.winfo_exists():
                self._render_emoji_recent()
            self.update_count()
            self._save_state()
            self.text.focus_set()
        except Exception:
            pass

    def toggle_emoji_picker(self):
        if self._emoji_win is not None:
            try:
                if self._emoji_win.winfo_exists():
                    self._close_emoji_picker()
                    return
            except Exception:
                pass
        self.open_emoji_picker()

    def _close_emoji_picker(self):
        win = getattr(self, "_emoji_win", None)
        self._emoji_win = None
        self._emoji_refs = {}
        if win is not None:
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

    def open_emoji_picker(self):
        if self._emoji_win is not None:
            try:
                if self._emoji_win.winfo_exists():
                    if str(self.root.state()) != "withdrawn":
                        self._emoji_win.deiconify()
                        self._emoji_win.lift()
                    return
            except Exception:
                pass
            self._emoji_win = None

        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("Emoji Ekle")
        try:
            win.transient(self.root)
            win.attributes("-toolwindow", True)
        except Exception:
            pass
        win.resizable(False, False)
        win.protocol("WM_DELETE_WINDOW", self._close_emoji_picker)
        win.bind("<Escape>", lambda e: self._close_emoji_picker())

        self._emoji_win = win
        self._emoji_search_var = tk.StringVar(value="")

        outer = tk.Frame(win, highlightthickness=1, bd=0, padx=8, pady=7)
        outer.pack(fill="both", expand=True)

        # Üst arama + kapatma satırı
        top_row = tk.Frame(outer)
        top_row.pack(fill="x", pady=(0, 5))
        search_lbl = tk.Label(top_row, text="Ara:", font=("Segoe UI", 8))
        search_lbl.pack(side="left", padx=(0, 4))
        search_entry = tk.Entry(top_row, textvariable=self._emoji_search_var, font=("Segoe UI", 9), relief="flat", bd=0, highlightthickness=1)
        search_entry.pack(side="left", fill="x", expand=True, ipady=2)
        search_entry.bind("<KeyRelease>", lambda e: self._render_emoji_grid())
        close_btn = tk.Button(
            top_row, text="✕", command=self._close_emoji_picker,
            relief="flat", bd=0, font=("Segoe UI", 8, "bold"), cursor="hand2", padx=6, pady=1,
        )
        close_btn.pack(side="right", padx=(6, 0))

        # Son kullanılanlar şeridi
        rec_row = tk.Frame(outer)
        rec_row.pack(fill="x", pady=(0, 5))
        rec_lbl = tk.Label(rec_row, text="Son:", font=("Segoe UI", 8))
        rec_lbl.pack(side="left", padx=(0, 4))
        rec_btns_frame = tk.Frame(rec_row)
        rec_btns_frame.pack(side="left", fill="x", expand=True)

        # Kategori şeridi
        cat_row = tk.Frame(outer)
        cat_row.pack(fill="x", pady=(0, 5))
        cat_btns = {}
        for cname in ("Tümü",) + tuple(cat for cat, _ in _EMOJI_CATALOG):
            cb = tk.Button(
                cat_row, text=cname,
                command=lambda c=cname: self._set_emoji_category(c),
                relief="flat", bd=0, highlightthickness=1, font=("Segoe UI", 8, "bold"),
                cursor="hand2", padx=6, pady=1,
            )
            cb.pack(side="left", padx=(0, 3))
            cat_btns[cname] = cb

        # Kaydırılabilir emoji ızgarası
        grid_wrap = tk.Frame(outer)
        grid_wrap.pack(fill="both", expand=True)
        canvas = tk.Canvas(grid_wrap, height=190, highlightthickness=1, bd=0)
        sb = tk.Scrollbar(grid_wrap, orient="vertical", command=canvas.yview)
        grid_frame = tk.Frame(canvas)
        win_id = canvas.create_window((0, 0), window=grid_frame, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        def _on_wheel(e=None):
            try:
                if grid_frame.winfo_height() <= canvas.winfo_height():
                    return
                d = getattr(e, "delta", 0)
                if d:
                    canvas.yview_scroll(int(-d / 120) or (-1 if d > 0 else 1), "units")
            except Exception:
                pass

        grid_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))
        canvas.bind("<MouseWheel>", _on_wheel)
        grid_frame.bind("<MouseWheel>", _on_wheel)

        self._emoji_refs = {
            "outer": outer,
            "frames": (top_row, rec_row, rec_btns_frame, cat_row, grid_wrap, grid_frame),
            "labels": (search_lbl, rec_lbl),
            "search": search_entry,
            "close": close_btn,
            "rec_frame": rec_btns_frame,
            "cat_btns": cat_btns,
            "canvas": canvas,
            "grid_frame": grid_frame,
            "wheel": _on_wheel,
        }

        self._render_emoji_recent()
        self._render_emoji_grid()
        self._style_emoji_picker()

        # Pencereyi Emoji butonunun hemen altında ve ekran sınırları içinde konumlandır
        try:
            self.emoji_btn.update_idletasks()
            pw, ph = 372, 315
            bx = self.emoji_btn.winfo_rootx()
            by = self.emoji_btn.winfo_rooty() + self.emoji_btn.winfo_height() + 4
            sw = win.winfo_screenwidth()
            sh = win.winfo_screenheight()
            x = max(8, min(bx - pw // 2, sw - pw - 8))
            y = by if (by + ph <= sh - 24) else max(8, self.emoji_btn.winfo_rooty() - ph - 4)
            win.geometry(f"{pw}x{ph}+{x}+{y}")
        except Exception:
            pass

        if str(self.root.state()) != "withdrawn":
            win.deiconify()
            search_entry.focus_set()

    def _set_emoji_category(self, category):
        self._emoji_cat = category
        self._render_emoji_grid()
        self._style_emoji_picker()

    def _render_emoji_recent(self):
        refs = self._emoji_refs
        rf = refs.get("rec_frame")
        if not rf:
            return
        for c in rf.winfo_children():
            c.destroy()
        t = _THEMES[self.theme]
        for ch in self._recent_emojis[:9]:
            b = tk.Button(
                rf, text=ch, command=lambda e_ch=ch: self.insert_emoji(e_ch),
                font=("Segoe UI Emoji", 11), relief="flat", bd=0,
                bg=t["card"], fg=t["fg"], activebackground=t["btn_sec_hover"], activeforeground=t["fg"],
                cursor="hand2", padx=3, pady=0,
            )
            b.pack(side="left", padx=1)

    def _render_emoji_grid(self):
        refs = self._emoji_refs
        gf = refs.get("grid_frame")
        if not gf:
            return
        for c in gf.winfo_children():
            c.destroy()
        q = (self._emoji_search_var.get() if hasattr(self, "_emoji_search_var") else "").strip().lower()
        items = []
        seen = set()
        for cname, pairs in _EMOJI_CATALOG:
            if not q and self._emoji_cat != "Tümü" and cname != self._emoji_cat:
                continue
            for ch, kw in pairs:
                if ch in seen:
                    continue
                if q and (q not in kw.lower()) and (q not in cname.lower()) and (q not in ch):
                    continue
                seen.add(ch)
                items.append((ch, kw))

        t = _THEMES[self.theme]
        wheel_fn = refs.get("wheel")
        if not items:
            tk.Label(
                gf, text="Eşleşen emoji bulunamadı.", font=("Segoe UI", 9),
                bg=t["sub"], fg=t["muted"], padx=8, pady=16,
            ).grid(row=0, column=0, sticky="w")
            return

        cols = 8
        for c in range(cols):
            gf.grid_columnconfigure(c, weight=1)
        for idx, (ch, _kw) in enumerate(items):
            r, col = divmod(idx, cols)
            btn = tk.Button(
                gf, text=ch, command=lambda e_ch=ch: self.insert_emoji(e_ch),
                font=("Segoe UI Emoji", 13), relief="flat", bd=0,
                bg=t["sub"], fg=t["fg"], activebackground=t["btn_sec_hover"], activeforeground=t["fg"],
                cursor="hand2", padx=4, pady=2,
            )
            btn.grid(row=r, column=col, sticky="nsew", padx=2, pady=2)
            if wheel_fn:
                btn.bind("<MouseWheel>", wheel_fn)
        try:
            refs["canvas"].yview_moveto(0.0)
        except Exception:
            pass

    def _style_emoji_picker(self):
        win = getattr(self, "_emoji_win", None)
        if win is None:
            return
        try:
            if not win.winfo_exists():
                return
        except Exception:
            return
        t = _THEMES[self.theme]
        refs = self._emoji_refs
        win.config(bg=t["card"])
        if "outer" in refs:
            refs["outer"].config(bg=t["card"], highlightbackground=t["card_border"])
        for fr in refs.get("frames", ()):
            bg = t["sub"] if fr is refs.get("grid_frame") else t["card"]
            fr.config(bg=bg)
        for lbl in refs.get("labels", ()):
            lbl.config(bg=t["card"], fg=t["muted"])
        if "search" in refs:
            refs["search"].config(
                bg=t["sub"], fg=t["fg"], insertbackground=t["fg"],
                highlightbackground=t["input_border"], highlightcolor=t["primary"],
            )
        if "close" in refs:
            refs["close"].config(
                bg=t["btn_sec_bg"], fg=t["btn_sec_fg"],
                activebackground=t["btn_sec_hover"], activeforeground=t["btn_sec_fg"],
            )
        if "canvas" in refs:
            refs["canvas"].config(bg=t["sub"], highlightbackground=t["input_border"])
        for cname, cb in refs.get("cat_btns", {}).items():
            active = (cname == self._emoji_cat)
            cb.config(
                bg=(t["primary"] if active else t["btn_sec_bg"]),
                fg=("white" if active else t["btn_sec_fg"]),
                activebackground=(t["primary_hover"] if active else t["btn_sec_hover"]),
                activeforeground=("white" if active else t["btn_sec_fg"]),
                highlightbackground=(t["primary"] if active else t["card_border"]),
            )
        if "rec_frame" in refs:
            for b in refs["rec_frame"].winfo_children():
                b.config(bg=t["card"], fg=t["fg"], activebackground=t["btn_sec_hover"], activeforeground=t["fg"])
        if "grid_frame" in refs:
            for b in refs["grid_frame"].winfo_children():
                if b.winfo_class() == "Button":
                    b.config(bg=t["sub"], fg=t["fg"], activebackground=t["btn_sec_hover"], activeforeground=t["fg"])
                else:
                    b.config(bg=t["sub"], fg=t["muted"])

    def _sync_cursor_format(self, event=None):
        try:
            if self.text.compare("1.0", "==", "end-1c"):
                return
            ranges = self.text.tag_ranges("sel")
            if ranges:
                cur = self.text.index(ranges[0])
                end = self.text.index(ranges[1])
                all_b, all_it = True, True
                while self.text.compare(cur, "<", end):
                    b, it = self._tags_to_style(self.text.tag_names(cur))
                    all_b = all_b and b
                    all_it = all_it and it
                    if not all_b and not all_it:
                        break
                    cur = self.text.index(f"{cur}+1c")
                self._fmt_bold, self._fmt_italic = all_b, all_it
            else:
                if self.text.compare("insert", ">", "1.0"):
                    sample = self.text.index("insert-1c")
                else:
                    sample = "1.0"
                self._fmt_bold, self._fmt_italic = self._tags_to_style(self.text.tag_names(sample))
            self._sync_fmt_buttons()
        except Exception:
            pass

    def _flush_typing_format(self):
        anchor = getattr(self, "_typing_anchor", None)
        if anchor is None:
            return
        self._typing_anchor = None
        try:
            cur = self.text.index("insert")
            b, it = getattr(self, "_typing_style", (self._fmt_bold, self._fmt_italic))
            if self.text.compare(anchor, "<", cur):
                self._apply_span_format(anchor, cur, b, it)
        except Exception:
            pass

    def _on_text_key_press(self, event=None):
        self._flush_typing_format()
        if event is None:
            return
        ks = getattr(event, "keysym", "") or ""
        if ks in (
            "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
            "Caps_Lock", "Escape", "Tab", "ISO_Left_Tab", "BackSpace", "Delete",
            "Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next",
        ):
            return
        state = getattr(event, "state", 0) or 0
        # Salt Ctrl kısayollarını (AltGr hariç) biçim yazma çapası olarak işaretleme
        if (state & 0x4) and not (state & 0x20000):
            return
        ch = getattr(event, "char", "") or ""
        if ch and (ch >= " " or ks == "Return"):
            ranges = self.text.tag_ranges("sel")
            anchor = self.text.index(ranges[0]) if ranges else self.text.index("insert")
            self._typing_anchor = anchor
            self._typing_style = (self._fmt_bold, self._fmt_italic)

    def _on_text_key_release(self, event=None):
        ks = getattr(event, "keysym", "") if event is not None else ""
        if getattr(self, "_typing_anchor", None) is not None:
            self._flush_typing_format()
        elif ks in ("Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next", "BackSpace", "Delete"):
            self._sync_cursor_format()
        self.update_count()

    def _text_select_all(self, widget):
        try:
            if isinstance(widget, tk.Text):
                widget.tag_add("sel", "1.0", "end-1c")
                widget.mark_set("insert", "end-1c")
                widget.see("insert")
                if widget is getattr(self, "text", None):
                    widget.tag_raise("sel")
                    self._sync_cursor_format()
            else:
                widget.selection_range(0, "end")
                widget.icursor("end")
        except Exception:
            pass
        return "break"

    def _attach_context_menu(self, widget, allow_format=False, on_change=None):
        is_text = isinstance(widget, tk.Text)
        menu = tk.Menu(widget, tearoff=0)

        def _is_secret():
            if is_text:
                return False
            try:
                return bool(widget.cget("show"))
            except Exception:
                return False

        def _is_editable():
            try:
                return str(widget.cget("state")) == "normal"
            except Exception:
                return False

        def _get_sel():
            try:
                if is_text:
                    if widget.tag_ranges("sel"):
                        return widget.get("sel.first", "sel.last"), True
                elif widget.selection_present():
                    s = widget.index("sel.first")
                    e = widget.index("sel.last")
                    return widget.get()[s:e], True
            except Exception:
                pass
            return "", False

        def _ctx_copy():
            if _is_secret():
                return
            txt, has_sel = _get_sel()
            if has_sel and txt:
                widget.clipboard_clear()
                widget.clipboard_append(txt)
                widget.update_idletasks()

        def _ctx_cut():
            if _is_secret() or not _is_editable():
                return
            txt, has_sel = _get_sel()
            if not has_sel:
                return
            widget.clipboard_clear()
            widget.clipboard_append(txt)
            widget.update_idletasks()
            if is_text:
                widget.delete("sel.first", "sel.last")
            else:
                widget.delete(widget.index("sel.first"), widget.index("sel.last"))
            if on_change:
                on_change()

        def _ctx_paste():
            if not _is_editable():
                return
            try:
                clip = widget.clipboard_get()
            except Exception:
                return
            if not clip:
                return
            if is_text:
                bold, italic = (self._fmt_bold, self._fmt_italic) if widget is getattr(self, "text", None) else (False, False)
                if widget.tag_ranges("sel"):
                    anchor = widget.index("sel.first")
                    widget.delete("sel.first", "sel.last")
                else:
                    anchor = widget.index("insert")
                widget.insert(anchor, clip)
                end_idx = widget.index(f"{anchor}+{len(clip)}c")
                if widget is getattr(self, "text", None) and (bold or italic):
                    self._apply_span_format(anchor, end_idx, bold, italic)
                widget.mark_set("insert", end_idx)
                widget.see(end_idx)
            else:
                clip_s = clip.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
                if widget.selection_present():
                    anchor = widget.index("sel.first")
                    widget.delete(anchor, widget.index("sel.last"))
                else:
                    anchor = widget.index("insert")
                widget.insert(anchor, clip_s)
                widget.icursor(anchor + len(clip_s))
            if on_change:
                on_change()

        def _ctx_undo():
            if not is_text or not _is_editable():
                return
            try:
                widget.edit_undo()
            except Exception:
                pass
            if on_change:
                on_change()

        menu.add_command(label="Kes", accelerator="Ctrl+X", command=_ctx_cut)
        menu.add_command(label="Kopyala", accelerator="Ctrl+C", command=_ctx_copy)
        menu.add_command(label="Yapıştır", accelerator="Ctrl+V", command=_ctx_paste)
        menu.add_command(label="Tümünü Seç", accelerator="Ctrl+A", command=lambda: self._text_select_all(widget))
        if is_text:
            menu.add_separator()
            menu.add_command(label="Geri Al", accelerator="Ctrl+Z", command=_ctx_undo)
        if allow_format:
            menu.add_separator()
            menu.add_command(label="Kalın (B)", accelerator="Ctrl+B", command=self.toggle_bold)
            menu.add_command(label="İtalik (I)", accelerator="Ctrl+I", command=self.toggle_italic)
            menu.add_command(label="Biçimi Temizle", command=self.clear_formatting)
            menu.add_command(label="Emoji Ekle...", command=self.open_emoji_picker)

        if _is_secret():
            menu.entryconfig("Kes", state="disabled")
            menu.entryconfig("Kopyala", state="disabled")

        def _refresh_and_popup(event):
            t = _THEMES.get(self.theme, _THEMES["light"])
            try:
                menu.config(
                    bg=t["card"], fg=t["fg"],
                    activebackground=t["primary"], activeforeground="white",
                    disabledforeground=t["muted"],
                )
            except Exception:
                pass
            editable = _is_editable()
            _, has_sel = _get_sel()
            secret = _is_secret()
            try:
                clip_ok = bool(widget.clipboard_get())
            except Exception:
                clip_ok = False
            menu.entryconfig("Kes", state=("normal" if (editable and has_sel and not secret) else "disabled"))
            menu.entryconfig("Kopyala", state=("normal" if (has_sel and not secret) else "disabled"))
            menu.entryconfig("Yapıştır", state=("normal" if (editable and clip_ok) else "disabled"))
            if is_text:
                menu.entryconfig("Geri Al", state=("normal" if editable else "disabled"))
            if allow_format:
                fmt_st = "normal" if editable else "disabled"
                menu.entryconfig("Kalın (B)", state=fmt_st)
                menu.entryconfig("İtalik (I)", state=fmt_st)
                menu.entryconfig("Biçimi Temizle", state=fmt_st)
                menu.entryconfig("Emoji Ekle...", state=fmt_st)
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    menu.grab_release()
                except Exception:
                    pass
            return "break"

        widget.bind("<Button-3>", _refresh_and_popup)
        widget._context_menu = menu

    def _build_msg_styled_runs(self):
        """Yalnızca kırpılmış mesaj metnini [(metin, bold, italic), ...] run listesi olarak döndür."""
        raw = self.text.get("1.0", "end-1c")
        if not raw.strip():
            return []
        lead_ws = len(raw) - len(raw.lstrip())
        trail_ws = len(raw) - len(raw.rstrip())

        active = set()
        chunks = []
        for kind, val, _ in self.text.dump("1.0", "end-1c", text=True, tag=True):
            if kind == "tagon":
                if val in self._FMT_TAGS:
                    active.add(val)
            elif kind == "tagoff":
                active.discard(val)
            elif kind == "text" and val:
                b, it = self._tags_to_style(active)
                chunks.append((val, b, it))

        total = sum(len(s) for s, _, _ in chunks)
        keep_start = lead_ws
        keep_end = max(keep_start, total - trail_ws)

        runs = []
        pos = 0
        for seg, b, it in chunks:
            seg_end = pos + len(seg)
            ov_start = max(pos, keep_start)
            ov_end = min(seg_end, keep_end)
            if ov_start < ov_end:
                piece = seg[ov_start - pos:ov_end - pos]
                if runs and runs[-1][1] == b and runs[-1][2] == it:
                    runs[-1] = (runs[-1][0] + piece, b, it)
                else:
                    runs.append((piece, b, it))
            pos = seg_end
        return runs

    def toggle_send_hashtags(self):
        if hasattr(self, "tags_hint_lbl"):
            self.tags_hint_lbl.config(
                text=("Her mesajın altına eklenir" if self.var_send_hashtags.get() else "Mesaja eklenmez")
            )
        if hasattr(self, "send_btn"):
            self.update_count()
        else:
            self._save_state()

    def _active_message_tags(self):
        return self._yz_tags() if self.var_send_hashtags.get() else ""

    def build_styled_runs(self):
        """Mesaj + (seçiliyse ve varsa) hashtag bloğunu [(metin, bold, italic), ...] run listesi olarak döndür."""
        runs = self._build_msg_styled_runs()
        if not runs:
            return []
        tags = self._active_message_tags()
        if tags:
            tag_block = "\n\n" + tags
            if runs and not runs[-1][1] and not runs[-1][2]:
                runs[-1] = (runs[-1][0] + tag_block, False, False)
            else:
                runs.append((tag_block, False, False))
        return runs

    def build_styled_text(self):
        """Biçimli mesajı Unicode Sans-Serif Bold/Italic fallback uygulanmış metin olarak döndür."""
        runs = self.build_styled_runs()
        return _runs_to_unicode(runs) if runs else ""

    def _on_clear_message(self):
        self.text.delete("1.0", "end")
        self._fmt_bold = False
        self._fmt_italic = False
        self._sync_fmt_buttons()
        self.text.focus_set()
        self.update_count()
        self.set_status("Mesaj kutusu temizlendi.")

    def _on_tags_focus_out(self, event=None):
        self.save_tags()
        self._sync_stt_context()
        self.update_count()

    def _on_topic_focus_out(self, event=None):
        self._save_state()
        self._sync_stt_context()

    def build_final(self):
        """Gönderilecek metni oluştur: mesaj + (Hashtag Gönder açıksa ve varsa) altına hashtag bloğu.
        Mesaj kutusu boşsa boş string döner (yalnızca kayıtlı hashtag gönderilmez)."""
        msg = self.text.get("1.0", "end-1c").strip()
        if not msg:
            return ""
        tags = self._active_message_tags()
        return f"{msg}\n\n{tags}" if tags else msg

    def save_tags(self, event=None):
        tmp_path = None
        try:
            content = self.tags.get("1.0", "end-1c")
            target_dir = os.path.dirname(os.path.abspath(HASHTAGS_FILE)) or APP_DIR
            os.makedirs(target_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=target_dir, prefix=".tags_", suffix=".tmp", delete=False
            ) as tf:
                tmp_path = tf.name
                tf.write(content)
            os.replace(tmp_path, HASHTAGS_FILE)
            tmp_path = None
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    def update_count(self, event=None):
        raw = self.text.get("1.0", "end-1c")
        msg = raw.strip()
        tags = self._active_message_tags()
        msg_runs = self._build_msg_styled_runs() if msg else []
        styled_msg = _runs_to_unicode(msg_runs) if msg_runs else ""
        styled_full = (styled_msg + "\n\n" + tags) if (msg and tags) else (styled_msg or tags)
        n = x_weighted_length(styled_full)
        self._char_count = n
        t = _THEMES[self.theme]
        over = n > LIMIT
        self.counter.config(
            text=f"{n}/{LIMIT}",
            fg=(t["danger"] if over else t["muted"]),
            bg=(t["danger_bg"] if over else t["pill"]),
        )
        self._update_char_ring(n)
        self.save_tags()
        try:
            self._save_state()
        except Exception:
            pass
        # Limiti aşan kısım mesajın içindeyse o bölümü X ağırlıklı sınıra göre renklendir (yazmaya engel yok)
        self.text.tag_remove("over", "1.0", "end")
        overhead = (x_weighted_length(tags) + 2) if (msg and tags) else x_weighted_length(tags)
        msg_limit = max(0, LIMIT - overhead)
        if n > LIMIT and msg:
            cut = _x_over_limit_offset(msg_runs, msg_limit)
            if cut is not None and cut < len(msg):
                start = len(raw) - len(raw.lstrip())
                self.text.tag_add("over", f"1.0+{start + cut}c", f"1.0+{start + len(msg)}c")
        self.text.tag_raise("sel")
        sig_base = "".join(styled_full.split()) if msg else ""
        act_img = self._active_image_path()
        sig = (sig_base + ("|" + act_img if act_img else "")) if (sig_base or act_img) else ""
        if sig != self.last_send_sig:
            self._resend_armed = False
        # Uzunluk gönderi engellemez; yalnızca meşgul/çoklu-mesaj veya iş yokken kilitlenir
        if self.busy or self._batch_active:
            self.send_btn.config(state="disabled")
        else:
            self.send_btn.config(state=("normal" if self._plan_ready() else "disabled"))
        self._refresh_hashtag_rows()

    def _set_mark_buttons_state(self):
        st = "disabled" if (self.busy or self._batch_active) else "normal"
        for btn in self._ht_mark_btns:
            try:
                btn.config(state=st)
            except Exception:
                pass

    def _ht_label_wrap(self):
        w = self._ht_canvas_w or self.ht_canvas.winfo_width() or 400
        if w <= 1:
            w = 400
        return max(120, w - 192)

    def _on_ht_canvas_configure(self, event=None):
        w = getattr(event, "width", 0) or self.ht_canvas.winfo_width()
        if w > 1:
            self._ht_canvas_w = w
            self.ht_canvas.itemconfigure(self._ht_win_id, width=w)
            wrap = self._ht_label_wrap()
            for child in self.ht_rows_frame.winfo_children():
                if child.winfo_class() == "Label" and str(child.cget("text") or "").startswith("#"):
                    try:
                        child.config(wraplength=wrap)
                    except Exception:
                        pass
        self.ht_canvas.configure(scrollregion=self.ht_canvas.bbox("all"))

    def _on_ht_mousewheel(self, event=None):
        try:
            if self.ht_rows_frame.winfo_height() <= self.ht_canvas.winfo_height():
                return
            delta = getattr(event, "delta", 0)
            if delta:
                step = int(-delta / 120) or (-1 if delta > 0 else 1)
                self.ht_canvas.yview_scroll(step, "units")
        except Exception:
            pass

    def _refresh_hashtag_rows(self):
        tags = _extract_hash_words(self.tags.get("1.0", "end-1c"))
        if tags == self._ht_rendered_tags:
            return
        self._ht_rendered_tags = list(tags)
        self._ht_mark_btns = []
        for child in self.ht_rows_frame.winfo_children():
            child.destroy()
        t = _THEMES[self.theme]
        if not tags:
            tk.Label(
                self.ht_rows_frame,
                text="Hashtag'ler kutusunda '#' ile başlayan kelime yok.",
                bg=t["card"], fg=t["muted"], font=("Segoe UI", 8), anchor="w",
            ).grid(row=0, column=0, columnspan=4, sticky="w", pady=4)
            return
        wrap = self._ht_label_wrap()
        for r_idx, tag in enumerate(tags):
            k = tag.lower()
            if k not in self.ht_vars:
                pref = self._ht_pending_prefs.get(k, {})
                v_like = tk.BooleanVar(value=bool(pref.get("like", False)))
                v_repost = tk.BooleanVar(value=bool(pref.get("repost", False)))
                self.ht_vars[k] = (v_like, v_repost)
            else:
                v_like, v_repost = self.ht_vars[k]
            lbl = tk.Label(
                self.ht_rows_frame, text=tag, anchor="w", justify="left", wraplength=wrap,
                font=("Segoe UI", 8, "bold"), bg=t["card"], fg=t["link_x"],
            )
            lbl.grid(row=r_idx, column=0, sticky="ew", padx=(0, 4), pady=2)
            ck_l = tk.Checkbutton(
                self.ht_rows_frame, text="Like", variable=v_like, font=("Segoe UI", 8),
                bg=t["card"], fg=t["fg"], activebackground=t["card"],
                activeforeground=t["fg"], selectcolor=t["chk_select"],
                command=self._save_state,
            )
            ck_l.grid(row=r_idx, column=1, sticky="w", padx=(0, 2))
            ck_r = tk.Checkbutton(
                self.ht_rows_frame, text="Repost", variable=v_repost, font=("Segoe UI", 8),
                bg=t["card"], fg=t["fg"], activebackground=t["card"],
                activeforeground=t["fg"], selectcolor=t["chk_select"],
                command=self._save_state,
            )
            ck_r.grid(row=r_idx, column=2, sticky="w", padx=(0, 4))
            btn = tk.Button(
                self.ht_rows_frame, text="İşaretle",
                command=lambda t_tag=tag: self.on_mark_hashtag(t_tag),
                bg=t["teal"], fg="white", relief="flat", bd=0,
                activebackground=t["teal_hover"], activeforeground="white",
                font=("Segoe UI", 8, "bold"), cursor="hand2", padx=7, pady=1,
                state=("disabled" if (self.busy or self._batch_active) else "normal"),
            )
            btn.grid(row=r_idx, column=3, sticky="e", pady=2)
            for row_w in (lbl, ck_l, ck_r, btn):
                row_w.bind("<MouseWheel>", self._on_ht_mousewheel)
            self._ht_mark_btns.append(btn)

    def _dispatch_hashtag_mark(self, tag, do_like, do_repost, status_msg=None):
        if self.busy:
            return False
        self.busy = True
        self.send_btn.config(state="disabled")
        self._set_mark_buttons_state()
        self._save_state()
        self.set_status(status_msg or f"{tag} sayfasında en az {HASHTAG_MARK_TARGET} mesaj için işaretleme başlıyor...")
        threading.Thread(target=self.mark_hashtag_bg, args=(tag, do_like, do_repost), daemon=True).start()
        return True

    def on_mark_hashtag(self, tag):
        if self.busy:
            return
        if self._batch_active:
            self.set_status("Çoklu Mesaj At çalışırken hashtag işaretleme başlatılamaz; önce Durdur'a basın.", error=True)
            return
        v_like, v_repost = self.ht_vars.get(tag.lower(), (None, None))
        do_like = bool(v_like and v_like.get())
        do_repost = bool(v_repost and v_repost.get())
        if not do_like and not do_repost:
            self.set_status(f"{tag} için önce Like ve/veya Repost seç.", error=True)
            return
        self._dispatch_hashtag_mark(tag, do_like, do_repost)

    def mark_hashtag_bg(self, tag, do_like, do_repost):
        done_sent = [False]

        def done(ok):
            if not done_sent[0]:
                done_sent[0] = True
                self.q.put(("__mark_done__", ok))

        try:
            mark_hashtag_plan(tag, do_like, do_repost, self._ui_log, done)
        except Exception as e:
            traceback.print_exc()
            self._ui_log(f"Hashtag işaretleme hatası: {e}", error=True)
        finally:
            if not done_sent[0]:
                done(False)

    def _active_image_path(self):
        p = (self.image_path or "").strip()
        if self.var_img.get() and p and os.path.isfile(p):
            return p
        return None

    def _plan_ready(self):
        """Gönderilecek en az bir iş var mı? (yeni mesaj/görsel VEYA link işlemleri)"""
        if self.var_post.get() and (self.build_final() or self._active_image_path()):
            return True
        if (self.var_link.get() and self.link_entry.get().strip()
                and (self.var_reply.get() or self.var_quote.get()
                     or self.var_like.get() or self.var_repost.get()
                     or self.var_bookmark.get())):
            return True
        return False

    def toggle_link(self):
        state = ("normal" if self.var_link.get() else "disabled")
        for ck in (self.ck_reply, self.ck_quote, self.ck_like, self.ck_repost, self.ck_bookmark):
            ck.config(state=state)
        self.link_entry.config(state=state)
        self._sync_action_chips()
        self._save_state()
        if hasattr(self, "send_btn"):
            self.update_count()

    def _set_img_buttons(self):
        enabled = bool(self.var_img.get()) and not bool(self.img_busy)
        st = "normal" if enabled else "disabled"
        for b in (self.img_pick_btn, self.img_ai_btn):
            b.config(state=st)
        self.img_clear_btn.config(state=("normal" if (enabled and bool(self.image_path)) else "disabled"))

    def _update_img_preview(self):
        p = (self.image_path or "").strip()
        valid = bool(p and os.path.isfile(p))
        self._thumb_photo = None
        if not valid:
            self.img_thumb.config(image="", text=("Görsel\nyok" if self.var_img.get() else "Pasif"), cursor="")
            if p and not os.path.exists(p):
                self.img_info.config(text="Önceki görsel dosyası bulunamadı — yeniden seç veya YZ ile üret.")
            elif self.var_img.get():
                self.img_info.config(text="Görsel seçili değil — Dosya Seç veya YZ Resim Üret kullan.")
            else:
                self.img_info.config(text="Resim Ekle kapalı — yalnızca metin gönderilir.")
            return

        thumb_ok = False
        if _PIL_OK:
            try:
                with _PilImage.open(p) as im:
                    im_copy = im.copy()
                im_copy.thumbnail((92, 50))
                self._thumb_photo = _PilImageTk.PhotoImage(im_copy)
                self.img_thumb.config(image=self._thumb_photo, text="", cursor="hand2")
                thumb_ok = True
            except Exception:
                pass
        if not thumb_ok:
            self.img_thumb.config(image="", text="Görsel\nhazır", cursor="hand2")

        prefix = "" if self.var_img.get() else "(Pasif — Resim Ekle kapalı) "
        name = os.path.basename(p)
        meta = (self.image_meta or name) + "\n(Büyütmek için küçük resme tıkla)"
        try:
            fsize = os.path.getsize(p)
            if fsize > MAX_MEDIA_BYTES:
                meta += f" • ⚠ {fsize / (1024 * 1024):.1f} MB (X sınırı ~5 MB)"
        except Exception:
            pass
        self.img_info.config(text=prefix + meta)

    def on_preview_large_image(self, event=None):
        """Küçük görsele tıklandığında tam boy önizleme penceresi açar (Esc veya tıkla ile kapanır)."""
        p = (self.image_path or "").strip()
        if not _is_valid_image_file(p):
            if p and os.path.isfile(p):
                self.set_status("Desteklenmeyen dosya türü: yalnızca resim dosyaları önizlenebilir.", error=True)
            return None
        try:
            if self._preview_win is not None and self._preview_win.winfo_exists():
                self._preview_win.destroy()
        except Exception:
            pass
        self._preview_win = None

        photo = None
        dims = ""
        if _PIL_OK:
            try:
                max_w = max(480, min(1150, int(self.root.winfo_screenwidth() * 0.85)))
                max_h = max(360, min(850, int(self.root.winfo_screenheight() * 0.82)))
                with _PilImage.open(p) as im:
                    orig_w, orig_h = im.size
                    dims = f" ({orig_w}×{orig_h})"
                    view_im = im.copy()
                resamp = getattr(getattr(_PilImage, "Resampling", _PilImage), "LANCZOS", _PilImage.BICUBIC)
                view_im.thumbnail((max_w, max_h), resamp)
                photo = _PilImageTk.PhotoImage(view_im)
            except Exception:
                photo = None
        if photo is None:
            try:
                photo = tk.PhotoImage(file=p)
            except Exception:
                self.set_status("Görsel önizlenemedi (bozuk veya desteklenmeyen resim dosyası).", error=True)
                return None

        win = tk.Toplevel(self.root)
        win.title(f"Görsel Önizleme — {os.path.basename(p)}{dims}")
        win.configure(bg="#111827")
        win.transient(self.root)
        win._photo = photo
        lbl = tk.Label(win, image=photo, bg="#111827", cursor="hand2")
        lbl.pack(padx=10, pady=(10, 6))
        bar = tk.Frame(win, bg="#111827")
        bar.pack(fill="x", padx=10, pady=(0, 8))
        tk.Label(
            bar, text="Kapatmak için resme tıkla veya Esc'e bas",
            bg="#111827", fg="#9ca3af", font=("Segoe UI", 8),
        ).pack(side="left")
        tk.Button(
            bar, text="Kapat", command=win.destroy,
            bg="#374151", fg="white", relief="flat", font=("Segoe UI", 8, "bold"),
            padx=10, cursor="hand2",
        ).pack(side="right")
        lbl.bind("<Button-1>", lambda e: win.destroy())
        win.bind("<Escape>", lambda e: win.destroy())
        self._preview_win = win
        return win

    def toggle_img(self):
        self._set_img_buttons()
        self._update_img_preview()
        self._save_state()
        if hasattr(self, "send_btn"):
            self.update_count()

    def on_pick_image(self):
        if self.img_busy:
            return
        path = filedialog.askopenfilename(
            title="Mesaj için görsel seç",
            filetypes=[
                ("Görseller", "*.png *.jpg *.jpeg *.webp *.gif"),
            ],
        )
        if not path:
            return
        if not _is_valid_image_file(path):
            self.set_status("Geçersiz dosya türü: yalnızca PNG, JPG, JPEG, WEBP veya GIF seçilebilir.", error=True)
            return
        self.var_img.set(True)
        self.image_path = path
        dims = ""
        if _PIL_OK:
            try:
                with _PilImage.open(path) as im:
                    dims = f" ({im.size[0]}×{im.size[1]})"
            except Exception:
                pass
        self.image_meta = f"Dosya: {os.path.basename(path)}{dims}"
        self._set_img_buttons()
        self._update_img_preview()
        self._save_state()
        self.update_count()
        try:
            if os.path.getsize(path) > MAX_MEDIA_BYTES:
                self.set_status("Uyarı: Seçilen görsel ~5 MB sınırının üstünde; X kabul etmeyebilir.", error=True)
                return
        except Exception:
            pass
        self.set_status(f"Görsel seçildi ✓ ({os.path.basename(path)})")

    def on_clear_image(self):
        if self.img_busy:
            return
        self.image_path = ""
        self.image_meta = ""
        try:
            if self._preview_win is not None and self._preview_win.winfo_exists():
                self._preview_win.destroy()
        except Exception:
            pass
        self._preview_win = None
        self._set_img_buttons()
        self._update_img_preview()
        self._save_state()
        self.update_count()
        self.set_status("Seçili görsel temizlendi.")

    def on_gen_image(self):
        if self.img_busy:
            return
        key = self.img_key.get().strip()
        if not key:
            self.set_status("YZ resim üretimi için Resim API Key alanını doldur.", error=True)
            return
        msg = self.text.get("1.0", "end-1c").strip()
        if not msg:
            self.set_status("Görsel üretmek için önce mesaj kutusuna (Ne paylaşmak istersin?) bir mesaj yaz veya üret.", error=True)
            return
        base = self.img_url.get().strip() or DEFAULT_IMAGES_BASE_URL
        model = self.img_model.get().strip() or IMAGE_MODEL
        ratio = random.choice(IMAGE_RATIOS)
        style = _next_image_style(self.used_img_styles)
        env = _next_image_env(self.used_img_envs)
        metaphor = _next_image_metaphor(self.used_img_metaphors)
        msg_clean = _clean_msg_for_image(msg)
        focus_pts = _pick_focus_points(msg_clean, self.used_img_focuses, k=1) if msg_clean else []
        focus = focus_pts[0] if focus_pts else ""
        avoid_scenes = " | ".join(p[:110] for p in self.recent_image_prompts[-4:])
        self.var_img.set(True)
        self.img_busy = True
        self._set_img_buttons()
        self._save_state()
        self.set_status(f"Mesaj yaratıcı görsel sahneye çevriliyor ({ratio})...")
        threading.Thread(
            target=self.img_generate,
            args=(key, base, model, msg, ratio, style, focus, env, metaphor, avoid_scenes),
            daemon=True,
        ).start()

    def set_status(self, msg, error=False):
        self._status_err = bool(error)
        t = _THEMES[self.theme]
        self.status.config(text=msg, fg=(t["danger"] if error else t["muted"]))

    def _ui_log(self, msg, error=False):
        """Durumu arayüze yaz; ayrıca tanı için konsola/zygüğe de bırak."""
        try:
            print(f"[{time.strftime('%H:%M:%S')}] {'HATA ' if error else ''}{msg}", flush=True)
        except Exception:
            pass
        self.q.put((msg, error))

    def _handle_queue_item(self, item):
        if not isinstance(item, (tuple, list)) or not item:
            self.set_status(str(item), False)
            return
        kind = item[0]
        if kind == "__done__":
            no_retry = bool(item[2]) if len(item) > 2 else False
            self.busy = False
            self.send_btn.config(text="Gönder ↗")
            if item[1]:
                self.text.delete("1.0", "end")
                self._fmt_bold = False
                self._fmt_italic = False
                self._sync_fmt_buttons()
                self._login_done.set()
                self._conn_state = "ready"
                self._sync_conn_pill()
            self._set_mark_buttons_state()
            self.update_count()
            if self._batch_active and self._batch_phase == "sending" and self._batch_cycle_token == self._batch_token:
                if item[1]:
                    self._batch_done += 1
                    if self._batch_done < self._batch_total:
                        self._schedule_batch_next()
                    else:
                        self._finish_batch(
                            ok=True,
                            msg=f"Çoklu mesaj tamamlandı ✓ ({self._batch_total}/{self._batch_total} gönderildi)",
                        )
                else:
                    msg = ("Çoklu mesaj durdu: gönderim denendi ama doğrulanamadı; "
                           "TEKRAR gönderilmedi, profilini kontrol et."
                           if no_retry else
                           f"Çoklu mesaj durdu ({self._batch_done}/{self._batch_total}): Gönderi başarısız oldu.")
                    self._finish_batch(ok=False, msg=msg)
            elif self._auto_phase == "sending" and self._auto_cycle_token == self._auto_token:
                if not self.var_auto.get():
                    self._auto_phase = "idle"
                    self._auto_cycle_token = None
                    self._sync_auto_ui()
                elif item[1]:
                    self._auto_sent_count += 1
                    self._save_state()
                    if self._auto_sent_count % 10 == 0:
                        self._auto_mark_first_hashtag()
                    else:
                        self._auto_phase = "idle"
                        self._auto_cycle_token = None
                        self.set_status(f"Otomatik gönderi tamam ✓ ({self._auto_sent_count % 10}/10)")
                        self._schedule_auto_next()
                elif no_retry:
                    # SubmitAttempted: gönderim bir kez denendi, sonucu belirsiz.
                    # Otomatik döngü asla tekrar denememeli; kullanıcı profilini kontrol etmeli.
                    self._auto_phase = "idle"
                    self._auto_cycle_token = None
                    self._auto_next_at = None
                    self._cancel_auto_timer()
                    self.var_auto.set(False)
                    self._sync_auto_ui()
                    self._save_state()
                    self.set_status(
                        "Otomatik mod DURDURULDU: gönderim denendi ama doğrulanamadı. "
                        "TEKRAR gönderilmedi; profilini kontrol edip istersen yeniden başlat.",
                        error=True,
                    )
                else:
                    self._auto_phase = "idle"
                    self._auto_cycle_token = None
                    self.set_status("Otomasyon: Gönderi başarısız oldu, sonraki sürede tekrar denenecek.", error=True)
                    self._schedule_auto_next()
        elif kind == "__mark_done__":
            self.busy = False
            self.send_btn.config(text="Gönder ↗")
            if item[1]:
                self._login_done.set()
                self._conn_state = "ready"
                self._sync_conn_pill()
            self._set_mark_buttons_state()
            self.update_count()
            if self._auto_phase == "marking" and self._auto_cycle_token == self._auto_token:
                self._auto_phase = "idle"
                self._auto_cycle_token = None
                if self.var_auto.get():
                    if item[1]:
                        self.set_status(
                            f"Otomasyon ✓ İlk hashtag için Like ve Repost tamamlandı ({self._auto_sent_count}. mesaj sonrası)."
                        )
                    else:
                        self.set_status(
                            "Otomasyon: İlk hashtag işaretlemesi tamamlanamadı, sonraki sürede devam edilecek.",
                            error=True,
                        )
                    self._schedule_auto_next()
                else:
                    self._sync_auto_ui()
        elif kind == "__ready__":
            if item[1]:
                self._login_done.set()
                self._conn_state = "ready"
            else:
                self._conn_state = "login"
            self._sync_conn_pill()
            self.update_count()
        elif kind == "__yz_text__":
            text_tok = item[2] if len(item) > 2 else None
            if text_tok is not None and text_tok != self._yz_gen_token:
                return
            prev_msg = self.text.get("1.0", "end-1c")
            had_custom = bool(prev_msg.strip() and prev_msg.strip() not in self.recent_outputs)
            try:
                self.text.edit_separator()
                self.text.configure(autoseparators=False)
                self.text.delete("1.0", "end-1c")
                self.text.insert("1.0", item[1])
                self.text.configure(autoseparators=True)
                self.text.edit_separator()
            except Exception:
                self.text.delete("1.0", "end")
                self.text.insert("1.0", item[1])
            for tag_name in self._FMT_TAGS:
                self.text.tag_remove(tag_name, "1.0", "end")
            self._fmt_bold = False
            self._fmt_italic = False
            self._sync_fmt_buttons()
            self.update_count()
            if had_custom:
                self.set_status("YZ metni eklendi ✓ (önceki yazınız için kutuda Ctrl+Z basabilirsiniz)")
            txt = (item[1] or "").strip()
            if txt:
                self.recent_outputs.append(txt)
                while len(self.recent_outputs) > 15:
                    self.recent_outputs.pop(0)
                self._save_state()
            if self._batch_active and self._batch_phase == "generating" and self._batch_cycle_token == self._batch_token and txt:
                self._batch_gen_ok = True
            elif self._auto_phase == "generating" and self._auto_cycle_token == self._auto_token and txt:
                self._auto_gen_ok = True
        elif kind == "__yz_done__":
            done_tok = item[2] if len(item) > 2 else None
            if done_tok is not None and done_tok != self._yz_gen_token:
                return
            self.gen_busy = False
            self._yz_running = False
            self._sync_gen_buttons()
            if self._batch_active and self._batch_phase == "generating" and self._batch_cycle_token == self._batch_token:
                if item[1] and self._batch_gen_ok:
                    self._batch_send_post()
                else:
                    eng = getattr(self, "_last_gen_engine", "WebGPU")
                    self._finish_batch(
                        ok=False,
                        msg=f"Çoklu mesaj durdu ({self._batch_done}/{self._batch_total}): {eng} mesaj üretemedi.",
                    )
            elif self._auto_phase == "generating" and self._auto_cycle_token == self._auto_token:
                if not self.var_auto.get():
                    self._auto_phase = "idle"
                    self._auto_cycle_token = None
                    self._sync_auto_ui()
                elif item[1] and self._auto_gen_ok:
                    self._auto_send_post()
                else:
                    eng = getattr(self, "_last_gen_engine", "WebGPU")
                    self._auto_phase = "idle"
                    self._auto_cycle_token = None
                    self.set_status(f"Otomasyon: {eng} mesaj üretemedi, sonraki sürede tekrar denenecek.", error=True)
                    self._schedule_auto_next()
        elif kind == "__fix_text__":
            fixed_txt = (item[1] or "").strip()
            if fixed_txt:
                try:
                    self.text.edit_separator()
                    self.text.configure(autoseparators=False)
                    self.text.delete("1.0", "end-1c")
                    self.text.insert("1.0", fixed_txt)
                    self.text.configure(autoseparators=True)
                    self.text.edit_separator()
                except Exception:
                    self.text.delete("1.0", "end")
                    self.text.insert("1.0", fixed_txt)
                self.update_count()
                self.set_status("İmla ve kelime düzeltmesi uygulandı ✓ (geri almak için Ctrl+Z)")
        elif kind == "__fix_done__":
            self.gen_busy = False
            self._sync_gen_buttons()
        elif kind == "__img_ready__":
            res = item[1] if isinstance(item[1], dict) else {}
            path = res.get("path") or ""
            if not path:
                return
            self.var_img.set(True)
            self.image_path = path
            if res.get("prompt"):
                self.recent_image_prompts.append(res["prompt"])
                while len(self.recent_image_prompts) > 8:
                    self.recent_image_prompts.pop(0)
            size = res.get("size")
            sz = f" • {size[0]}×{size[1]}" if (isinstance(size, (tuple, list)) and len(size) >= 2) else ""
            ratio_txt = res.get("aspect_ratio") or "?"
            model_txt = res.get("model") or IMAGE_MODEL
            self.image_meta = f"YZ ({ratio_txt}{sz}) • {model_txt}"
            self._update_img_preview()
            self._save_state()
            self.update_count()
        elif kind == "__img_done__":
            self.img_busy = False
            self._set_img_buttons()
        elif kind == "__stt_event__":
            self._handle_stt_event(item[1])
        else:
            if len(item) >= 2:
                msg, err = item[0], bool(item[1])
            else:
                msg, err = str(item[0]), False
            self.set_status(msg, err)

    def poll_queue(self):
        try:
            while True:
                try:
                    item = self.q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_queue_item(item)
                except Exception:
                    traceback.print_exc()
        finally:
            if not getattr(self, "_closing", False):
                try:
                    if self.root.winfo_exists():
                        self._poll_after_id = self.root.after(150, self.poll_queue)
                except Exception:
                    pass

    # --- olaylar

    def _dispatch_send_plan(self, plan, sig="", status_msg="Gönderiliyor..."):
        self._resend_armed = False
        self.last_send_sig = sig
        self.last_send_time = time.time()
        self.busy = True
        self.send_btn.config(state="disabled", text="Gönderiliyor...")
        self._set_mark_buttons_state()
        self.set_status(status_msg)
        threading.Thread(target=self.send_plan, args=(plan,), daemon=True).start()

    def on_send(self):
        if self.busy:
            return
        if self._batch_active:
            self.set_status("Çoklu Mesaj At çalışırken manuel gönderim yapılamaz; önce Durdur'a basın.", error=True)
            return
        post_new = self.var_post.get()
        do_link = self.var_link.get()
        link = self.link_entry.get().strip()
        reply = do_link and self.var_reply.get()
        quote = do_link and self.var_quote.get()
        like = do_link and self.var_like.get()
        repost = do_link and self.var_repost.get()
        bookmark = do_link and self.var_bookmark.get()
        if not post_new and not do_link:
            return
        if do_link and not link:
            self.set_status("Lütfen işlem yapılacak gönderinin linkini gir.", error=True)
            return
        if do_link and not (reply or quote or like or repost or bookmark):
            self.set_status("Link işlemi için en az birini seç: Reply / Quote / Like / Repost / Bookmark.", error=True)
            return
        img = None
        if self.var_img.get():
            raw_img = (self.image_path or "").strip()
            if raw_img:
                if not os.path.isfile(raw_img):
                    self.set_status("Seçili görsel dosyası bulunamadı; yeni görsel seç veya ✕ ile temizle.", error=True)
                    return
                img = raw_img
        runs = self.build_styled_runs() if (post_new or reply or quote) else []
        plain_text = self.build_final() if (post_new or reply or quote) else ""
        text = _runs_to_unicode(runs) if runs else ""
        if (reply or quote) and not text and not img:
            self.set_status("Reply / Quote için mesaj kutusuna bir şeyler yaz veya görsel ekle.", error=True)
            return
        if post_new and not text and not img:
            if not do_link:
                return
            # Mesaj ve görsel boş ama link işlemleri isteniyor: yalnız onları yap
            post_new = False
            self.set_status("Mesaj kutusu boş — yalnızca link işlemleri yapılacak.")
        # Çift gönderim koruması: aynı metin+görsel 90 sn içinde tekrar gönderilmek
        # istenirse önce uyar, ikinci basışta onaylanmış sayar.
        sig_base = "".join(text.split())
        sig = (sig_base + ("|" + img if img else "")) if (sig_base or img) else ""
        now = time.time()
        if (sig and sig == self.last_send_sig
                and (now - self.last_send_time) < 90 and not self._resend_armed):
            self.set_status("⚠ Bu mesaj az önce gönderildi/gönderilmeye çalışıldı! "
                            "Yine de göndermek için GÖNDER'e tekrar bas.", error=True)
            self._resend_armed = True
            return
        plan = {"post_new": post_new, "text": text, "plain_text": plain_text, "styled_runs": runs,
                "image": img, "do_link": do_link, "link": link,
                "reply": reply, "quote": quote, "like": like, "repost": repost, "bookmark": bookmark}
        self._dispatch_send_plan(plan, sig=sig)

    # --- arka plan

    def send_plan(self, plan):
        def done(ok, no_retry=False):
            # no_retry: gönderim denendi ama doğrulanamadı — otomatik mod asla tekrar denemesin.
            self.q.put(("__done__", ok, no_retry))

        send_plan(plan, self._ui_log, done)

    def _yz_tags(self):
        return self.tags.get("1.0", "end-1c").strip()

    def _gen_budget(self, tags):
        """X-UY işaretliyse: mesaj+hashtag toplamı 280'i aşmasın -> mesaj bütçesi.
        İşaretsizse de en fazla 50 kelime hedefiyle kısa-vurucu bütçe (~420 karakter)."""
        if self.var_xuy.get():
            overhead = (x_weighted_length(tags) + 2) if tags else 0
            return max(60, LIMIT - overhead)
        return 420

    def _length_note(self):
        """Üretime verilen uzunluk yönergesi: kısa, vurucu tam cümleler ve en fazla 50 kelime."""
        if self.var_xuy.get():
            return "2-3 kısa, güçlü ve dikkat çekici cümle (en fazla 35 kelime, cümleler tam bitsin)"
        return (
            "3-4 kısa, güçlü ve dikkat çekici cümle; kesinlikle en fazla 50 kelime. "
            "Kısa cümleler kur, cümleleri yarım bırakma"
        )

    def _on_temp_change(self, _val=None):
        if hasattr(self, "temp_val_lbl"):
            self.temp_val_lbl.config(text=f"{self._current_temp():.1f}")
        if getattr(self, "_loaded", False):
            self._save_state()

    def _current_temp(self):
        try:
            return max(0.3, min(1.3, round(float(self.var_temp.get()), 2)))
        except Exception:
            return 1.0

    def _focus_and_avoid(self, topic):
        focus, keywords = _pick_diverse_focus(topic, self.used_focuses, self.used_keywords)
        avoid = _build_avoid_directives(self.recent_outputs)
        self._pending_keywords = keywords
        return focus, avoid

    def _prepare_generation_ctx(self, topic):
        tags = self._active_message_tags()
        cap = self._gen_budget(tags)
        note = self._length_note()
        angle = self._next_angle()
        structure = self._next_structure()
        opening = self._next_opening()
        temp = self._current_temp()
        focus, avoid = self._focus_and_avoid(topic)
        keywords = getattr(self, "_pending_keywords", "")
        self._pending_gen_ctx = {
            "keywords": keywords,
            "structure": structure,
            "opening": opening,
            "recent": list(self.recent_outputs),
        }
        return tags, angle, cap, note, temp, focus, avoid

    def _pop_gen_ctx(self, keywords="", structure="", opening="", recent=None):
        ctx = getattr(self, "_pending_gen_ctx", None) or {}
        self._pending_gen_ctx = None
        return (
            keywords or ctx.get("keywords", ""),
            structure or ctx.get("structure", ""),
            opening or ctx.get("opening", ""),
            list(recent) if recent is not None else list(ctx.get("recent") or self.recent_outputs),
        )

    def _sync_gen_buttons(self):
        t = _THEMES[self.theme]
        st = "disabled" if (self.gen_busy or self._batch_active) else "normal"
        for btn in (getattr(self, "yz_btn", None), getattr(self, "cloud_btn", None), getattr(self, "mic_fix_btn", None)):
            if btn is not None:
                try:
                    btn.config(state=st)
                except Exception:
                    pass
        cbtn = getattr(self, "yz_cancel_btn", None)
        if cbtn is not None:
            try:
                cbtn.config(
                    bg=t["danger"], fg="white",
                    activebackground=t["danger"], activeforeground="white",
                )
                show_cancel = bool(self._yz_running and self.gen_busy and not self._batch_active)
                if show_cancel:
                    if not cbtn.winfo_manager():
                        cbtn.grid(row=0, column=2, sticky="ns", padx=(6, 0))
                elif cbtn.winfo_manager():
                    cbtn.grid_remove()
            except Exception:
                pass

    def cancel_webgpu(self):
        if not self._yz_running:
            return
        ev = self._yz_cancel_ev
        if ev is not None:
            ev.set()
        self._yz_gen_token += 1
        self._yz_running = False
        self.gen_busy = False
        self._sync_gen_buttons()
        if self._auto_phase == "generating":
            self._auto_phase = "idle"
            self._auto_cycle_token = None
            if self.var_auto.get():
                self._schedule_auto_next()
            else:
                self._sync_auto_ui()
        self.set_status("WebGPU işlemi iptal edildi.")

    def _cloud_msg_config(self):
        return (
            self.cloud_url.get().strip(),
            self.cloud_key.get().strip(),
            self.cloud_model.get().strip(),
        )

    def _on_auto_cloud_toggle(self):
        self._save_state()
        if self.var_auto_cloud.get():
            if not all(self._cloud_msg_config()):
                self.set_status(
                    "Bulut Model seçildi — Otomatik/Çoklu gönderim öncesi Mesaj Base URL, Model ve API Key doldurun.",
                    error=True,
                )
            else:
                self.set_status("Otomatik ve Çoklu Mesaj At için Bulut Model kullanılacak ✓")
        else:
            self.set_status("Otomatik ve Çoklu Mesaj At için yerel WebGPU model kullanılacak.")

    def _start_webgpu_job(self, topic, auto=False, status_msg=None):
        if self.gen_busy:
            return False
        tags, angle, cap, note, temp, focus, avoid = self._prepare_generation_ctx(topic)
        cancel_ev = threading.Event()
        self._yz_gen_token += 1
        self._yz_cancel_ev = cancel_ev
        self._yz_running = True
        self._last_gen_engine = "WebGPU"
        if isinstance(self._pending_gen_ctx, dict):
            self._pending_gen_ctx["cancel_ev"] = cancel_ev
            self._pending_gen_ctx["gen_token"] = self._yz_gen_token
        self.gen_busy = True
        self._sync_gen_buttons()
        self.set_status(
            status_msg or ("Otomasyon: WebGPU ile yeni mesaj üretiliyor..." if auto else "WebGPU modeli çalışıyor...")
        )
        threading.Thread(
            target=self.yz_generate,
            args=(topic, tags, angle, cap, note, temp, focus, avoid),
            daemon=True,
        ).start()
        return True

    def _start_cloud_job(self, topic, auto=False, status_msg=None):
        if self.gen_busy:
            return False
        base, key, model = self._cloud_msg_config()
        if not (base and key and model):
            self.set_status("Bulut Model için Mesaj Base URL, Model ve API Key alanlarını doldur.", error=True)
            return False
        tags, angle, cap, note, temp, focus, avoid = self._prepare_generation_ctx(topic)
        cancel_ev = threading.Event()
        self._yz_gen_token += 1
        self._yz_cancel_ev = cancel_ev
        self._yz_running = False
        self._last_gen_engine = "Bulut Model"
        if isinstance(self._pending_gen_ctx, dict):
            self._pending_gen_ctx["cancel_ev"] = cancel_ev
            self._pending_gen_ctx["gen_token"] = self._yz_gen_token
        self.gen_busy = True
        self._sync_gen_buttons()
        self.set_status(
            status_msg or ("Otomasyon: Bulut Model ile yeni mesaj üretiliyor..." if auto else "Bulut modeli çalışıyor...")
        )
        self._save_state()
        threading.Thread(
            target=self.cloud_generate,
            args=(topic, tags, angle, cap, note, base, key, model, temp, focus, avoid),
            daemon=True,
        ).start()
        return True

    def _start_auto_gen_job(self, topic, auto=True, status_msg=None):
        if self.var_auto_cloud.get():
            return self._start_cloud_job(topic, auto=auto, status_msg=status_msg)
        return self._start_webgpu_job(topic, auto=auto, status_msg=status_msg)

    def on_yz(self):
        if self.gen_busy:
            return
        if self._batch_active:
            self.set_status("Çoklu Mesaj At çalışırken manuel üretim başlatılamaz; önce Durdur'a basın.", error=True)
            return
        topic = self.topic.get("1.0", "end-1c").strip()
        if not topic:
            self.set_status("Önce Konu alanına kısa bir konu yaz (örn: fon paralarının ödenmemesi).", error=True)
            return
        self._start_webgpu_job(topic, auto=False)

    def _parse_auto_minutes(self):
        try:
            raw = (self.var_auto_min.get() or "").strip()
            if not raw:
                return None
            val = int(raw)
            if 1 <= val <= 1440:
                return val
        except Exception:
            pass
        return None

    def _get_auto_minutes(self):
        val = self._parse_auto_minutes()
        return val if val is not None else 10

    def _cancel_auto_timer(self):
        aid = getattr(self, "_auto_after_id", None)
        self._auto_after_id = None
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass

    def _arm_auto_tick(self):
        self._cancel_auto_timer()
        if self.var_auto.get():
            self._auto_after_id = self.root.after(1000, self._on_auto_tick)

    def _sync_auto_ui(self):
        if not hasattr(self, "auto_info_lbl"):
            return
        t = _THEMES[self.theme]
        mod_cnt = self._auto_sent_count % 10
        if not self.var_auto.get():
            self.auto_info_lbl.config(
                text=f"Kapalı • {mod_cnt}/10",
                bg=t["pill"], fg=t["muted"], highlightbackground=t["card_border"],
            )
            return
        if self._auto_phase == "generating":
            self.auto_info_lbl.config(
                text=f"Üretiliyor • {mod_cnt}/10",
                bg=t["warn_bg"], fg=t["warn_fg"], highlightbackground=t["card_border"],
            )
        elif self._auto_phase == "sending":
            self.auto_info_lbl.config(
                text=f"Gönderiliyor • {mod_cnt}/10",
                bg=t["warn_bg"], fg=t["warn_fg"], highlightbackground=t["card_border"],
            )
        elif self._auto_phase == "marking":
            self.auto_info_lbl.config(
                text="İşaretleniyor • 10/10",
                bg=t["warn_bg"], fg=t["warn_fg"], highlightbackground=t["card_border"],
            )
        else:
            if self._auto_next_at is not None:
                rem = max(0, int(round(self._auto_next_at - time.monotonic())))
            else:
                rem = self._get_auto_minutes() * 60
            mm, ss = divmod(rem, 60)
            self.auto_info_lbl.config(
                text=f"Açık • {mod_cnt}/10 • {mm:02d}:{ss:02d}",
                bg=t["ok_bg"], fg=t["ok_fg"], highlightbackground=t["card_border"],
            )

    def _on_auto_min_change(self, event=None):
        mins = self._parse_auto_minutes()
        if mins is not None and self.var_auto.get() and self._auto_phase == "idle" and self._auto_next_at is not None:
            cap_at = time.monotonic() + mins * 60.0
            if self._auto_next_at > cap_at:
                self._auto_next_at = cap_at
        elif event is not None and getattr(event, "type", None) == tk.EventType.FocusOut and mins is None:
            self.var_auto_min.set("10")
        self._sync_auto_ui()
        self._save_state()

    def toggle_auto(self):
        self._cancel_auto_timer()
        self._auto_token += 1
        self._auto_cycle_token = None
        self._auto_gen_ok = False
        if not self.var_auto.get():
            self._auto_phase = "idle"
            self._auto_next_at = None
            self._sync_auto_ui()
            self._save_state()
            self.set_status("Otomatik mesaj durduruldu.")
            return
        if self._batch_active:
            self.var_auto.set(False)
            self._auto_phase = "idle"
            self._sync_auto_ui()
            self.set_status("Çoklu Mesaj At bitene kadar Otomatik Mesaj At başlatılamaz.", error=True)
            return
        topic = self.topic.get("1.0", "end-1c").strip()
        if not topic:
            self.var_auto.set(False)
            self._auto_phase = "idle"
            self._sync_auto_ui()
            self.set_status("Otomatik mesaj için önce Konu alanına kısa bir konu yaz.", error=True)
            return
        mins = self._parse_auto_minutes()
        if mins is None:
            self.var_auto.set(False)
            self._auto_phase = "idle"
            self._sync_auto_ui()
            self.set_status("Otomasyon süresi için 1 ile 1440 arası tam dakika girin.", error=True)
            return
        if self._generated_plan_needs_text() and self.var_auto_cloud.get() and not all(self._cloud_msg_config()):
            self.var_auto.set(False)
            self._auto_phase = "idle"
            self._sync_auto_ui()
            self.set_status("Bulut Model seçili: önce Mesaj Base URL, Model ve API Key alanlarını doldur.", error=True)
            return
        ops_ok, ops_err = self._ops_check()
        if not ops_ok:
            self.var_auto.set(False)
            self._auto_phase = "idle"
            self._auto_next_at = None
            self._sync_auto_ui()
            self.set_status(ops_err, error=True)
            return
        self.var_auto_min.set(str(mins))
        self._save_state()
        self._auto_phase = "idle"
        if not (self.busy or self.gen_busy):
            self._start_auto_cycle()
            self._arm_auto_tick()
        else:
            self._auto_next_at = time.monotonic()
            self._sync_auto_ui()
            self.set_status(f"Otomatik mesaj açıldı ({mins} dk) — mevcut işlem bitince başlayacak.")
            self._arm_auto_tick()

    def _schedule_auto_next(self):
        self._cancel_auto_timer()
        if not self.var_auto.get():
            self._auto_next_at = None
            self._sync_auto_ui()
            return
        mins = self._get_auto_minutes()
        jitter = random.uniform(0.95, 1.005)
        self._auto_next_at = time.monotonic() + (mins * 60.0 * jitter)
        self._sync_auto_ui()
        self._arm_auto_tick()

    def _on_auto_tick(self):
        self._cancel_auto_timer()
        if not self.var_auto.get():
            self._auto_next_at = None
            self._sync_auto_ui()
            return
        if self._auto_phase == "idle" and not (self.busy or self.gen_busy):
            if self._auto_next_at is None or time.monotonic() >= self._auto_next_at:
                self._start_auto_cycle()
        self._sync_auto_ui()
        self._arm_auto_tick()

    def _start_auto_cycle(self):
        if not self.var_auto.get() or self.busy or self.gen_busy or self._batch_active:
            return False
        topic = self.topic.get("1.0", "end-1c").strip()
        if not topic:
            self.var_auto.set(False)
            self._auto_phase = "idle"
            self._auto_next_at = None
            self._cancel_auto_timer()
            self._sync_auto_ui()
            self.set_status("Otomatik mesaj durduruldu: Konu alanı boş.", error=True)
            return False
        self._auto_phase = "generating"
        self._auto_cycle_token = self._auto_token
        self._auto_gen_ok = False
        self._auto_next_at = None
        self._sync_auto_ui()
        if not self._generated_plan_needs_text():
            # Yalnızca Like / Repost / Bookmark seçili: metin üretmeye gerek yok.
            self._auto_send_post()
            return True
        if not self._start_auto_gen_job(topic, auto=True):
            self._auto_phase = "idle"
            self._auto_cycle_token = None
            self._schedule_auto_next()
            return False
        return True

    def _ops_check(self):
        """İşlemler & Medya seçimlerini doğrula: (geçerli_mi, hata_mesajı)."""
        post_new = bool(self.var_post.get())
        do_link = bool(self.var_link.get())
        if not post_new and not do_link:
            return False, ("İşlem için 'Yeni Gönderi' veya 'Link' seçeneklerinden "
                           "en az birini işaretle.")
        if do_link:
            link = self.link_entry.get().strip()
            if not link:
                return False, "Link işlemi için gönderi linkini gir."
            if not extract_status_id(link):
                return False, ("Geçerli bir X gönderi linki gir "
                               "(ör. https://x.com/kullanici/status/123456789).")
            if not (self.var_reply.get() or self.var_quote.get() or self.var_like.get()
                    or self.var_repost.get() or self.var_bookmark.get()):
                return False, ("Link işlemi için Reply / Quote / Like / Repost / Bookmark "
                               "seçeneklerinden en az birini işaretle.")
        return True, ""

    def _generated_plan_needs_text(self):
        """Üretilen mesajın gerektiği durumlar: yeni gönderi, reply veya quote."""
        if self.var_post.get():
            return True
        return bool(self.var_link.get() and (self.var_reply.get() or self.var_quote.get()))

    def _build_generated_plan(self):
        """Üretilen metin + İşlemler & Medya seçiminden gönderim planı oluştur.

        Döndürür: (plan, imza, hata). plan None ise hata doludur.
        'Yeni Gönderi' işaretliyse üretilen metin yeni gönderi olarak yayınlanır;
        'Link' işaretliyse girilen linkte seçili Reply/Quote/Like/Repost/Bookmark
        işlemleri uygulanır. İkisi birlikte işaretliyse send_plan ikisini sırayla yapar.
        """
        ok, err = self._ops_check()
        if not ok:
            return None, "", err
        post_new = bool(self.var_post.get())
        do_link = bool(self.var_link.get())
        link = self.link_entry.get().strip() if do_link else ""
        reply = do_link and bool(self.var_reply.get())
        quote = do_link and bool(self.var_quote.get())
        like = do_link and bool(self.var_like.get())
        repost = do_link and bool(self.var_repost.get())
        bookmark = do_link and bool(self.var_bookmark.get())
        runs, plain_text, text = [], "", ""
        if post_new or reply or quote:
            runs = self.build_styled_runs()
            plain_text = self.build_final()
            text = _runs_to_unicode(runs) if runs else ""
            if not text:
                return None, "", "Üretilen mesaj boş, işlem atlandı."
        plan = {
            "post_new": post_new, "text": text, "plain_text": plain_text, "styled_runs": runs,
            "image": None, "do_link": do_link, "link": link,
            "reply": reply, "quote": quote, "like": like, "repost": repost, "bookmark": bookmark,
        }
        sig_base = "".join(text.split())
        sig = (sig_base + (("|" + link) if do_link else "")) if (sig_base or link) else ""
        return plan, sig, ""

    def _auto_send_post(self):
        if not self.var_auto.get() or self._auto_cycle_token != self._auto_token:
            self._auto_phase = "idle"
            self._auto_cycle_token = None
            self._sync_auto_ui()
            return False
        if self.busy:
            self._auto_phase = "idle"
            self._auto_cycle_token = None
            self._schedule_auto_next()
            return False
        plan, sig, err = self._build_generated_plan()
        if not plan:
            self._auto_phase = "idle"
            self._auto_cycle_token = None
            self.set_status(f"Otomasyon: {err} Sonraki sürede tekrar denenecek.", error=True)
            self._schedule_auto_next()
            return False
        self._auto_phase = "sending"
        self._sync_auto_ui()
        label = ("Otomatik yeni gönderi atılıyor..." if plan["post_new"] and not plan["do_link"]
                 else "Otomatik link işlemleri yapılıyor...")
        self._dispatch_send_plan(plan, sig=sig, status_msg=label)
        return True

    def _auto_mark_first_hashtag(self):
        tags = _extract_hash_words(self.tags.get("1.0", "end-1c"))
        if not tags:
            self._auto_phase = "idle"
            self._auto_cycle_token = None
            self.set_status(
                f"Otomasyon: {self._auto_sent_count}. mesaj gönderildi ✓ (Hashtag yok, Like/Repost atlandı)"
            )
            self._schedule_auto_next()
            return False
        first_tag = tags[0]
        self._auto_phase = "marking"
        self._sync_auto_ui()
        msg = f"Otomasyon ({self._auto_sent_count}. mesaj): {first_tag} için Like + Repost başlatılıyor..."
        if not self._dispatch_hashtag_mark(first_tag, True, True, status_msg=msg):
            self._auto_phase = "idle"
            self._auto_cycle_token = None
            self._schedule_auto_next()
            return False
        return True

    @staticmethod
    def _validate_batch_input(new_val):
        if new_val == "":
            return True
        return new_val.isdigit() and len(new_val) == 1 and 1 <= int(new_val) <= 5

    def _parse_batch_count(self):
        try:
            raw = (self.var_batch_count.get() or "").strip()
            if not raw:
                return None
            val = int(raw)
            if val >= 1:
                clamped = min(5, val)
                if val > 5:
                    self.var_batch_count.set(str(clamped))
                return clamped
        except Exception:
            pass
        return None

    def _get_batch_count(self):
        val = self._parse_batch_count()
        return val if val is not None else 3

    _BATCH_STEP_DELAY_MS = (4500, 10500)

    def _cancel_batch_timer(self):
        aid = getattr(self, "_batch_after_id", None)
        self._batch_after_id = None
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass

    def _sync_batch_ui(self):
        if not hasattr(self, "batch_info_lbl"):
            return
        t = _THEMES[self.theme]
        st = "disabled" if self._batch_active else "normal"
        try:
            self.batch_chk.config(state="normal")
            self.batch_count_spin.config(state=st)
        except Exception:
            pass
        if hasattr(self, "batch_stop_btn"):
            try:
                self.batch_stop_btn.config(
                    bg=t["danger"], fg="white",
                    activebackground=t["danger"], activeforeground="white",
                )
                if self._batch_active:
                    if not self.batch_stop_btn.winfo_manager():
                        self.batch_stop_btn.pack(side="right", padx=(0, 4))
                elif self.batch_stop_btn.winfo_manager():
                    self.batch_stop_btn.pack_forget()
            except Exception:
                pass
        if self._batch_active:
            step = min(self._batch_total, self._batch_done + 1)
            if self._batch_phase == "waiting":
                verb = "Bekliyor"
            elif self._batch_phase == "sending":
                verb = "Gönderiliyor"
            else:
                verb = "Üretiliyor"
            self.batch_info_lbl.config(
                text=f"{verb} • {step}/{self._batch_total}",
                bg=t["warn_bg"], fg=t["warn_fg"], highlightbackground=t["card_border"],
            )
        else:
            cnt = self._parse_batch_count()
            self.batch_info_lbl.config(
                text=(f"Hazır • {cnt} adet" if cnt else "Hazır"),
                bg=t["pill"], fg=t["muted"], highlightbackground=t["card_border"],
            )
        self._sync_gen_buttons()
        self._set_mark_buttons_state()
        if hasattr(self, "send_btn"):
            try:
                if self.busy or self._batch_active:
                    self.send_btn.config(state="disabled")
                else:
                    self.send_btn.config(state=("normal" if self._plan_ready() else "disabled"))
            except Exception:
                pass

    def _on_batch_count_change(self, event=None):
        cnt = self._parse_batch_count()
        if event is not None and getattr(event, "type", None) == tk.EventType.FocusOut and cnt is None:
            self.var_batch_count.set("1")
        self._sync_batch_ui()
        self._save_state()

    def toggle_batch(self):
        if not self.var_batch.get():
            if self._batch_active:
                self.cancel_batch()
            return
        if self._batch_active or self.busy or self.gen_busy:
            self.var_batch.set(bool(self._batch_active))
            self._sync_batch_ui()
            self.set_status("Mevcut işlem bitmeden Çoklu Mesaj At başlatılamaz.", error=True)
            return
        if self.var_auto.get() or self._auto_phase != "idle":
            self.var_batch.set(False)
            self._sync_batch_ui()
            self.set_status("Çoklu Mesaj At başlatmak için önce Otomatik Mesaj At'ı kapatın.", error=True)
            return
        topic = self.topic.get("1.0", "end-1c").strip()
        if not topic:
            self.var_batch.set(False)
            self._sync_batch_ui()
            self.set_status("Çoklu mesaj için önce Konu alanına kısa bir konu yaz.", error=True)
            return
        cnt = self._parse_batch_count()
        if cnt is None:
            self.var_batch.set(False)
            self._sync_batch_ui()
            self.set_status("Adet kutusuna 1 ile 5 arası sayı girin.", error=True)
            return
        if self._generated_plan_needs_text() and self.var_auto_cloud.get() and not all(self._cloud_msg_config()):
            self.var_batch.set(False)
            self._sync_batch_ui()
            self.set_status("Bulut Model seçili: önce Mesaj Base URL, Model ve API Key alanlarını doldur.", error=True)
            return
        ops_ok, ops_err = self._ops_check()
        if not ops_ok:
            self.var_batch.set(False)
            self._sync_batch_ui()
            self.set_status(ops_err, error=True)
            return
        self.var_batch_count.set(str(cnt))
        self.var_batch.set(True)
        self._cancel_batch_timer()
        self._batch_token += 1
        self._batch_cycle_token = self._batch_token
        self._batch_active = True
        self._batch_total = cnt
        self._batch_done = 0
        self._batch_phase = "idle"
        self._batch_gen_ok = False
        self._save_state()
        self._start_batch_step()

    def _schedule_batch_next(self):
        self._cancel_batch_timer()
        if not self._batch_active or self._batch_cycle_token != self._batch_token:
            return
        lo, hi = self._BATCH_STEP_DELAY_MS
        if hi <= 0:
            self._start_batch_step()
            return
        delay_ms = random.randint(int(lo), int(hi))
        self._batch_phase = "waiting"
        self._sync_batch_ui()
        self.set_status(
            f"Çoklu mesaj ({self._batch_done}/{self._batch_total}) ✓ Doğal bekleme ({delay_ms / 1000:.1f} sn)..."
        )
        tok = self._batch_cycle_token
        self._batch_after_id = self.root.after(delay_ms, lambda t=tok: self._on_batch_wait_done(t))

    def _on_batch_wait_done(self, tok):
        self._batch_after_id = None
        if not self._batch_active or self._batch_cycle_token != self._batch_token or tok != self._batch_token:
            return
        self._start_batch_step()

    def _start_batch_step(self):
        if not self._batch_active or self._batch_cycle_token != self._batch_token:
            return False
        if self.busy or self.gen_busy:
            self._finish_batch(ok=False, msg=f"Çoklu mesaj durdu ({self._batch_done}/{self._batch_total}): Çakışan işlem.")
            return False
        topic = self.topic.get("1.0", "end-1c").strip()
        if not topic:
            self._finish_batch(ok=False, msg=f"Çoklu mesaj durdu ({self._batch_done}/{self._batch_total}): Konu alanı boş.")
            return False
        step = self._batch_done + 1
        self._batch_phase = "generating"
        self._batch_gen_ok = False
        self._sync_batch_ui()
        if not self._generated_plan_needs_text():
            # Yalnızca Like / Repost / Bookmark seçili: metin üretmeye gerek yok.
            self._batch_send_post()
            return True
        eng_lbl = "Bulut Model" if self.var_auto_cloud.get() else "WebGPU"
        if not self._start_auto_gen_job(topic, auto=True, status_msg=f"Çoklu mesaj ({step}/{self._batch_total}): {eng_lbl} üretiyor..."):
            self._finish_batch(ok=False, msg=f"Çoklu mesaj durdu ({self._batch_done}/{self._batch_total}): Üretim başlatılamadı.")
            return False
        return True

    def _batch_send_post(self):
        if not self._batch_active or self._batch_cycle_token != self._batch_token:
            return False
        if self.busy:
            self._finish_batch(ok=False, msg=f"Çoklu mesaj durdu ({self._batch_done}/{self._batch_total}): Gönderi meşgul.")
            return False
        plan, sig, err = self._build_generated_plan()
        if not plan:
            self._finish_batch(ok=False, msg=f"Çoklu mesaj durdu ({self._batch_done}/{self._batch_total}): {err}")
            return False
        step = self._batch_done + 1
        self._batch_phase = "sending"
        self._sync_batch_ui()
        label = ("Yeni gönderi atılıyor..." if plan["post_new"] and not plan["do_link"]
                 else "İşlemler yapılıyor...")
        self._dispatch_send_plan(plan, sig=sig, status_msg=f"Çoklu mesaj ({step}/{self._batch_total}): {label}")
        return True

    def cancel_batch(self):
        if not self._batch_active:
            return
        done_cnt = self._batch_done
        total_cnt = self._batch_total
        phase = self._batch_phase
        self._batch_token += 1
        if phase == "sending":
            msg = (
                f"Çoklu mesaj durduruldu ({done_cnt}/{total_cnt} tamamlandı) — "
                "mevcut gönderim bittikten sonra devam etmeyecek."
            )
        elif phase == "generating":
            if self._yz_cancel_ev is not None:
                self._yz_cancel_ev.set()
            self._yz_gen_token += 1
            self._yz_running = False
            self.gen_busy = False
            msg = (
                f"Çoklu mesaj durduruldu ({done_cnt}/{total_cnt} gönderildi) — "
                "süren üretim iptal edildi."
            )
        else:
            msg = f"Çoklu mesaj kullanıcı tarafından durduruldu ({done_cnt}/{total_cnt} gönderildi)."
        self._finish_batch(ok=False, msg=msg)

    def _finish_batch(self, ok=True, msg=""):
        self._cancel_batch_timer()
        self._batch_active = False
        self._batch_phase = "idle"
        self._batch_cycle_token = None
        self._batch_gen_ok = False
        self.var_batch.set(False)
        self._sync_batch_ui()
        if msg:
            self.set_status(msg, error=(not ok))

    def on_cloud(self):
        if self.gen_busy:
            return
        if self._batch_active:
            self.set_status("Çoklu Mesaj At çalışırken bulut üretimi başlatılamaz; önce Durdur'a basın.", error=True)
            return
        topic = self.topic.get("1.0", "end-1c").strip()
        if not topic:
            self.set_status("Önce Konu alanına kısa bir konu yaz.", error=True)
            return
        self._start_cloud_job(topic, auto=False)

    def _next_angle(self):
        """Üslup açılarını sırayla değiştir: son 8 açı tekrar seçilmez."""
        angles, _, _ = _yz_diversity_catalog()
        return _pick_from_pool(angles, self.used_angles, 8, "net bir tespitle başla ve çağrıyla bitir")

    def _next_structure(self):
        """Mesaj yapı kalıbını sırayla değiştir."""
        _, structures, _ = _yz_diversity_catalog()
        return _pick_from_pool(structures, self.used_structures, 5, "")

    def _next_opening(self):
        """Mesaj açılış kuralını sırayla değiştir."""
        _, _, openings = _yz_diversity_catalog()
        return _pick_from_pool(openings, self.used_openings, 4, "")

    def _get_sashes(self):
        try:
            if hasattr(self, "editor_pane") and self.editor_pane.winfo_height() > 160:
                y0 = self.editor_pane.sash_coord(0)[1]
                y1 = self.editor_pane.sash_coord(1)[1]
                if 0 < y0 < y1:
                    self._saved_sashes = [y0, y1]
                    return [y0, y1]
        except Exception:
            pass
        return self._saved_sashes

    def _apply_sashes(self, sashes):
        try:
            if not sashes or len(sashes) != 2:
                return
            self.editor_pane.update_idletasks()
            h = self.editor_pane.winfo_height()
            if h <= 160:
                return
            y0 = max(78, min(int(sashes[0]), h - 144))
            y1 = max(y0 + 68, min(int(sashes[1]), h - 76))
            self.editor_pane.sash_place(0, 0, y0)
            self.editor_pane.sash_place(1, 0, y1)
            self._saved_sashes = [y0, y1]
        except Exception:
            pass

    def _save_state(self, event=None):
        """Tüm girilen bilgileri state.json'a atomik yaz (uygulama her açılışta geri yükler).
        Önceki dosya her zaman .bak olarak korunur; state yüklenmeden yazılmaz."""
        if not getattr(self, "_loaded", False):
            return   # init sırasında boş form üzerine yazılmasın!
        tmp_path = None
        try:
            if os.path.exists(STATE_FILE):
                try:
                    shutil.copyfile(STATE_FILE, STATE_FILE + ".bak")
                except Exception:
                    pass
            payload = {
                "topic": self.topic.get("1.0", "end-1c"),
                "temperature": self._current_temp(),
                "cloud": {
                    "base_url": self.cloud_url.get(),
                    "api_key": _protect_secret(self.cloud_key.get()),
                    "model": self.cloud_model.get(),
                },
                "image_cloud": {
                    "base_url": self.img_url.get(),
                    "api_key": _protect_secret(self.img_key.get()),
                    "model": self.img_model.get(),
                },
                "ops": {
                    "post_new": self.var_post.get(),
                    "do_link": self.var_link.get(),
                    "link": self.link_entry.get().strip(),
                    "reply": self.var_reply.get(),
                    "quote": self.var_quote.get(),
                    "like": self.var_like.get(),
                    "repost": self.var_repost.get(),
                    "bookmark": self.var_bookmark.get(),
                    "xuy": self.var_xuy.get(),
                    "send_hashtags": bool(self.var_send_hashtags.get()),
                },
                "image": {
                    "enabled": bool(self.var_img.get()),
                    "path": self.image_path,
                    "meta": self.image_meta,
                },
                "auto": {
                    "minutes": self._get_auto_minutes(),
                    "sent_count": int(self._auto_sent_count),
                    "batch_count": self._get_batch_count(),
                    "use_cloud": bool(self.var_auto_cloud.get()),
                },
                "recent_emojis": list(self._recent_emojis[:12]),
                "recent_outputs": [str(x)[:400] for x in self.recent_outputs[-12:] if x],
                "stt_sens": self.var_stt_sens.get(),
                "stt_model": self._current_stt_model_key(),
                "stt_glossary": self.stt_glossary,
                "theme": self.theme,
            }
            ht_marks = dict(self._ht_pending_prefs)
            for k, (vl, vr) in self.ht_vars.items():
                ht_marks[k] = {"like": bool(vl.get()), "repost": bool(vr.get())}
            if ht_marks:
                payload["hashtag_marks"] = ht_marks
            sashes = self._get_sashes()
            if sashes:
                payload["sashes"] = sashes
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=APP_DIR, prefix=".state_", suffix=".tmp", delete=False
            ) as tf:
                tmp_path = tf.name
                json.dump(payload, tf, ensure_ascii=False)
            os.replace(tmp_path, STATE_FILE)
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    def _load_state(self):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            self.img_url.insert(0, DEFAULT_IMAGES_BASE_URL)
            self.img_model.insert(0, IMAGE_MODEL)
            self._loaded = True
            return
        migrated_img_cloud = False
        try:
            if st.get("topic"):
                self.topic.insert("1.0", st["topic"])
            c = st.get("cloud", {})
            t_val = st.get("temperature")
            if t_val is None:
                t_val = c.get("temperature")
            if t_val is not None:
                try:
                    self.var_temp.set(max(0.3, min(1.3, round(float(t_val), 1))))
                except Exception:
                    pass
            if hasattr(self, "temp_val_lbl"):
                self.temp_val_lbl.config(text=f"{self._current_temp():.1f}")
            if c.get("base_url"):
                self.cloud_url.insert(0, c["base_url"])
            if c.get("api_key"):
                self.cloud_key.insert(0, _unprotect_secret(c["api_key"]))
            if c.get("model"):
                self.cloud_model.insert(0, c["model"])
            if "image_cloud" in st and isinstance(st.get("image_cloud"), dict):
                ic = st.get("image_cloud") or {}
                if ic.get("base_url"):
                    self.img_url.insert(0, ic["base_url"])
                if ic.get("api_key"):
                    self.img_key.insert(0, _unprotect_secret(ic["api_key"]))
                if ic.get("model"):
                    self.img_model.insert(0, ic["model"])
            else:
                # İlk çalıştırma / yükseltme: mevcut bulut bağlantısı + mevcut resim modeliyle doldur
                init_img_url = (c.get("base_url") or "").strip() or DEFAULT_IMAGES_BASE_URL
                self.img_url.insert(0, init_img_url)
                if c.get("api_key"):
                    self.img_key.insert(0, _unprotect_secret(c["api_key"]))
                self.img_model.insert(0, IMAGE_MODEL)
                migrated_img_cloud = True
            ops = st.get("ops", {})
            if "post_new" in ops:
                self.var_post.set(bool(ops["post_new"]))
            if "do_link" in ops:
                self.var_link.set(bool(ops["do_link"]))
            if "reply" in ops:
                self.var_reply.set(bool(ops["reply"]))
            if "quote" in ops:
                self.var_quote.set(bool(ops["quote"]))
            if "like" in ops:
                self.var_like.set(bool(ops["like"]))
            if "repost" in ops:
                self.var_repost.set(bool(ops["repost"]))
            if "bookmark" in ops:
                self.var_bookmark.set(bool(ops["bookmark"]))
            if "xuy" in ops:
                self.var_xuy.set(bool(ops["xuy"]))
            if "send_hashtags" in ops:
                self.var_send_hashtags.set(bool(ops["send_hashtags"]))
            self.toggle_send_hashtags()
            saved_link = ops.get("link")
            if isinstance(saved_link, str) and saved_link.strip():
                self.link_entry.delete("0", "end")
                self.link_entry.insert(0, saved_link.strip())
            ht_marks = st.get("hashtag_marks")
            if isinstance(ht_marks, dict):
                self._ht_pending_prefs = {
                    str(k).lower(): v for k, v in ht_marks.items() if isinstance(v, dict)
                }
                for k, (vl, vr) in self.ht_vars.items():
                    pref = self._ht_pending_prefs.get(k)
                    if isinstance(pref, dict):
                        vl.set(bool(pref.get("like", False)))
                        vr.set(bool(pref.get("repost", False)))
            img_st = st.get("image") or {}
            if "enabled" in img_st:
                self.var_img.set(bool(img_st["enabled"]))
            raw_img = (img_st.get("path") or "").strip()
            if _is_valid_image_file(raw_img):
                self.image_path = raw_img
                self.image_meta = img_st.get("meta") or f"Dosya: {os.path.basename(raw_img)}"
            self.toggle_link()
            self.toggle_img()
            sashes = st.get("sashes")
            if isinstance(sashes, list) and len(sashes) == 2:
                self._saved_sashes = [int(sashes[0]), int(sashes[1])]
                self.root.after(80, lambda s=self._saved_sashes: self._apply_sashes(s))
            stt_sens = st.get("stt_sens")
            if stt_sens in _STT_SENS_LABELS:
                self.var_stt_sens.set(stt_sens)
            stt_model = st.get("stt_model")
            if stt_model in _STT_MODEL_KEYS:
                self.var_stt_model.set(_STT_MODEL_KEYS[stt_model])
                self._stt_active_model_key = stt_model
                self.stt_controller.set_model(stt_model)
            stt_gloss = st.get("stt_glossary")
            if isinstance(stt_gloss, str):
                self.stt_glossary = stt_gloss
            self._sync_stt_context()
            auto_st = st.get("auto") or {}
            if isinstance(auto_st, dict):
                try:
                    m_val = int(auto_st.get("minutes", 10))
                    if 1 <= m_val <= 1440:
                        self.var_auto_min.set(str(m_val))
                except Exception:
                    pass
                try:
                    self._auto_sent_count = max(0, int(auto_st.get("sent_count", 0)))
                except Exception:
                    pass
                try:
                    b_val = int(auto_st.get("batch_count", 3))
                    if 1 <= b_val <= 5:
                        self.var_batch_count.set(str(b_val))
                except Exception:
                    pass
                if "use_cloud" in auto_st:
                    self.var_auto_cloud.set(bool(auto_st.get("use_cloud")))
            rec_em = st.get("recent_emojis")
            if isinstance(rec_em, list):
                cleaned_em = [str(e) for e in rec_em if isinstance(e, str) and e][:12]
                if cleaned_em:
                    self._recent_emojis = cleaned_em
            rec_out = st.get("recent_outputs")
            if isinstance(rec_out, list):
                self.recent_outputs = [str(x).strip()[:400] for x in rec_out if isinstance(x, str) and x.strip()][-15:]
            if st.get("theme") in _THEMES:
                self.theme = st["theme"]
        except Exception:
            pass
        finally:
            self._loaded = True   # yükleme bitti; artık kayıt açılabilir
            if migrated_img_cloud:
                self._save_state()

    def _drain_queue_for_state(self):
        """Kapanış öncesinde kuyrukta kalmış ve state.json'a yazılacak son çıktıları
        (görsel yolu/meta, recent_outputs, otomatik gönderim sayacı) yeni iş/zamanlayıcı
        başlatmadan güvenli biçimde işler."""
        while True:
            try:
                item = self.q.get_nowait()
            except queue.Empty:
                break
            try:
                if not isinstance(item, (tuple, list)) or len(item) < 2:
                    continue
                kind = item[0]
                if kind == "__img_ready__":
                    res = item[1] if isinstance(item[1], dict) else {}
                    path = res.get("path") or ""
                    if path:
                        self.var_img.set(True)
                        self.image_path = path
                        if res.get("prompt"):
                            self.recent_image_prompts.append(res["prompt"])
                            while len(self.recent_image_prompts) > 8:
                                self.recent_image_prompts.pop(0)
                        size = res.get("size")
                        sz = f" • {size[0]}×{size[1]}" if (isinstance(size, (tuple, list)) and len(size) >= 2) else ""
                        ratio_txt = res.get("aspect_ratio") or "?"
                        model_txt = res.get("model") or IMAGE_MODEL
                        self.image_meta = f"YZ ({ratio_txt}{sz}) • {model_txt}"
                elif kind == "__yz_text__":
                    text_tok = item[2] if len(item) > 2 else None
                    if text_tok is not None and text_tok != self._yz_gen_token:
                        continue
                    txt = (item[1] or "").strip()
                    if txt:
                        self.recent_outputs.append(txt)
                        while len(self.recent_outputs) > 15:
                            self.recent_outputs.pop(0)
                elif kind == "__done__":
                    if (
                        item[1]
                        and self._auto_phase == "sending"
                        and self._auto_cycle_token == self._auto_token
                        and self.var_auto.get()
                    ):
                        self._auto_sent_count += 1
            except Exception:
                pass

    def _on_close(self):
        self._closing = True
        if getattr(self, "_poll_after_id", None) is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None
        self._drain_queue_for_state()
        self._close_emoji_picker()
        self._cancel_auto_timer()
        self._cancel_batch_timer()
        self._auto_token += 1
        self._auto_cycle_token = None
        self._auto_phase = "idle"
        self.var_auto.set(False)
        self._batch_token += 1
        self._batch_cycle_token = None
        self._batch_active = False
        self._batch_phase = "idle"
        self.var_batch.set(False)
        if self._yz_cancel_ev is not None:
            self._yz_cancel_ev.set()
        self._yz_gen_token += 1
        self._yz_running = False
        self._stt_cancel = True
        self._stt_accept_text = False
        self._stt_run_id += 1
        try:
            self.stt_controller.abort()
        except Exception:
            pass
        try:
            if self._stt_perm_win is not None and self._stt_perm_win.winfo_exists():
                self._stt_perm_win.destroy()
        except Exception:
            pass
        try:
            if self._stt_dict_win is not None and self._stt_dict_win.winfo_exists():
                self._stt_dict_win.destroy()
        except Exception:
            pass
        self._save_state()
        try:
            _stats_sync.close(wait_timeout=0.35)
        except Exception:
            pass
        self.root.destroy()

    # --- Türkçe STT (tam bağımsız yerel sesle yazım)

    def _is_stale_stt(self, run_id):
        return self._stt_cancel or (run_id is not None and run_id != self._stt_run_id)

    def _refresh_stt_devices(self, initial=False):
        devs = list_input_devices()
        self._stt_devices = devs
        menu = self.mic_dev_menu["menu"]
        menu.delete(0, "end")
        t = _THEMES[self.theme]
        menu.config(
            bg=t["card"], fg=t["fg"],
            activebackground=t["primary"], activeforeground="white",
        )
        if not devs:
            self.var_stt_dev.set("Mikrofon bulunamadı")
            self._stt_device_index = None
            menu.add_command(label="Mikrofon bulunamadı", state="disabled")
            if not initial:
                self.mic_status.config(text="Mikrofon bulunamadı", fg=t["danger"])
                self.set_status("Bilgisayarda kullanılabilir bir mikrofon cihazı bulunamadı.", error=True)
            return

        chosen = devs[0]
        if self._stt_device_index is not None:
            for d in devs:
                if d["index"] == self._stt_device_index:
                    chosen = d
                    break
        self._stt_device_index = chosen["index"]
        self.var_stt_dev.set(chosen["label"])
        for d in devs:
            lbl = d["label"]
            menu.add_command(label=lbl, command=lambda v=lbl: self._select_stt_device(v))
        if not initial:
            self.set_status(f"Mikrofon listesi güncellendi ({len(devs)} cihaz) — aktif: {chosen['name']}.")

    def _select_stt_device(self, label):
        t = _THEMES[self.theme]
        self.var_stt_dev.set(label)
        chosen = None
        for d in self._stt_devices:
            if d["label"] == label:
                chosen = d
                break
        if chosen is None:
            return
        self._stt_device_index = chosen["index"]
        if self.stt_state in ("loading", "listening"):
            sens = _STT_SENS_LABELS.get(self.var_stt_sens.get(), "normal")
            self._stt_active_model_key = self._current_stt_model_key()
            self._sync_stt_context()
            self._stt_cancel = True
            self.stt_controller.abort()
            self._stt_run_id += 1
            rid = self._stt_run_id
            self.stt_state = "loading"
            self._stt_cancel = False
            self._stt_accept_text = True
            self._update_mic_ui()
            self._update_mic_meter(0.0, active=True)
            self.mic_status.config(text="Mikrofon değiştiriliyor...", fg=t["warn_fg"])
            self.set_status(f"Mikrofon değiştirildi: {chosen['name']} — dinleme yeniden başlatılıyor...")
            threading.Thread(target=self._stt_start_bg, args=(sens, rid), daemon=True).start()
        else:
            self.mic_status.config(text=f"Seçili: {chosen['name'][:30]}", fg=t["muted"])
            self.set_status(f"Mikrofon seçildi: {chosen['name']}")

    def _ask_stt_permission(self):
        """Sesle yazım öncesi uygulamanın kendi arayüzünde mikrofon izni ve cihaz seçimi sor."""
        self._refresh_stt_devices(initial=True)
        devs = self._stt_devices
        if not devs:
            self.set_status("Bilgisayarda kullanılabilir bir mikrofon cihazı bulunamadı.", error=True)
            self.mic_status.config(text="Mikrofon bulunamadı", fg=_THEMES[self.theme]["danger"])
            return False

        t = _THEMES[self.theme]
        win = tk.Toplevel(self.root)
        win.title("Mikrofon İzni")
        win.configure(bg=t["bg"])
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()
        self._stt_perm_win = win

        card = tk.Frame(
            win, bg=t["card"], highlightbackground=t["card_border"],
            highlightthickness=1, bd=0, padx=16, pady=14,
        )
        card.pack(fill="both", expand=True, padx=12, pady=12)

        tk.Label(
            card, text="🎙 Mikrofon Erişim İzni", bg=t["card"], fg=t["fg"],
            font=("Segoe UI", 11, "bold"), anchor="w",
        ).pack(fill="x")
        tk.Label(
            card,
            text=(
                "X Poster sesle yazım için mikrofonunuzu kullanmak istiyor.\n"
                "Ses tanıma tamamen yerel olarak bu uygulamada çalışır; mikrofonu istediğiniz zaman ana ekrandan değiştirebilirsiniz."
            ),
            bg=t["card"], fg=t["muted"], font=("Segoe UI", 9),
            justify="left", anchor="w", wraplength=380,
        ).pack(fill="x", pady=(6, 10))

        labels = [d["label"] for d in devs]
        cur_lbl = self.var_stt_dev.get()
        sel_var = tk.StringVar(value=(cur_lbl if cur_lbl in labels else labels[0]))
        tk.Label(card, text="Mikrofon Cihazı:", bg=t["card"], fg=t["fg"], font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        opt = tk.OptionMenu(card, sel_var, *labels)
        opt.config(
            bg=t["sub"], fg=t["fg"], activebackground=t["pill"], activeforeground=t["fg"],
            highlightbackground=t["input_border"], highlightthickness=1, relief="flat", bd=0,
            font=("Segoe UI", 9), anchor="w",
        )
        opt["menu"].config(
            bg=t["card"], fg=t["fg"], activebackground=t["primary"], activeforeground="white",
        )
        opt.pack(fill="x", pady=(3, 12))

        res = {"ok": False}

        def on_allow():
            chosen = sel_var.get()
            idx = devs[0]["index"]
            for d in devs:
                if d["label"] == chosen:
                    idx = d["index"]
                    break
            self._stt_device_index = idx
            self.var_stt_dev.set(chosen)
            res["ok"] = True
            win.destroy()

        def on_deny():
            res["ok"] = False
            win.destroy()

        btns = tk.Frame(card, bg=t["card"])
        btns.pack(fill="x")
        deny_btn = tk.Button(
            btns, text="İptal", command=on_deny,
            bg=t["btn_sec_bg"], fg=t["btn_sec_fg"], relief="flat", bd=0,
            activebackground=t["btn_sec_hover"], activeforeground=t["btn_sec_fg"],
            highlightthickness=1, highlightbackground=t["card_border"],
            font=("Segoe UI", 9, "bold"), cursor="hand2", padx=12, pady=4,
        )
        deny_btn.pack(side="right", padx=(8, 0))
        allow_btn = tk.Button(
            btns, text="İzin Ver ve Başlat", command=on_allow,
            bg=t["primary"], fg="white", relief="flat", bd=0,
            activebackground=t["primary_hover"], activeforeground="white",
            font=("Segoe UI", 9, "bold"), cursor="hand2", padx=14, pady=4,
        )
        allow_btn.pack(side="right")

        win.protocol("WM_DELETE_WINDOW", on_deny)
        win.bind("<Escape>", lambda _e: on_deny())
        win.bind("<Return>", lambda _e: on_allow())
        win.update_idletasks()
        try:
            px = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - win.winfo_reqwidth()) // 2)
            py = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - win.winfo_reqheight()) // 2)
            win.geometry(f"+{px}+{py}")
        except Exception:
            pass
        allow_btn.focus_set()
        try:
            self.root.wait_window(win)
        finally:
            self._stt_perm_win = None
        return res["ok"]

    def _update_mic_ui(self):
        t = _THEMES[self.theme]
        st = self.stt_state
        styles = {
            "idle": ("🎤 Sesle Yaz", t["primary"], "white", t["primary_hover"], "white", "normal"),
            "loading": ("⏳ Hazırlanıyor (İptal)", t["warn_bg"], t["warn_fg"], t["warn_bg"], t["warn_fg"], "normal"),
            "listening": ("⏹ Dinliyor (Durdur)", t["danger"], "white", t["danger"], "white", "normal"),
            "stopping": ("⏳ Yazılıyor...", t["pill"], t["muted"], t["pill"], t["muted"], "normal"),
        }
        txt, bg, fg, abg, afg, btn_state = styles.get(st, styles["idle"])
        self.mic_btn.config(text=txt, bg=bg, fg=fg, activebackground=abg, activeforeground=afg, state=btn_state)

    def _append_dictated_text(self, piece):
        t = (piece or "").strip()
        if not t:
            return
        cur = self.text.get("1.0", "end-1c")
        sep = " " if (cur and not cur[-1].isspace()) else ""
        anchor = self.text.index("end-1c")
        self.text.insert("end-1c", sep + t)
        if self._fmt_bold or self._fmt_italic:
            text_start = self.text.index(f"{anchor}+{len(sep)}c")
            text_end = self.text.index("end-1c")
            self._apply_span_format(text_start, text_end, self._fmt_bold, self._fmt_italic)
        self.text.see("end")
        self.update_count()

    def _on_stt_event(self, data):
        self.q.put(("__stt_event__", data))

    def _update_mic_meter(self, level=0.0, threshold=0.0012, speaking=False, active=True):
        self._last_meter = (level, threshold, speaking, active)
        t = _THEMES[self.theme]
        try:
            w = max(40, self.mic_meter.winfo_width() or int(self.mic_meter["width"]))
            h = max(10, self.mic_meter.winfo_height() or int(self.mic_meter["height"]))
            if not active:
                self.mic_meter.coords(self._meter_fill, 0, 0, 0, h)
                self.mic_meter.itemconfig(self._meter_fill, fill=t["meter_idle"])
                self.mic_meter.coords(self._meter_thr, -10, 0, -10, h)
                return
            lvl = max(float(level or 0.0), 1e-4)
            pct = max(0.0, min(1.0, (math.log10(lvl) + 4.0) / 3.3)) if (level or 0.0) > 0 else 0.0
            thr = max(float(threshold or 0.0012), 1e-4)
            thr_pct = max(0.0, min(1.0, (math.log10(thr) + 4.0) / 3.3))
            fill = t["ok"] if speaking else (t["meter_low"] if (level or 0.0) > 0 else t["meter_idle"])
            self.mic_meter.coords(self._meter_fill, 0, 0, int(round(pct * w)), h)
            self.mic_meter.itemconfig(self._meter_fill, fill=fill)
            tx = int(round(thr_pct * w))
            self.mic_meter.coords(self._meter_thr, tx, 0, tx, h)
            self.mic_meter.itemconfig(self._meter_thr, fill=t["danger"])
        except Exception:
            pass

    def _handle_stt_event(self, ev):
        if not isinstance(ev, dict):
            return
        ev_sid = ev.get("sid")
        if ev_sid is not None and ev_sid != self._stt_run_id:
            return
        t = _THEMES[self.theme]
        kind = ev.get("type")
        if kind == "listening":
            if self._stt_cancel:
                return
            self.stt_state = "listening"
            self._stt_accept_text = True
            self._update_mic_ui()
            self._update_mic_meter(0.0, active=True)
            dev = ev.get("device") or ""
            badge = f" ({dev})" if dev else ""
            self.mic_status.config(text=f"● Dinliyorum{badge} — konuşun", fg=t["danger"])
            self.set_status(f"Mikrofon açık ✓{badge} Konuşun — cümleler mesaj kutusuna canlı yazılır.")
        elif kind == "done":
            self.stt_state = "idle"
            self._stt_cancel = False
            self._stt_accept_text = False
            self._update_mic_ui()
            self._update_mic_meter(0.0, active=False)
            err = ev.get("error")
            if ev.get("ok"):
                self.mic_status.config(text="Türkçe STT • hazır", fg=t["ok"])
                self.set_status("Sesli yazım tamamlandı ✓ Gönder'e basabilir veya düzenleyebilirsin.")
            elif err:
                self._stt_perm_granted = False
                self.mic_status.config(text=err[:54], fg=t["danger"])
                self.set_status(err, error=True)
            else:
                self.mic_status.config(text="Türkçe STT • iptal edildi", fg=t["muted"])
                self.set_status("Sesli yazım iptal edildi.")
        elif kind == "level":
            if self.stt_state in ("listening", "stopping"):
                self._update_mic_meter(
                    ev.get("level", 0.0),
                    ev.get("threshold", 0.0012),
                    bool(ev.get("speaking", False)),
                    active=True,
                )
        elif kind == "text":
            if self._stt_accept_text:
                self._append_dictated_text(ev.get("text"))
                if self.stt_state == "listening":
                    self.mic_status.config(text="● Dinliyorum — yazıldı ✓", fg=t["ok"])
        elif kind == "progress":
            msg = (ev.get("message") or "").strip()
            if msg:
                self.mic_status.config(text=msg[:54], fg=t["warn_fg"])
                self.set_status(f"STT: {msg}")
        elif kind == "state":
            st = ev.get("state")
            if st == "speech" and self.stt_state == "listening":
                self.mic_status.config(text="🎙 Konuşma algılandı...", fg=t["ok"])
            elif st == "transcribing" and self.stt_state in ("listening", "stopping"):
                self.mic_status.config(text="✍ Yazıya dökülüyor...", fg=t["primary"])
            elif st == "listening" and self.stt_state == "listening":
                self.mic_status.config(text="● Dinliyorum — konuşun", fg=t["danger"])
            elif st in ("no_signal", "muted") and self.stt_state == "listening":
                self.mic_status.config(text="⚠ Ses gelmiyor — mikrofonu kontrol et", fg=t["warn_fg"])
                self.set_status(ev.get("detail") or "Mikrofondan ses verisi gelmiyor.", error=True)
        elif kind == "error":
            msg = (ev.get("message") or "STT hatası").strip()
            self.mic_status.config(text=msg[:42], fg=t["danger"])
            self.set_status(f"STT hatası: {msg}", error=True)

    def _current_stt_model_key(self):
        lbl = self.var_stt_model.get() if hasattr(self, "var_stt_model") else ""
        return _STT_MODEL_LABELS.get(lbl, _DEFAULT_STT_MODEL)

    def _sync_stt_context(self):
        try:
            topic = self.topic.get("1.0", "end-1c") if hasattr(self, "topic") else ""
            tags = self.tags.get("1.0", "end-1c") if hasattr(self, "tags") else ""
            self.stt_controller.set_context(
                topic=topic,
                tags=tags,
                glossary_text=self.stt_glossary,
            )
        except Exception:
            pass

    def _on_stt_model_change(self, _val=None):
        t = _THEMES[self.theme]
        mkey = self._current_stt_model_key()
        self._stt_active_model_key = mkey
        spec = _STT_MODELS.get(mkey, _STT_MODELS[_DEFAULT_STT_MODEL])
        self.stt_controller.set_model(mkey)
        self._save_state()
        if self.stt_state in ("loading", "listening"):
            sens = _STT_SENS_LABELS.get(self.var_stt_sens.get(), "normal")
            self._stt_active_model_key = self._current_stt_model_key()
            self._sync_stt_context()
            self._stt_cancel = True
            self.stt_controller.abort()
            self._stt_run_id += 1
            rid = self._stt_run_id
            self.stt_state = "loading"
            self._stt_cancel = False
            self._stt_accept_text = True
            self._update_mic_ui()
            self._update_mic_meter(0.0, active=True)
            self.mic_status.config(text=f"{spec['label']} yükleniyor...", fg=t["warn_fg"])
            self.set_status(f"STT modeli değiştirildi: {spec['desc']} — yeniden başlatılıyor...")
            threading.Thread(target=self._stt_start_bg, args=(sens, rid), daemon=True).start()
        else:
            cached = self.stt_controller.is_model_cached(mkey)
            extra = " (yerelde hazır)" if cached else f" (ilk kullanımda {spec['size_hint']} indirilir)"
            self.mic_status.config(text=f"Model: {spec['label']}", fg=t["muted"])
            self.set_status(f"STT modeli: {spec['desc']}{extra}.")

    def open_stt_glossary_dialog(self):
        """Kişisel kelime düzeltme kuralları (yanlış = doğru) ve Whisper hotword sözlüğünü düzenle."""
        try:
            if self._stt_dict_win is not None and self._stt_dict_win.winfo_exists():
                self._stt_dict_win.lift()
                return self._stt_dict_win
        except Exception:
            pass
        t = _THEMES[self.theme]
        win = tk.Toplevel(self.root)
        win.title("STT Türkçe Kelime Sözlüğü")
        win.configure(bg=t["bg"])
        win.geometry("460x340")
        win.minsize(380, 260)
        win.transient(self.root)
        self._stt_dict_win = win

        card = tk.Frame(
            win, bg=t["card"], highlightbackground=t["card_border"],
            highlightthickness=1, bd=0, padx=14, pady=12,
        )
        card.pack(fill="both", expand=True, padx=10, pady=10)

        tk.Label(
            card, text="📖 Kişisel STT Kelime Sözlüğü", bg=t["card"], fg=t["fg"],
            font=("Segoe UI", 10, "bold"), anchor="w",
        ).pack(fill="x")
        tk.Label(
            card,
            text=(
                "Her satıra bir kural veya özel kelime yazın:\n"
                "• yanlış kelime = doğru kelime  →  diktede otomatik değiştirilir\n"
                "• Özel İsim / Kısaltma  →  Whisper öncelikli kelime (hotword) olur"
            ),
            bg=t["card"], fg=t["muted"], font=("Segoe UI", 8),
            justify="left", anchor="w", wraplength=410,
        ).pack(fill="x", pady=(4, 8))

        ed = scrolledtext.ScrolledText(
            card, height=9, wrap="word", font=("Segoe UI", 9),
            undo=True, relief="flat", bd=0, highlightthickness=1, padx=6, pady=4,
            bg=t["sub"], fg=t["fg"], insertbackground=t["fg"],
            selectbackground=t["sel_bg"], selectforeground=t["sel_fg"],
            highlightbackground=t["input_border"], highlightcolor=t["primary"],
        )
        ed.pack(fill="both", expand=True)
        if self.stt_glossary:
            ed.insert("1.0", self.stt_glossary)
        self._attach_context_menu(ed)

        def _on_save():
            self.stt_glossary = ed.get("1.0", "end-1c").strip()
            self._save_state()
            self._sync_stt_context()
            rules, terms = parse_stt_glossary(self.stt_glossary)
            self.set_status(f"STT sözlüğü kaydedildi ✓ ({len(rules)} düzeltme kuralı, {len(terms)} öncelikli kelime)")
            win.destroy()

        def _on_close_dlg():
            win.destroy()

        btns = tk.Frame(card, bg=t["card"])
        btns.pack(fill="x", pady=(8, 0))
        tk.Button(
            btns, text="İptal", command=_on_close_dlg,
            bg=t["btn_sec_bg"], fg=t["btn_sec_fg"], relief="flat", bd=0,
            activebackground=t["btn_sec_hover"], activeforeground=t["btn_sec_fg"],
            highlightthickness=1, highlightbackground=t["card_border"],
            font=("Segoe UI", 9, "bold"), cursor="hand2", padx=12, pady=4,
        ).pack(side="right", padx=(8, 0))
        tk.Button(
            btns, text="Kaydet", command=_on_save,
            bg=t["primary"], fg="white", relief="flat", bd=0,
            activebackground=t["primary_hover"], activeforeground="white",
            font=("Segoe UI", 9, "bold"), cursor="hand2", padx=14, pady=4,
        ).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", _on_close_dlg)
        win.bind("<Escape>", lambda _e: _on_close_dlg())
        win._editor = ed
        win._save_fn = _on_save
        ed.focus_set()
        return win

    def on_fix_stt_spelling(self):
        """Mesaj kutusundaki dikte metnine sözlük düzeltmesi + (varsa Bulut ile) Türkçe imla düzeltmesi uygula."""
        if self.gen_busy:
            return
        if self._batch_active:
            self.set_status("Çoklu Mesaj At çalışırken imla düzeltme başlatılamaz; önce Durdur'a basın.", error=True)
            return
        raw_msg = self.text.get("1.0", "end-1c").strip()
        if not raw_msg:
            self.set_status("Düzeltilecek metin yok — önce mesaj yaz veya sesle dikte et.", error=True)
            return

        rules, terms = parse_stt_glossary(self.stt_glossary)
        local_fixed = normalize_turkish_dictation(apply_stt_replacements(raw_msg, rules))

        base = self.cloud_url.get().strip()
        key = self.cloud_key.get().strip()
        model = self.cloud_model.get().strip()
        if not (base and key and model):
            if local_fixed and local_fixed != raw_msg:
                try:
                    self.text.edit_separator()
                    self.text.configure(autoseparators=False)
                    self.text.delete("1.0", "end-1c")
                    self.text.insert("1.0", local_fixed)
                    self.text.configure(autoseparators=True)
                    self.text.edit_separator()
                except Exception:
                    self.text.delete("1.0", "end")
                    self.text.insert("1.0", local_fixed)
                self.update_count()
                self.set_status("Sözlük ve Türkçe noktalama düzeltmesi uygulandı ✓ (geri almak için Ctrl+Z)")
            else:
                self.set_status("Sözlük/noktalama kontrol edildi ✓ (bağlamsal YZ düzeltmesi için Bulut Model girin)")
            return

        topic = self.topic.get("1.0", "end-1c").strip()
        tags = self._yz_tags()
        self.gen_busy = True
        self._sync_gen_buttons()
        self.set_status("Türkçe imla ve kelime düzeltmesi yapılıyor...")
        threading.Thread(
            target=self._proofread_dictation_bg,
            args=(local_fixed, topic, tags, rules, terms, base, key, model),
            daemon=True,
        ).start()

    def _proofread_dictation_bg(self, text_in, topic, tags, rules, terms, base, key, model):
        log = self._ui_log
        try:
            parts = []
            if topic:
                parts.append("Konu bağlamı: " + topic[:320])
            if tags:
                parts.append("Hashtag/özel terimler: " + tags[:180])
            if terms:
                parts.append("Doğru yazım terimleri: " + ", ".join(terms[:20]))
            parts.append("Düzeltilecek dikte metni:\n" + text_in)
            user_prompt = "\n".join(parts)
            raw = _cloud_chat(base, key, model, _STT_PROOFREAD_SYSTEM, user_prompt, timeout=45, temperature=0.15)
            cleaned = _clean_yz(raw, limit=max(800, len(text_in) + 200))
            if not cleaned:
                raise RuntimeError("düzeltme çıktısı boş döndü")
            cleaned = normalize_turkish_dictation(apply_stt_replacements(cleaned, rules))
            self.q.put(("__fix_text__", cleaned))
        except Exception as e:
            traceback.print_exc()
            log(f"İmla düzeltme hatası: {e}", error=True)
        finally:
            self.q.put(("__fix_done__", True))

    def _on_stt_sens_change(self, _val=None):
        self._save_state()
        sens = _STT_SENS_LABELS.get(self.var_stt_sens.get(), "normal")
        self.stt_controller.set_sensitivity(sens)

    def on_stt_toggle(self):
        t = _THEMES[self.theme]
        if self.stt_state == "idle":
            if not self._stt_perm_granted:
                if not self._ask_stt_permission():
                    self.mic_status.config(text="Mikrofon izni verilmedi", fg=t["muted"])
                    self.set_status("Mikrofon izni verilmedi.", error=True)
                    return
                self._stt_perm_granted = True
            sens = _STT_SENS_LABELS.get(self.var_stt_sens.get(), "normal")
            self._stt_active_model_key = self._current_stt_model_key()
            self._sync_stt_context()
            self._stt_run_id += 1
            rid = self._stt_run_id
            self.stt_state = "loading"
            self._stt_cancel = False
            self._stt_accept_text = True
            self._update_mic_ui()
            self.mic_status.config(text="STT hazırlanıyor...", fg=t["warn_fg"])
            self.set_status("Yerel Türkçe ses tanıma (STT) hazırlanıyor...")
            threading.Thread(target=self._stt_start_bg, args=(sens, rid), daemon=True).start()
        elif self.stt_state in ("loading", "stopping"):
            was_loading = (self.stt_state == "loading")
            self._stt_cancel = True
            self._stt_accept_text = False
            self._stt_run_id += 1
            try:
                self.stt_controller.abort()
            except Exception:
                pass
            self.stt_state = "idle"
            self._update_mic_ui()
            self._update_mic_meter(0.0, active=False)
            msg = "İptal edildi • tekrar basabilirsin" if was_loading else "Durduruldu • hazır"
            self.mic_status.config(text=msg, fg=t["muted"])
            self.set_status("STT iptal edildi — tekrar başlatabilirsin." if was_loading else "Sesli yazım durduruldu.")
        elif self.stt_state == "listening":
            rid = self._stt_run_id
            self.stt_state = "stopping"
            self._update_mic_ui()
            self.mic_status.config(text="Son cümle yazılıyor...", fg=t["primary"])
            self.set_status("Mikrofon kapatılıyor, kalan ses yazıya dökülüyor...")
            threading.Thread(target=self._stt_stop_bg, kwargs={"run_id": rid}, daemon=True).start()

    def _stt_start_bg(self, sens, run_id=None):
        if run_id is None:
            run_id = self._stt_run_id
        mkey = getattr(self, "_stt_active_model_key", _DEFAULT_STT_MODEL)
        dev_idx = getattr(self, "_stt_device_index", None)
        try:
            self.stt_controller.start(
                run_id=run_id,
                sens=sens,
                device_index=dev_idx,
                is_stale=lambda: self._is_stale_stt(run_id),
                model_key=mkey,
            )
        except Exception as e:
            if not self._is_stale_stt(run_id):
                self._on_stt_event({
                    "type": "done", "ok": False, "cancelled": False,
                    "sid": run_id, "error": f"STT başlatılamadı: {e}",
                })

    def _stt_stop_bg(self, quiet=False, run_id=None):
        if run_id is not None and run_id != self._stt_run_id:
            return
        self.stt_controller.stop(run_id=run_id)

    def img_generate(self, key, base, model, message, ratio, style="", focus="",
                     env="", metaphor="", avoid_scenes="", prompt_model=""):
        log = self._ui_log
        ok = False
        try:
            img_model = (model or "").strip() or IMAGE_MODEL
            prompt = _translate_message_to_image_prompt(
                message, key, base_url=base, model=prompt_model, style=style, focus=focus,
                log=log, env=env, metaphor=metaphor, avoid_scenes=avoid_scenes,
            )
            log(f"YZ görsel üretiyor ({ratio}): {prompt[:90]}...")
            res = _generate_cloud_image(key, prompt, ratio, base_url=base, model=img_model)
            res_out = dict(res)
            res_out["prompt"] = prompt[:160]
            self.q.put(("__img_ready__", res_out))
            track_counter(COUNTER_IMAGE)
            log(f"YZ görsel hazır ✓ ({res['aspect_ratio']})")
            ok = True
        except Exception as e:
            traceback.print_exc()
            log(f"YZ görsel hatası: {e}", error=True)
        finally:
            self.q.put(("__img_done__", ok))

    def yz_generate(self, topic, tags, angle, cap, note, temp=1.0, focus="", avoid="",
                    keywords="", structure="", opening="", recent=None):
        log = self._ui_log
        raw_ctx = getattr(self, "_pending_gen_ctx", None) or {}
        cancel_ev = raw_ctx.get("cancel_ev")
        gen_token = raw_ctx.get("gen_token")

        def is_cancelled():
            return bool(cancel_ev is not None and cancel_ev.is_set())

        def done(ok):
            if gen_token is not None:
                self.q.put(("__yz_done__", ok, gen_token))
            else:
                self.q.put(("__yz_done__", ok))

        ok = False
        try:
            kw, struct, opener, rec = self._pop_gen_ctx(keywords, structure, opening, recent)
            if is_cancelled():
                raise _SttCancelled()
            if not ensure_chrome(log):
                return
            if is_cancelled():
                raise _SttCancelled()
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(CDP_URL)
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                try:
                    tab = _ensure_model_tab(context, log, cancel_cb=is_cancelled)
                except TypeError:
                    tab = _ensure_model_tab(context, log)
                if is_cancelled():
                    raise _SttCancelled()
                log(f"WebGPU cümle üretiyor (sıcaklık {temp:.1f})...")

                def _run_webgpu_once(cur_angle, cur_struct, cur_open, cur_avoid, cur_temp):
                    if is_cancelled():
                        raise _SttCancelled()
                    cand = tab.evaluate(
                        "([t, g, a, c, n, temp, f, av, kw, st, op]) => "
                        "window.generate(t, g, a, c, n, temp, f, av, kw, st, op)",
                        [topic, tags, cur_angle, cap, note, cur_temp,
                         focus, cur_avoid, kw, cur_struct, cur_open],
                    )
                    if is_cancelled():
                        raise _SttCancelled()
                    return _clean_yz(cand, cap, max_words=MESSAGE_MAX_WORDS)

                out = _generate_with_diversity(
                    _run_webgpu_once, angle, struct, opener, avoid, temp, rec,
                    _yz_diversity_catalog(), log,
                )
                if is_cancelled():
                    raise _SttCancelled()
                if not out or len(out) < 10:
                    raise RuntimeError("model kullanılabilir bir metin üretmedi")
                if gen_token is not None:
                    self.q.put(("__yz_text__", out, gen_token))
                else:
                    self.q.put(("__yz_text__", out))
                track_counter(COUNTER_AI_MSG)
                log("WebGPU üretimi tamam ✓")
                ok = True
        except _SttCancelled:
            log("WebGPU işlemi iptal edildi.")
        except Exception as e:
            traceback.print_exc()
            log(f"WebGPU hatası: {e}", error=True)
        finally:
            done(ok)

    def cloud_generate(self, topic, tags, angle, cap, note, base, key, model,
                       temp=1.0, focus="", avoid="", keywords="", structure="", opening="", recent=None):
        log = self._ui_log
        raw_ctx = getattr(self, "_pending_gen_ctx", None) or {}
        cancel_ev = raw_ctx.get("cancel_ev")
        gen_token = raw_ctx.get("gen_token")

        def is_cancelled():
            return bool(cancel_ev is not None and cancel_ev.is_set())

        def done(ok):
            if gen_token is not None:
                self.q.put(("__yz_done__", ok, gen_token))
            else:
                self.q.put(("__yz_done__", ok))

        ok = False
        try:
            kw, struct, opener, rec = self._pop_gen_ctx(keywords, structure, opening, recent)
            if is_cancelled():
                raise _SttCancelled()
            system, _ = _yz_prompts()
            if not system:
                raise RuntimeError("prompt.json okunamadı")
            log(f"Bulut modeli çağrılıyor (sıcaklık {temp:.1f})...")
            last_raw = {"v": ""}

            def _run_cloud_once(cur_angle, cur_struct, cur_open, cur_avoid, cur_temp):
                if is_cancelled():
                    raise _SttCancelled()
                user = _build_yz_user_prompt(
                    topic, tags, cur_angle, cap, note, focus, cur_avoid,
                    keywords=kw, structure=cur_struct, opening=cur_open,
                    max_words=MESSAGE_MAX_WORDS,
                )
                raw = _cloud_chat(base, key, model, system, user, temperature=cur_temp)
                if is_cancelled():
                    raise _SttCancelled()
                last_raw["v"] = raw
                return _clean_yz(raw, cap, max_words=MESSAGE_MAX_WORDS)

            out = _generate_with_diversity(
                _run_cloud_once, angle, struct, opener, avoid, temp, rec,
                _yz_diversity_catalog(), log,
            )
            if is_cancelled():
                raise _SttCancelled()
            if not out or len(out) < 10:
                raise RuntimeError("çıktı temizlendikten sonra boş kaldı; ham çıktı: " + repr(last_raw["v"][:150]))
            if gen_token is not None:
                self.q.put(("__yz_text__", out, gen_token))
            else:
                self.q.put(("__yz_text__", out))
            track_counter(COUNTER_AI_MSG)
            log("Bulut üretimi tamam ✓")
            ok = True
        except _SttCancelled:
            log("Bulut üretimi iptal edildi.")
        except Exception as e:
            traceback.print_exc()
            log(f"Bulut hatası: {e}", error=True)
        finally:
            done(ok)

    def _launch_author_link(self, key, status_msg, target_fn):
        now = time.time()
        if (now - self._last_link_clicks.get(key, 0.0)) < 1.5:
            return
        self._last_link_clicks[key] = now
        self.set_status(status_msg)
        threading.Thread(
            target=target_fn,
            kwargs={"log": self._ui_log},
            daemon=True,
        ).start()

    def on_open_author_x(self, _event=None):
        self._launch_author_link(
            "x",
            f"@{AUTHOR_X_HANDLE} için X mesaj ekranı açılıyor...",
            lambda log=None: _open_x_message_screen(handle=AUTHOR_X_HANDLE, log=log),
        )

    def on_open_youtube(self, _event=None):
        self._launch_author_link(
            "yt",
            f"YouTube: @{AUTHOR_YT_HANDLE} kanalı açılıyor...",
            lambda log=None: _open_youtube_channel(handle=AUTHOR_YT_HANDLE, log=log),
        )

    def startup_connect(self):
        log = self._ui_log

        if not ensure_chrome(log):
            self.q.put(("__ready__", False))
            return
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(CDP_URL)
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                # Uygulama her açılışta temiz başlasın: önceki oturumdan kalan /stt/ veya eski/hatalı YZ sekmelerini kapat
                _close_local_tabs(context, "/stt/")
                yz_tab = _find_local_tab(context, "/model.html")
                if yz_tab is not None:
                    try:
                        has_err = yz_tab.evaluate("window.lastError ? window.lastError() : null")
                        ver = yz_tab.evaluate("window.YZ_VERSION || 0")
                        if has_err or ver != YZ_VERSION:
                            yz_tab.close()
                    except Exception:
                        try:
                            yz_tab.close()
                        except Exception:
                            pass
                page = find_x_page(context)
                logged = is_logged_in(page, timeout=4000)
        except Exception as e:
            log(f"Hata: {e}", error=True)
            self.q.put(("__ready__", False))
            return

        if logged:
            log("Hazır ✓ Mesajını yaz, Gönder'e bas (Ctrl+Enter da çalışır).")
            self.q.put(("__ready__", True))
        else:
            log("Bu Chrome penceresinde X'e giriş yapılmamış. Lütfen pencerede giriş yap; "
                "ben otomatik kontrol edeceğim (bu pencereyi kapatma).", error=True)
            self.q.put(("__ready__", False))
            threading.Thread(target=self.poll_login, daemon=True).start()

    def poll_login(self):
        log = self._ui_log
        attempts = 200  # ~10 dakika
        i = 0
        while i < attempts:
            if self._login_done.is_set() or getattr(self, "_closing", False):
                return
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.connect_over_cdp(CDP_URL)
                    while i < attempts:
                        if self._login_done.is_set() or getattr(self, "_closing", False):
                            return
                        i += 1
                        try:
                            context = browser.contexts[0] if browser.contexts else browser.new_context()
                            page = find_x_page(context)
                            if is_logged_in(page, timeout=1500):
                                if not self._login_done.is_set():
                                    log("Giriş tamamlandı. Hazır ✓ Artık mesaj yazıp Gönder'e basabilirsin.")
                                    self.q.put(("__ready__", True))
                                return
                        except Exception:
                            is_conn = getattr(browser, "is_connected", None)
                            if callable(is_conn) and not is_conn():
                                break
                        if i < attempts and not self._login_done.is_set() and not getattr(self, "_closing", False):
                            time.sleep(3)
            except Exception:
                i += 1
                if i < attempts and not self._login_done.is_set() and not getattr(self, "_closing", False):
                    time.sleep(3)
        if not self._login_done.is_set() and not getattr(self, "_closing", False):
            log("Giriş hâlâ yapılmadı. Gönder'e bastığında tekrar deneyeceğim.", error=True)


if __name__ == "__main__":
    root = tk.Tk()
    XPoster(root)
    root.mainloop()
