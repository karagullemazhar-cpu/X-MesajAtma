# -*- coding: utf-8 -*-
"""
X Poster için tam bağımsız yerli Türkçe STT (Konuşma -> Metin) modülü.

Herhangi bir harici tarayıcı sekmesine, CDN'e veya başka bir uygulamaya
bağlı kalmadan mikrofon sesini `sounddevice` ile doğrudan yakalar, enerji tabanlı
VAD ile cümlelere böler ve `faster-whisper` (CUDA GPU / CPU) ile yazıya döker.
"""

import gc
import glob
import os
import queue
import re
import sys
import threading
import time

import numpy as np

try:
    import sounddevice as sd
    _SD_OK = True
except Exception:
    sd = None
    _SD_OK = False

try:
    import onnxruntime as _ort  # noqa: F401
    _VAD_OK = True
except Exception:
    _VAD_OK = False

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STT_MODELS_DIR = os.path.join(APP_DIR, "stt_models")
STT_MODELS = {
    "turbo": {
        "label": "Turbo",
        "desc": "Turbo (Hızlı)",
        "repo_id": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        "dir_name": "whisper-large-v3-turbo",
        "size_hint": "~1.5 GB",
    },
    "large_v3": {
        "label": "Large-v3",
        "desc": "Large-v3 (En Doğru Türkçe)",
        "repo_id": "Systran/faster-whisper-large-v3",
        "dir_name": "whisper-large-v3",
        "size_hint": "~3 GB",
    },
}
DEFAULT_STT_MODEL = "turbo"
DEFAULT_STT_REPO = STT_MODELS[DEFAULT_STT_MODEL]["repo_id"]
TARGET_RATE = 16000

SENSITIVITIES = {
    "quiet":  {"abs_min": 0.0006, "noise_mult": 2.4, "label": "Sessiz"},
    "normal": {"abs_min": 0.0012, "noise_mult": 3.0, "label": "Normal"},
    "noisy":  {"abs_min": 0.0030, "noise_mult": 3.8, "label": "Gürültülü"},
}

# Whisper'ın sessizlik/parazit üzerinde ürettiği kalıplar
_SUSPECT_PATTERNS = (
    re.compile(r"^altyaz[ıi]\s*m\.?\s*k\.?$", re.I),
    re.compile(r"^altyaz[ıi]\b", re.I),
    re.compile(r"izlediğiniz için teşekkür", re.I),
    re.compile(r"abone olmay[ıi] unutmay", re.I),
    re.compile(r"beğenmeyi unutmay", re.I),
    re.compile(r"bir sonraki videoda", re.I),
    re.compile(r"^kanal[ıi]m[ıi]za\b", re.I),
    re.compile(r"^www\.", re.I),
    re.compile(r"^teşekkürler\.?$", re.I),
    re.compile(r"^(?:müzik|alkış|sessizlik)\.?$", re.I),
)

_cuda_lock = threading.Lock()
_cuda_ready = False


def ensure_cuda_dlls():
    """site-packages/nvidia/*/bin altındaki CUDA/cuDNN DLL yollarını sürece tanıt."""
    global _cuda_ready
    with _cuda_lock:
        if _cuda_ready:
            return
        added = []
        for sp in list(sys.path):
            if not sp or not os.path.isdir(sp):
                continue
            for p in glob.glob(os.path.join(sp, "nvidia", "*", "bin")):
                if os.path.isdir(p) and p not in added:
                    added.append(p)
                    try:
                        os.add_dll_directory(p)
                    except Exception:
                        pass
                    cur_path = os.environ.get("PATH", "")
                    if p not in cur_path:
                        os.environ["PATH"] = p + os.pathsep + cur_path
        _cuda_ready = True


def _tr_lower(text):
    return (text or "").replace("I", "ı").replace("İ", "i").lower()


def _tr_capitalize_first(text):
    if not text:
        return text
    ch = text[0]
    if ch == "i":
        return "İ" + text[1:]
    if ch == "ı":
        return "I" + text[1:]
    return ch.upper() + text[1:]


def parse_stt_glossary(glossary_text):
    """Kişisel sözlük metninden (değiştirme_kuralları, özel_terimler) çıkarır.
    Biçim:
      yanlış kelime = doğru kelime   (veya 'yanlış -> doğru')
      Özelİsim                       (yalnızca Whisper hotword/bağlam ipucu)"""
    rules = []
    terms = []
    seen_rules = set()
    seen_terms = set()
    for raw_ln in (glossary_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("//"):
            continue
        sep = "->" if "->" in ln else ("=" if "=" in ln else None)
        if sep:
            left, right = ln.split(sep, 1)
            src = " ".join(left.split()).strip()
            dst = " ".join(right.split()).strip()
            if src and dst:
                key = _tr_lower(src)
                if key not in seen_rules:
                    seen_rules.add(key)
                    rules.append((src, dst))
                d_key = _tr_lower(dst)
                if d_key not in seen_terms:
                    seen_terms.add(d_key)
                    terms.append(dst)
        else:
            term = " ".join(ln.split()).strip()
            if term:
                t_key = _tr_lower(term)
                if t_key not in seen_terms:
                    seen_terms.add(t_key)
                    terms.append(term)
    # Uzun ifadeler önce eşleşsin (ör. 'veb gipu' -> 'WebGPU' önce uygulanır)
    rules.sort(key=lambda pair: len(pair[0]), reverse=True)
    return rules, terms


def apply_stt_replacements(text, rules):
    """Kişisel sözlükteki 'yanlış -> doğru' kurallarını Türkçe harf duyarsız tam kelime sınırında uygular."""
    out = text or ""
    if not out or not rules:
        return out
    word_ch = r"A-Za-zÇĞİÖŞÜçğıöşü0-9"
    for src, dst in rules:
        if not src or not dst:
            continue
        low_src = _tr_lower(src)
        # Türkçe i/İ ve ı/I eşleşmesini kapsayan desen kur
        parts = []
        for ch in low_src:
            if ch in ("i", "İ"):
                parts.append("[iİ]")
            elif ch in ("ı", "I"):
                parts.append("[ıI]")
            elif ch.isalpha():
                parts.append(f"[{re.escape(ch)}{re.escape(ch.upper())}]")
            elif ch.isspace():
                parts.append(r"\s+")
            else:
                parts.append(re.escape(ch))
        pat = rf"(?<![{word_ch}]){''.join(parts)}(?![{word_ch}])"
        out = re.sub(pat, lambda _m, repl=dst: repl, out)
    return out


def normalize_turkish_dictation(text):
    """Dikte çıktısında boşluk ve noktalama düzensizliklerini toparla."""
    t = re.sub(r"\s+", " ", (text or "").strip())
    if not t:
        return ""
    t = re.sub(r"\s+([.,!?;:])", r"\1", t)
    t = re.sub(r"([.,!?;:])(?=[A-Za-zÇĞİÖŞÜçğıöşü])", r"\1 ", t)
    # Cümle başlarını Türkçe kurallarına göre büyüt (i -> İ, ı -> I)
    t = _tr_capitalize_first(t)
    t = re.sub(
        r"([.!?]\s+)([a-zçğıöşü])",
        lambda m: m.group(1) + _tr_capitalize_first(m.group(2)),
        t,
    )
    return t


def _split_camel_tag(tag):
    clean = (tag or "").lstrip("#@").strip()
    if not clean:
        return []
    spaced = re.sub(r"([a-zçğıöşü0-9])([A-ZÇĞİÖŞÜ])", r"\1 \2", clean)
    spaced = spaced.replace("_", " ").strip()
    out = [clean]
    if spaced and spaced != clean:
        out.append(spaced)
    return out


def build_turkish_context_prompt(topic="", tags="", prev_text="", custom_terms=None):
    """Konu, hashtag, kişisel sözlük ve önceki cümleden Whisper initial_prompt + hotwords üretir."""
    terms = []
    seen = set()

    def _add_term(val):
        v = " ".join((val or "").split()).strip(" ,.;:!?\"'()[]{}")
        if len(v) < 2:
            return
        k = _tr_lower(v)
        if k in seen:
            return
        seen.add(k)
        terms.append(v)

    for ct in (custom_terms or ()):
        _add_term(ct)

    for raw_tag in re.findall(r"[#@][A-Za-zÇĞİÖŞÜçğıöşü0-9_]+", tags or ""):
        for piece in _split_camel_tag(raw_tag):
            _add_term(piece)

    _skip = {
        "ve", "ile", "için", "gibi", "olan", "bu", "şu", "bir", "daha", "çok",
        "her", "ama", "fakat", "ancak", "artık", "hâlâ", "hala", "kadar", "sonra",
        "önce", "değil", "tüm", "bütün", "neden", "nasıl", "hangi", "yani", "çünkü",
    }
    for tok in re.findall(r"[A-Za-zÇĞİÖŞÜçğıöşü0-9%]+(?:[-'][A-Za-zÇĞİÖŞÜçğıöşü0-9]+)*", topic or ""):
        is_special = any(ch.isdigit() or ch == "%" for ch in tok) or tok.isupper() or (tok[0].isupper() and len(tok) >= 3)
        if _tr_lower(tok) in _skip:
            continue
        if len(tok) >= 4 or is_special:
            _add_term(tok)

    hot_parts = []
    hot_len = 0
    for term in terms:
        add_len = len(term) + (1 if hot_parts else 0)
        if hot_len + add_len > 180:
            break
        hot_parts.append(term)
        hot_len += add_len
    hotwords = " ".join(hot_parts)

    # Whisper initial_prompt doğal Türkçe cümle biçiminde en iyi sonucu verir
    prompt_bits = ["Açık, doğru Türkçe imla ve noktalama."]
    if hot_parts:
        prompt_bits.append(", ".join(hot_parts[:14]) + ".")
    prev_clean = " ".join((prev_text or "").split()).strip()
    if prev_clean:
        tail = " ".join(prev_clean.split()[-12:])
        if tail:
            prompt_bits.append(tail)
    initial_prompt = " ".join(prompt_bits)
    if len(initial_prompt) > 260:
        initial_prompt = initial_prompt[:260].rsplit(" ", 1)[0]
    return initial_prompt, hotwords


def _collect_confident_text(segments):
    """Düşük güvenli veya yüksek sessizlik olasılıklı Whisper halüsinasyon segmentlerini ele."""
    parts = []
    for seg in segments:
        txt = (getattr(seg, "text", "") or "").strip()
        if not txt:
            continue
        no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
        avg_lp = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
        comp = float(getattr(seg, "compression_ratio", 1.0) or 1.0)
        if no_speech > 0.72 and avg_lp < -0.65:
            continue
        if avg_lp < -1.15:
            continue
        if comp > 2.4:
            continue
        parts.append(txt)
    return " ".join(parts).strip()


def preprocess_speech_audio(audio, sample_rate=TARGET_RATE):
    """Whisper öncesi saf NumPy ses temizleme: DC giderme, 80 Hz yüksek-geçiren filtre ve dengeli seviye."""
    x = np.asarray(audio, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return x
    # Yalnızca gerçek AC değişkenlik varsa DC ofseti çıkar + 80 Hz altı uğultuyu temizle
    if float(np.std(x)) > 1e-6:
        x = x - float(np.mean(x))
        if x.size >= 64:
            spec = np.fft.rfft(x)
            freqs = np.fft.rfftfreq(x.size, d=1.0 / float(sample_rate))
            # 55 Hz altı sıfır, 55-95 Hz arası yumuşak kosinüs geçişi (fan/klima/50 Hz hum giderir)
            mask = np.ones(freqs.shape, dtype=np.float32)
            mask[freqs <= 55.0] = 0.0
            trans = (freqs > 55.0) & (freqs < 95.0)
            if np.any(trans):
                mask[trans] = (0.5 * (1.0 - np.cos(np.pi * (freqs[trans] - 55.0) / 40.0))).astype(np.float32)
            x = np.fft.irfft(spec * mask, n=x.size).astype(np.float32)
    seg_rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
    seg_peak = float(np.max(np.abs(x))) if x.size else 0.0
    if seg_rms > 1e-5 and seg_peak > 1e-4 and seg_rms < 0.075:
        gain = min(20.0, 0.075 / seg_rms, 0.85 / seg_peak)
        if gain > 1.15:
            x = np.clip(x * gain, -0.95, 0.95).astype(np.float32)
    return x


def filter_transcript(text, last_text="", last_at=0.0, now=None):
    """Kısa halüsinasyonları ve 2 sn içindeki birebir whisper tekrarlarını ele."""
    t = (text or "").strip()
    if not t or not any(ch.isalnum() for ch in t):
        return None
    if t.startswith("Açık, doğru Türkçe imla ve noktalama"):
        t = re.sub(r"^Açık,\s*doğru\s+Türkçe\s+imla\s+ve\s+noktalama\.?\s*", "", t).strip()
        if not t:
            return None
    if len(t.split()) < 12 and any(p.search(t) for p in _SUSPECT_PATTERNS):
        return None
    ts = time.monotonic() if now is None else now
    if last_text and t == last_text and (ts - last_at) < 2.0:
        return None
    return t


class LinearResampler:
    """Anti-aliasing FIR alçak-geçiren filtreli akış yeniden örnekleyici (ör. 48 kHz -> 16 kHz)."""

    def __init__(self, from_rate, to_rate=TARGET_RATE):
        self.from_rate = float(from_rate)
        self.to_rate = float(to_rate)
        self.step = self.from_rate / self.to_rate
        self.pos = 0.0
        self.carry = np.zeros(0, dtype=np.float32)
        self._lp_kernel = None
        self._lp_tail = np.zeros(0, dtype=np.float32)
        # Aşağı örneklemede (ör. 48/44.1 kHz -> 16 kHz) s/ş/ç/f/t/k ünsüzlerinde aliasing'i önle
        if self.from_rate > self.to_rate * 1.05:
            taps = 31
            cutoff = min(0.45, 0.45 * (self.to_rate / self.from_rate))
            n = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0
            sinc = 2.0 * cutoff * np.sinc(2.0 * cutoff * n)
            win = np.blackman(taps)
            kern = sinc * win
            s_val = float(np.sum(kern))
            if s_val != 0.0:
                kern /= s_val
            self._lp_kernel = kern.astype(np.float32)

    def process(self, chunk):
        arr = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return arr
        if self._lp_kernel is not None:
            klen = self._lp_kernel.size
            if self._lp_tail.size:
                src = np.concatenate((self._lp_tail, arr))
            else:
                pad = np.full(klen - 1, arr[0], dtype=np.float32)
                src = np.concatenate((pad, arr))
            self._lp_tail = src[-(klen - 1):].copy()
            arr = np.convolve(src, self._lp_kernel, mode="valid").astype(np.float32, copy=False)
        buf = np.concatenate((self.carry, arr)) if self.carry.size else arr
        usable = buf.size - 1.0 - self.pos
        out_len = int(usable // self.step) if usable > 0 else 0
        if out_len <= 0:
            consumed = int(self.pos)
            self.carry = buf[consumed:].copy()
            self.pos -= consumed
            return np.zeros(0, dtype=np.float32)
        positions = self.pos + np.arange(out_len, dtype=np.float64) * self.step
        idx0 = np.floor(positions).astype(np.int64)
        frac = (positions - idx0).astype(np.float32)
        idx1 = np.minimum(idx0 + 1, buf.size - 1)
        out = buf[idx0] + (buf[idx1] - buf[idx0]) * frac
        end_pos = self.pos + out_len * self.step
        consumed = int(end_pos)
        self.carry = buf[consumed:].copy()
        self.pos = float(end_pos - consumed)
        return out.astype(np.float32, copy=False)


class SpeechSegmenter:
    """Enerji (RMS) ve uyarlanan gürültü tabanlı konuşma bölütleyici (VAD)."""

    def __init__(
        self,
        sample_rate=TARGET_RATE,
        frame_ms=20,
        abs_min=0.0012,
        noise_mult=3.0,
        start_ms=40,
        end_silence_ms=680,
        pre_roll_ms=360,
        min_speech_ms=160,
        max_segment_ms=15000,
        trim_tail_ms=260,
        tail_pad_ms=160,
    ):
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.abs_min = abs_min
        self.noise_mult = noise_mult
        self.min_speech_ms = min_speech_ms
        self.frame_len = max(1, round(sample_rate * frame_ms / 1000))
        self.start_frames = max(1, round(start_ms / frame_ms))
        self.end_silence_frames = max(1, round(end_silence_ms / frame_ms))
        self.pre_roll_frames = max(0, round(pre_roll_ms / frame_ms))
        self.max_segment_frames = max(1, round(max_segment_ms / frame_ms))
        self.trim_tail_frames = max(0, round(trim_tail_ms / frame_ms))
        self.tail_pad_frames = max(0, round(tail_pad_ms / frame_ms))
        self.reset()

    def reset(self):
        self.rest = np.zeros(0, dtype=np.float32)
        self.pre_roll = []
        self.segment = []
        self.onset = 0
        self.silence = 0
        self.speech_frames = 0
        self.noise_floor = 0.0004
        self.speaking = False
        self.level = 0.0
        self.threshold = self.abs_min

    def set_sensitivity(self, key):
        cfg = SENSITIVITIES.get(key)
        if not cfg:
            return
        self.abs_min = cfg["abs_min"]
        self.noise_mult = cfg["noise_mult"]
        self.threshold = max(self.abs_min, self.noise_floor * self.noise_mult)

    def push(self, chunk):
        arr = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return []
        buf = np.concatenate((self.rest, arr)) if self.rest.size else arr
        out = []
        i = 0
        n = buf.size
        while i + self.frame_len <= n:
            frame = buf[i:i + self.frame_len]
            i += self.frame_len
            seg = self._step_frame(frame)
            if seg is not None:
                out.append(seg)
        self.rest = buf[i:].copy() if i < n else np.zeros(0, dtype=np.float32)
        return out

    def flush(self):
        out = []
        if self.rest.size:
            seg = self._step_frame(self.rest)
            if seg is not None:
                out.append(seg)
        self.rest = np.zeros(0, dtype=np.float32)
        if self.segment:
            seg = self._finish(force=False)
            if seg is not None:
                out.append(seg)
        return out

    def _step_frame(self, frame):
        rms = float(np.sqrt(np.mean(frame * frame))) if frame.size else 0.0
        self.level = rms
        if not self.speaking:
            observed = min(rms, 0.01)
            if rms <= max(self.abs_min, self.noise_floor * 2.2):
                self.noise_floor = min(0.01, max(0.00015, 0.98 * self.noise_floor + 0.02 * observed))
        thr = max(self.abs_min, self.noise_floor * self.noise_mult)
        self.threshold = thr
        voiced = rms > thr

        if not self.speaking:
            self.pre_roll.append(frame.copy())
            if len(self.pre_roll) > self.pre_roll_frames + 1:
                self.pre_roll.pop(0)
            self.onset = (self.onset + 1) if voiced else 0
            if self.onset >= self.start_frames:
                self.speaking = True
                self.segment = list(self.pre_roll)
                self.pre_roll = []
                self.silence = 0
                self.speech_frames = self.onset
            return None

        self.segment.append(frame.copy())
        if voiced:
            self.silence = 0
            self.speech_frames += 1
        else:
            self.silence += 1

        if self.silence >= self.end_silence_frames:
            return self._finish(force=False)
        if len(self.segment) >= self.max_segment_frames:
            return self._finish(force=True)
        return None

    def _finish(self, force=False):
        frames = self.segment
        if not force and self.trim_tail_frames > 0:
            cut = 0
            for f in reversed(frames):
                if float(np.sqrt(np.mean(f * f))) > self.threshold:
                    break
                cut += 1
            cut = min(cut, self.trim_tail_frames)
            if cut > 0:
                frames = frames[:-cut]

        spoken_ms = self.speech_frames * self.frame_ms
        speech = np.concatenate(frames) if frames else np.zeros(0, dtype=np.float32)
        fade_n = min(speech.size, round(self.sample_rate * 0.005))
        if fade_n > 1:
            speech = speech.copy()
            speech[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, endpoint=False, dtype=np.float32)
        pad_n = self.frame_len * self.tail_pad_frames
        merged = np.concatenate((speech, np.zeros(pad_n, dtype=np.float32))) if pad_n else speech
        carry = list(frames[-self.pre_roll_frames:]) if (force and frames and self.pre_roll_frames) else []

        self.segment = []
        self.speaking = False
        self.silence = 0
        self.onset = 0
        self.speech_frames = 0
        self.pre_roll = carry

        if spoken_ms < self.min_speech_ms or merged.size < self.sample_rate * (self.min_speech_ms / 1000.0):
            return None
        return merged.astype(np.float32, copy=False)


def _default_input_index():
    if not _SD_OK:
        return None
    try:
        raw = sd.default.device
        val = raw[0] if hasattr(raw, "__getitem__") else raw
        idx = int(val)
        return idx if idx >= 0 else None
    except Exception:
        return None


def list_input_devices():
    """Kullanılabilir Windows ses giriş (mikrofon) aygıtlarını listele (varsayılan ilk sırada)."""
    if not _SD_OK:
        return []
    try:
        devs = sd.query_devices()
        apis = sd.query_hostapis()
    except Exception:
        return []

    default_idx = _default_input_index()
    items = []
    seen = set()
    seen_labels = set()
    # Önce sistem varsayılanını koy, sonra diğer temiz aygıtları ekle
    indices = ([default_idx] if default_idx is not None and 0 <= default_idx < len(devs) else []) + list(range(len(devs)))
    for idx in indices:
        if idx in seen:
            continue
        seen.add(idx)
        d = devs[idx]
        if int(d.get("max_input_channels", 0)) <= 0:
            continue
        api_name = ""
        try:
            api_name = apis[int(d.get("hostapi", 0))].get("name", "")
        except Exception:
            pass
        # WDM-KS iç çekirdek cihazları yerine kullanıcı dostu MME / WASAPI / DirectSound tut
        if "WDM-KS" in api_name:
            continue
        name = str(d.get("name", f"Mikrofon #{idx}")).strip()
        is_def = (idx == default_idx)
        prefix = "Varsayılan: " if is_def else ""
        label = f"{prefix}{name}" + (f" ({api_name})" if api_name and not is_def else "")
        if label in seen_labels:
            label = f"{label} #{idx}"
        seen_labels.add(label)
        items.append({
            "index": idx,
            "name": name,
            "label": label,
            "samplerate": int(round(float(d.get("default_samplerate", TARGET_RATE) or TARGET_RATE))),
            "is_default": is_def,
        })
    return items


def _local_model_dir(models_dir=STT_MODELS_DIR, model_key=DEFAULT_STT_MODEL):
    spec = STT_MODELS.get(model_key) or STT_MODELS[DEFAULT_STT_MODEL]
    return os.path.join(models_dir, spec["dir_name"])


def _model_files_present(model_dir):
    return os.path.isfile(os.path.join(model_dir, "model.bin")) and os.path.isfile(os.path.join(model_dir, "config.json"))


class _SttDownloadCancelled(Exception):
    pass


def _fmt_bytes(num_bytes):
    b = max(0.0, float(num_bytes or 0.0))
    if b >= 1024 * 1024 * 1024:
        return f"{b / (1024 ** 3):.2f} GB"
    return f"{b / (1024 ** 2):.0f} MB"


def _make_hub_progress_cls(emit_cb, run_id, label, is_stale):
    """GUI (pyw.exe, sys.stderr=None) uyumlu, iptal destekli ve canlı ilerleme bildiren tqdm sınıfı."""
    state = {"lock": threading.Lock(), "total": 0, "done": 0, "last_emit": 0.0}

    def _report(force=False):
        if is_stale():
            raise _SttDownloadCancelled()
        now = time.monotonic()
        with state["lock"]:
            if not force and (now - state["last_emit"]) < 0.35:
                return
            state["last_emit"] = now
            tot = state["total"]
            done = state["done"]
        if tot > 0:
            pct = min(99, int((done * 100) // tot))
            msg = f"{label} indiriliyor: %{pct} ({_fmt_bytes(done)} / {_fmt_bytes(tot)})"
        elif done > 0:
            msg = f"{label} indiriliyor: {_fmt_bytes(done)}"
        else:
            msg = f"{label} indiriliyor..."
        emit_cb({"type": "progress", "sid": run_id, "message": msg})

    class _HubTqdm:
        def __init__(self, iterable=None, *args, **kwargs):
            self._iterable = iterable
            self.desc = str(kwargs.get("desc") or "")
            self.name = str(kwargs.get("name") or "")
            self._track_bytes = (
                kwargs.get("unit") == "B"
                or "transfer" in self.name
                or "snapshot_download" in self.name
                or "Downloading" in self.desc
            )
            self.n = int(kwargs.get("initial") or 0)
            tot = kwargs.get("total")
            if tot is None and iterable is not None and hasattr(iterable, "__len__"):
                try:
                    tot = len(iterable)
                except Exception:
                    tot = 0
            self.total = int(tot or 0)
            self.disable = False
            self._prev_bytes = 0
            if is_stale():
                raise _SttDownloadCancelled()

        def __iter__(self):
            if self._iterable is None:
                return
            for item in self._iterable:
                if is_stale():
                    raise _SttDownloadCancelled()
                yield item
                self.update(1)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def update(self, n=1):
            if is_stale():
                raise _SttDownloadCancelled()
            inc = int(n or 0)
            if inc:
                self.n += inc
            if self._track_bytes and self.name != "huggingface_hub.snapshot_download.transfer":
                with state["lock"]:
                    if self.total > state["total"]:
                        state["total"] = self.total
                    delta = max(0, self.n - self._prev_bytes)
                    if delta:
                        state["done"] += delta
                        self._prev_bytes = self.n
                _report()

        def refresh(self, *args, **kwargs):
            if self._track_bytes and self.total:
                with state["lock"]:
                    if self.total > state["total"]:
                        state["total"] = self.total
                _report()

        def close(self):
            pass

        def set_description(self, desc=None, refresh=True):
            if desc is not None:
                self.desc = str(desc)

        def set_description_str(self, desc=None, refresh=True):
            if desc is not None:
                self.desc = str(desc)

        def set_postfix_str(self, s="", refresh=True):
            pass

    return _HubTqdm


class NativeSTTController:
    """Tarayıcıdan tamamen bağımsız yerel mikrofon + faster-whisper STT yöneticisi."""

    def __init__(self, emit_cb, models_dir=STT_MODELS_DIR, repo_id=None, model_key=DEFAULT_STT_MODEL):
        self._emit = emit_cb
        self.models_dir = models_dir
        self._model_key = model_key if model_key in STT_MODELS else DEFAULT_STT_MODEL
        self._custom_repo_id = repo_id
        self.repo_id = repo_id or STT_MODELS[self._model_key]["repo_id"]
        self._model = None
        self._loaded_model_key = self._model_key
        self._model_device = ""
        self._lock = threading.Lock()
        self._dl_lock = threading.Lock()
        self._dl_locks = {}
        self._ctrl_lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._run_id = 0
        self._active_stop_ev = None
        self._active_abort_ev = None
        self._active_pcm_q = None
        self._active_inf_thread = None
        self._segmenter = SpeechSegmenter()
        self._sensitivity = "normal"
        self._ctx_topic = ""
        self._ctx_tags = ""
        self._glossary_rules = []
        self._glossary_terms = []

    def is_model_cached(self, model_key=None):
        key = model_key if model_key in STT_MODELS else self._model_key
        return _model_files_present(_local_model_dir(self.models_dir, key))

    def set_model(self, model_key):
        if model_key not in STT_MODELS:
            return
        with self._ctrl_lock:
            self._model_key = model_key
            if not self._custom_repo_id:
                self.repo_id = STT_MODELS[model_key]["repo_id"]

    def set_context(self, topic="", tags="", glossary_text=""):
        rules, terms = parse_stt_glossary(glossary_text)
        with self._ctrl_lock:
            self._ctx_topic = topic or ""
            self._ctx_tags = tags or ""
            self._glossary_rules = rules
            self._glossary_terms = terms

    def set_sensitivity(self, key):
        if key in SENSITIVITIES:
            with self._ctrl_lock:
                self._sensitivity = key
                seg = self._segmenter
            if seg is not None:
                seg.set_sensitivity(key)

    def _get_dl_lock(self, model_key):
        with self._dl_lock:
            lk = self._dl_locks.get(model_key)
            if lk is None:
                lk = threading.Lock()
                self._dl_locks[model_key] = lk
            return lk

    def ensure_model(self, run_id, is_stale, model_key=None):
        target_key = model_key if model_key in STT_MODELS else self._model_key
        spec = STT_MODELS[target_key]
        repo = self._custom_repo_id or spec["repo_id"]
        prev_inf = None
        need_gc = False
        with self._lock:
            if self._model is not None and self._loaded_model_key == target_key:
                return self._model, self._model_device
            if self._model is not None and self._loaded_model_key != target_key:
                # Model değiştirilirken eski GPU/RAM referansını bırak; aktif inference varsa kısa süre bekle
                self._model = None
                self._model_device = ""
                prev_inf = self._active_inf_thread
                need_gc = True
        if prev_inf is not None and prev_inf.is_alive():
            prev_inf.join(timeout=2.0)
        if need_gc:
            try:
                gc.collect()
            except Exception:
                pass

        model_dir = _local_model_dir(self.models_dir, target_key)
        os.makedirs(self.models_dir, exist_ok=True)
        if not _model_files_present(model_dir):
            with self._get_dl_lock(target_key):
                if is_stale():
                    return None, ""
                if not _model_files_present(model_dir):
                    self._emit({
                        "type": "progress",
                        "sid": run_id,
                        "message": f"Yerel Türkçe STT ({spec['label']}) indiriliyor ({spec['size_hint']}, ilk sefer)...",
                    })
                    from huggingface_hub import snapshot_download
                    tqdm_cls = _make_hub_progress_cls(self._emit, run_id, spec["label"], is_stale)
                    try:
                        snapshot_download(
                            repo_id=repo,
                            local_dir=model_dir,
                            tqdm_class=tqdm_cls,
                        )
                    except _SttDownloadCancelled:
                        return None, ""
        if is_stale():
            return None, ""

        ensure_cuda_dlls()
        from faster_whisper import WhisperModel

        model = None
        dev_label = "CPU"
        self._emit({"type": "progress", "sid": run_id, "message": f"STT modeli ({spec['label']}) belleğe yükleniyor..."})
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                model = WhisperModel(model_dir, device="cuda", compute_type="float16", local_files_only=True)
                dev_label = "GPU"
        except Exception:
            model = None
        if is_stale():
            return None, ""
        if model is None:
            threads = max(2, (os.cpu_count() or 4) // 2)
            model = WhisperModel(
                model_dir, device="cpu", compute_type="int8",
                cpu_threads=threads, local_files_only=True,
            )
            dev_label = "CPU"

        with self._lock:
            if self._model is None or self._loaded_model_key != target_key:
                self._model = model
                self._loaded_model_key = target_key
                self._model_device = dev_label
            return self._model, self._model_device

    def start(self, run_id, sens="normal", device_index=None, is_stale=None, model_key=None):
        """Arka plan iş parçacığından çağrılır: modeli yükler, mikrofonu açar ve döngüyü yönetir."""
        if not _SD_OK:
            self._emit({
                "type": "done", "ok": False, "sid": run_id,
                "error": "sounddevice paketi yüklü değil (py -3.13 -m pip install sounddevice).",
            })
            return

        check_stale = is_stale or (lambda: run_id != self._run_id)
        stop_ev = threading.Event()
        abort_ev = threading.Event()
        pcm_q = queue.Queue(maxsize=128)
        sens_key = sens if sens in SENSITIVITIES else "normal"
        seg_cfg = SENSITIVITIES[sens_key]
        segmenter = SpeechSegmenter(
            abs_min=seg_cfg["abs_min"],
            noise_mult=seg_cfg["noise_mult"],
        )
        prev_q = None
        with self._ctrl_lock:
            if (run_id is not None and run_id < self._run_id) or (is_stale is not None and is_stale()):
                return
            if run_id != self._run_id:
                if self._active_abort_ev is not None:
                    self._active_abort_ev.set()
                if self._active_stop_ev is not None:
                    self._active_stop_ev.set()
                if self._active_pcm_q is not None:
                    prev_q = self._active_pcm_q
            self._run_id = run_id
            self._active_stop_ev = stop_ev
            self._active_abort_ev = abort_ev
            self._active_pcm_q = pcm_q
            self._sensitivity = sens_key
            self._segmenter = segmenter
            active_model_key = model_key if model_key in STT_MODELS else self._model_key
            self._model_key = active_model_key
        if prev_q is not None:
            try:
                prev_q.put_nowait(None)
            except Exception:
                pass

        try:
            model, dev_label = self.ensure_model(run_id, check_stale, model_key=active_model_key)
        except Exception as e:
            if check_stale():
                return
            self._emit({"type": "done", "ok": False, "cancelled": False, "sid": run_id, "error": f"STT model yüklenemedi: {e}"})
            return

        if model is None or check_stale() or abort_ev.is_set():
            self._emit({"type": "done", "ok": False, "cancelled": True, "sid": run_id})
            return

        # Mikrofon akışı ayarlarını seç: önceki akış kapandıktan sonra aç
        dev_arg = device_index if device_index is not None else None
        infer_q = queue.Queue(maxsize=16)

        def _signal_infer_stop(drop_pending=False, timeout=0.5):
            if drop_pending:
                while True:
                    try:
                        infer_q.get_nowait()
                    except queue.Empty:
                        break
            try:
                infer_q.put_nowait(None)
                return
            except queue.Full:
                pass
            if timeout > 0 and not drop_pending:
                try:
                    infer_q.put(None, timeout=timeout)
                    return
                except queue.Full:
                    pass
            try:
                infer_q.get_nowait()
            except queue.Empty:
                pass
            try:
                infer_q.put_nowait(None)
            except queue.Full:
                pass

        with self._stream_lock:
            if check_stale() or abort_ev.is_set():
                self._emit({"type": "done", "ok": False, "cancelled": True, "sid": run_id})
                return

            actual_rate = TARGET_RATE
            channels = 1
            try:
                sd.check_input_settings(device=dev_arg, channels=1, samplerate=TARGET_RATE, dtype="float32")
            except Exception:
                try:
                    def_in = _default_input_index()
                    d_info = sd.query_devices(dev_arg if dev_arg is not None else def_in, "input")
                    actual_rate = int(round(float(d_info.get("default_samplerate", 48000) or 48000)))
                    max_ch = int(d_info.get("max_input_channels", 1) or 1)
                    try:
                        sd.check_input_settings(device=dev_arg, channels=1, samplerate=actual_rate, dtype="float32")
                        channels = 1
                    except Exception:
                        channels = min(2, max(1, max_ch))
                except Exception:
                    actual_rate = 48000
                    channels = 1

            resampler = LinearResampler(actual_rate, TARGET_RATE) if abs(actual_rate - TARGET_RATE) > 1 else None

            def audio_cb(indata, frames, _time_info, status):
                if stop_ev.is_set() or abort_ev.is_set():
                    return
                try:
                    mono = indata[:, 0].copy() if indata.shape[1] == 1 else np.mean(indata, axis=1).astype(np.float32)
                    pcm_q.put_nowait(mono)
                except queue.Full:
                    pass

            last_text = ""
            last_at = 0.0

            def infer_worker():
                nonlocal last_text, last_at
                while True:
                    item = infer_q.get()
                    if item is None:
                        break
                    if abort_ev.is_set() or check_stale():
                        continue
                    dur = item.size / float(TARGET_RATE)
                    self._emit({"type": "state", "state": "transcribing", "detail": f"Yazıya dökülüyor ({dur:.1f}s)...", "sid": run_id})
                    had_err = False
                    try:
                        audio_in = preprocess_speech_audio(item, sample_rate=TARGET_RATE)
                        with self._ctrl_lock:
                            ctx_topic = self._ctx_topic
                            ctx_tags = self._ctx_tags
                            g_rules = list(self._glossary_rules)
                            g_terms = list(self._glossary_terms)
                        init_prompt, hotwords = build_turkish_context_prompt(
                            topic=ctx_topic, tags=ctx_tags, prev_text=last_text, custom_terms=g_terms,
                        )
                        is_gpu = (dev_label == "GPU")
                        tx_kwargs = {
                            "language": "tr",
                            "task": "transcribe",
                            "beam_size": (5 if is_gpu else 3),
                            "best_of": (5 if is_gpu else 3),
                            "patience": (1.2 if is_gpu else 1.0),
                            "temperature": (0.0, 0.2, 0.4),
                            "condition_on_previous_text": False,
                            "compression_ratio_threshold": 2.2,
                            "log_prob_threshold": -0.95,
                            "no_speech_threshold": 0.55,
                            "repetition_penalty": 1.08,
                            "initial_prompt": init_prompt,
                            "vad_filter": bool(_VAD_OK),
                            "hallucination_silence_threshold": 0.8,
                        }
                        if hotwords:
                            tx_kwargs["hotwords"] = hotwords
                        if _VAD_OK:
                            tx_kwargs["vad_parameters"] = {
                                "min_silence_duration_ms": 500,
                                "speech_pad_ms": 220,
                                "threshold": 0.45,
                            }
                        try:
                            segments, _info = model.transcribe(audio_in, **tx_kwargs)
                            raw = _collect_confident_text(segments)
                        except Exception:
                            if tx_kwargs.get("vad_filter"):
                                tx_kwargs["vad_filter"] = False
                                tx_kwargs.pop("vad_parameters", None)
                                segments, _info = model.transcribe(audio_in, **tx_kwargs)
                                raw = _collect_confident_text(segments)
                            else:
                                raise
                        now_ts = time.monotonic()
                        clean = filter_transcript(raw, last_text=last_text, last_at=last_at, now=now_ts)
                        if clean:
                            if g_rules:
                                clean = apply_stt_replacements(clean, g_rules)
                            clean = normalize_turkish_dictation(clean)
                        if clean:
                            last_text = clean
                            last_at = now_ts
                            self._emit({"type": "text", "text": clean, "sid": run_id})
                    except Exception as e:
                        had_err = True
                        self._emit({"type": "error", "message": f"Yazıya dökme hatası: {e}", "sid": run_id})
                    if not had_err and not stop_ev.is_set() and not abort_ev.is_set():
                        self._emit({"type": "state", "state": "listening", "sid": run_id})

            inf_thread = threading.Thread(target=infer_worker, daemon=True)
            with self._ctrl_lock:
                self._active_inf_thread = inf_thread
            inf_thread.start()

            stream = None
            try:
                stream = sd.InputStream(
                    device=dev_arg,
                    channels=channels,
                    samplerate=actual_rate,
                    dtype="float32",
                    blocksize=max(512, int(actual_rate * 0.064)),
                    callback=audio_cb,
                )
                stream.start()
            except Exception as e:
                _signal_infer_stop(drop_pending=True, timeout=0.0)
                err_s = str(e)
                hint = (
                    "Mikrofon açılamadı. Windows Gizlilik -> Mikrofon ayarlarında masaüstü uygulamalarına izin verin."
                    if ("access" in err_s.lower() or "denied" in err_s.lower() or "unanticipated" in err_s.lower())
                    else f"Mikrofon akışı açılamadı: {err_s[:140]}"
                )
                self._emit({"type": "done", "ok": False, "cancelled": False, "sid": run_id, "error": hint})
                return

            if check_stale() or abort_ev.is_set():
                stop_ev.set()
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
                _signal_infer_stop(drop_pending=True, timeout=0.0)
                return

            model_badge = (STT_MODELS.get(active_model_key) or {}).get("label", "")
            self._emit({"type": "listening", "sid": run_id, "device": f"{dev_label} • {model_badge}" if model_badge else dev_label})

            zero_blocks = 0
            had_signal = False
            last_lvl_emit = 0.0
            last_speech_state = False
            min_emit_samples = int(TARGET_RATE * 0.25)

            try:
                while not stop_ev.is_set() and not abort_ev.is_set() and not check_stale():
                    try:
                        chunk = pcm_q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if chunk is None:
                        break
                    if resampler is not None:
                        chunk = resampler.process(chunk)
                        if chunk.size == 0:
                            continue
                    if not had_signal:
                        if float(np.max(np.abs(chunk))) > 1e-7:
                            had_signal = True
                            zero_blocks = 0
                        else:
                            zero_blocks += 1
                            if zero_blocks == 35:
                                self._emit({
                                    "type": "state", "state": "no_signal",
                                    "detail": "Mikrofondan ses verisi gelmiyor — başka bir mikrofon seçip deneyin.",
                                    "sid": run_id,
                                })
                    for sentence in segmenter.push(chunk):
                        if sentence.size >= min_emit_samples:
                            try:
                                infer_q.put_nowait(sentence)
                            except queue.Full:
                                pass
                    now_m = time.monotonic()
                    if (now_m - last_lvl_emit) >= 0.10:
                        last_lvl_emit = now_m
                        self._emit({
                            "type": "level",
                            "level": segmenter.level,
                            "threshold": segmenter.threshold,
                            "speaking": segmenter.speaking,
                            "sid": run_id,
                        })
                    if segmenter.speaking and not last_speech_state:
                        last_speech_state = True
                        self._emit({"type": "state", "state": "speech", "sid": run_id})
                    elif not segmenter.speaking:
                        last_speech_state = False
            finally:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass

        # Kuyrukta kalan son cümleyi yazıya dök (iptal/abort yoksa, kuyruk doluysa bloklamadan)
        if not abort_ev.is_set() and not check_stale():
            def _put_final_segment(seg_audio):
                if abort_ev.is_set() or check_stale():
                    return False
                try:
                    infer_q.put(seg_audio, timeout=0.35)
                    return True
                except queue.Full:
                    return False

            while not pcm_q.empty() and not abort_ev.is_set() and not check_stale():
                try:
                    c = pcm_q.get_nowait()
                    if c is None:
                        continue
                    if resampler is not None:
                        c = resampler.process(c)
                    for sentence in segmenter.push(c):
                        if sentence.size >= min_emit_samples:
                            if not _put_final_segment(sentence):
                                break
                except queue.Empty:
                    break
            if not abort_ev.is_set() and not check_stale():
                for sentence in segmenter.flush():
                    if sentence.size >= min_emit_samples:
                        if not _put_final_segment(sentence):
                            break
            aborted_late = abort_ev.is_set() or check_stale()
            _signal_infer_stop(drop_pending=aborted_late, timeout=(0.0 if aborted_late else 0.5))
            if not aborted_late:
                inf_thread.join(timeout=8.0)
                self._emit({"type": "done", "ok": True, "cancelled": False, "sid": run_id})
        else:
            _signal_infer_stop(drop_pending=True, timeout=0.0)

    def stop(self, run_id=None):
        with self._ctrl_lock:
            if run_id is not None and run_id != self._run_id:
                return
            if self._active_stop_ev is not None:
                self._active_stop_ev.set()
            q = self._active_pcm_q
        if q is not None:
            try:
                q.put_nowait(None)
            except Exception:
                pass

    def abort(self):
        with self._ctrl_lock:
            self._run_id += 1
            if self._active_abort_ev is not None:
                self._active_abort_ev.set()
            if self._active_stop_ev is not None:
                self._active_stop_ev.set()
            q = self._active_pcm_q
        if q is not None:
            try:
                q.put_nowait(None)
            except Exception:
                pass
