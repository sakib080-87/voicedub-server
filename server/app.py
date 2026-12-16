"""VoiceDub backend (plain FastAPI/uvicorn, for a free Lightning AI CPU Studio).
Single process, one dub at a time via an in-process job queue. Job files + status JSON live on disk
(VD_DATA, default /teamspace/studios/this_studio/vd/data) so status survives restarts.
Pipeline: ffmpeg -> faster-whisper -> speaker clustering (XTTS latents) -> demucs (parallel subprocess)
-> gtx translate -> XTTS-v2 clone or edge-tts -> atempo fit + RMS match -> mix -> mux.
"""
import sys, os, uuid, subprocess, time, json, re, io, threading, queue, asyncio, hashlib, traceback

DATA = os.environ.get("VD_DATA", "/teamspace/studios/this_studio/vd/data")
JOBS = os.path.join(DATA, "jobs")
PREV = os.path.join(DATA, "previews")
os.makedirs(JOBS, exist_ok=True); os.makedirs(PREV, exist_ok=True)
NTHREADS = int(os.environ.get("VD_THREADS", str(os.cpu_count() or 4)))
_JOBS = {}
_SLOCK = threading.RLock()
_MLOCK = threading.Lock()      # guards model inference (XTTS / whisper)
Q = queue.Queue()
STARTED = time.time()

XTTS_LANGS = {"hi": "Hindi", "en": "English", "es": "Spanish", "fr": "French", "de": "German", "it": "Italian",
              "pt": "Portuguese", "pl": "Polish", "tr": "Turkish", "ru": "Russian", "nl": "Dutch", "cs": "Czech",
              "ar": "Arabic", "zh-cn": "Chinese", "ja": "Japanese", "hu": "Hungarian", "ko": "Korean"}
NEURAL_LANGS = {"bn": ("Bengali", "bn-IN"), "ta": ("Tamil", "ta-IN"), "te": ("Telugu", "te-IN"), "mr": ("Marathi", "mr-IN"),
                "gu": ("Gujarati", "gu-IN"), "kn": ("Kannada", "kn-IN"), "ml": ("Malayalam", "ml-IN"), "ur": ("Urdu", "ur-PK"),
                "ne": ("Nepali", "ne-NP"), "id": ("Indonesian", "id-ID"), "vi": ("Vietnamese", "vi-VN"), "th": ("Thai", "th-TH"),
                "fil": ("Filipino", "fil-PH"), "ms": ("Malay", "ms-MY"), "uk": ("Ukrainian", "uk-UA"), "sv": ("Swedish", "sv-SE"),
                "el": ("Greek", "el-GR"), "ro": ("Romanian", "ro-RO"), "fa": ("Persian", "fa-IR"), "he": ("Hebrew", "he-IL"),
                "da": ("Danish", "da-DK"), "fi": ("Finnish", "fi-FI"), "nb": ("Norwegian", "nb-NO"), "sw": ("Swahili", "sw-KE"),
                "af": ("Afrikaans", "af-ZA"), "bg": ("Bulgarian", "bg-BG"), "hr": ("Croatian", "hr-HR"), "sk": ("Slovak", "sk-SK")}
EDGE_LOCALE = {"hi": "hi-IN", "en": "en-US", "es": "es-ES", "fr": "fr-FR", "de": "de-DE", "it": "it-IT", "pt": "pt-BR",
               "pl": "pl-PL", "tr": "tr-TR", "ru": "ru-RU", "nl": "nl-NL", "cs": "cs-CZ", "ar": "ar-SA", "zh-cn": "zh-CN",
               "ja": "ja-JP", "hu": "hu-HU", "ko": "ko-KR", **{k: v[1] for k, v in NEURAL_LANGS.items()}}
TR_CODE = {"zh-cn": "zh-CN", "fil": "tl", "he": "iw", "nb": "no"}
SR = 24000

# ---------------------------------------------------------------- helpers
def sh(*a):
    r = subprocess.run(a, capture_output=True, text=True)
    if r.returncode: raise RuntimeError(f"{a[0]} failed: {r.stderr[-400:]}")
    return r.stdout

def _plain(o):
    # numpy scalars/arrays -> plain python, so the light API image can unpickle status
    if hasattr(o, "tolist"): return o.tolist()
    if hasattr(o, "item"): return o.item()
    return str(o)

def _status_path(jid): return os.path.join(JOBS, jid, "status.json")

def get_status(jid):
    if jid in _JOBS: return _JOBS[jid]
    p = _status_path(jid)
    if os.path.exists(p):
        try:
            with open(p) as f: _JOBS[jid] = json.load(f)
            return _JOBS[jid]
        except Exception: return None
    return None

def set_status(jid, **kw):
    with _SLOCK:
        cur = dict(get_status(jid) or {})
        cur.update(kw); cur["updated"] = time.time()
        cur = json.loads(json.dumps(cur, default=_plain))
        _JOBS[jid] = cur
        p = _status_path(jid); os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "w") as f: json.dump(cur, f)
        os.replace(p + ".tmp", p)

def translate_all(texts, lang):
    import requests
    tgt = TR_CODE.get(lang, lang)
    out = []
    for t in texts:
        res = None
        for a in range(4):
            try:
                r = requests.get("https://translate.googleapis.com/translate_a/single",
                                 params={"client": "gtx", "sl": "auto", "tl": tgt, "dt": "t", "q": t}, timeout=20)
                r.raise_for_status(); res = "".join(x[0] for x in r.json()[0] if x[0]); break
            except Exception:
                time.sleep(1.5 * (a + 1))
        if res is None:
            try:
                from deep_translator import GoogleTranslator
                res = GoogleTranslator(source="auto", target=tgt).translate(t)
            except Exception:
                res = t
        out.append(res.strip() or t); time.sleep(0.15)
    return out

_HI = ("शून्य एक दो तीन चार पाँच छह सात आठ नौ दस ग्यारह बारह तेरह चौदह पंद्रह सोलह सत्रह अठारह उन्नीस बीस इक्कीस बाईस तेईस चौबीस पच्चीस "
       "छब्बीस सत्ताईस अट्ठाईस उनतीस तीस इकतीस बत्तीस तैंतीस चौंतीस पैंतीस छत्तीस सैंतीस अड़तीस उनतालीस चालीस इकतालीस बयालीस तैंतालीस "
       "चवालीस पैंतालीस छियालीस सैंतालीस अड़तालीस उनचास पचास इक्यावन बावन तिरपन चौवन पचपन छप्पन सत्तावन अट्ठावन उनसठ साठ इकसठ बासठ "
       "तिरसठ चौंसठ पैंसठ छियासठ सड़सठ अड़सठ उनहत्तर सत्तर इकहत्तर बहत्तर तिहत्तर चौहत्तर पचहत्तर छिहत्तर सतहत्तर अठहत्तर उनासी अस्सी "
       "इक्यासी बयासी तिरासी चौरासी पचासी छियासी सत्तासी अट्ठासी नवासी नब्बे इक्यानवे बानवे तिरानवे चौरानवे पचानवे छियानवे सत्तानवे "
       "अट्ठानवे निन्यानवे").split()

def hindi_num(n):
    if n < 100: return _HI[n]
    for v, w in ((10**7, "करोड़"), (10**5, "लाख"), (1000, "हज़ार"), (100, "सौ")):
        if n >= v:
            q, r = divmod(n, v)
            return (hindi_num(q) + " " + w + (" " + hindi_num(r) if r else "")).strip()

def normalize(text, lang):
    def rep(m):
        n = int(m.group(0))
        if lang == "hi": return hindi_num(n)
        try:
            from num2words import num2words
            return num2words(n, lang={"cs": "cz", "zh-cn": "zh"}.get(lang, lang))
        except Exception:
            return m.group(0)
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)
    return re.sub(r"\d+", rep, text)

def fit_audio(wav, target_ms, max_ms):
    """time-stretch numpy wav (SR) to fit target, never beyond max_ms; ratio clamped for natural sound"""
    import numpy as np, soundfile as sf, tempfile
    d = len(wav) / SR * 1000
    goal = min(max(target_ms, 300), max_ms)
    r = d / max(goal, 1)
    if 0.97 <= r <= 1.03 or d <= goal and r > 0.85: return wav  # close enough / shorter is fine
    r = max(0.8, min(1.6, r))
    with tempfile.TemporaryDirectory() as td:
        sf.write(f"{td}/a.wav", wav, SR)
        sh("ffmpeg", "-y", "-i", f"{td}/a.wav", "-filter:a", f"atempo={r:.3f}", f"{td}/b.wav")
        return sf.read(f"{td}/b.wav", dtype="float32")[0]

def rms(x):
    import numpy as np
    return float(np.sqrt(np.mean(np.square(x)) + 1e-9))

async def edge_synth(text, voice, rate_pct=0):
    import edge_tts, tempfile, soundfile as sf
    with tempfile.TemporaryDirectory() as td:
        c = edge_tts.Communicate(text, voice, rate=f"{rate_pct:+d}%")
        await c.save(f"{td}/a.mp3")
        sh("ffmpeg", "-y", "-i", f"{td}/a.mp3", "-ac", "1", "-ar", str(SR), f"{td}/a.wav")
        return sf.read(f"{td}/a.wav", dtype="float32")[0]

async def edge_voices(lang):
    import edge_tts
    loc = EDGE_LOCALE.get(lang, "en-US"); pre = loc.split("-")[0]
    vs = await edge_tts.list_voices()
    vs = [v for v in vs if v["Locale"] == loc] or [v for v in vs if v["Locale"].split("-")[0] == pre]
    return [{"id": v["ShortName"], "name": v["ShortName"].split("-")[-1].replace("Neural", "") + " (" + v["Locale"] + ")",
             "gender": v["Gender"].lower(), "engine": "neural"} for v in vs]

def gender_of(wav16):
    import numpy as np, librosa
    try:
        f0 = librosa.yin(wav16, fmin=60, fmax=400, sr=16000, frame_length=1024)
        f0 = f0[(f0 > 65) & (f0 < 380)]
        return "female" if len(f0) and float(np.median(f0)) > 165 else "male"
    except Exception:
        return "male"

# ---------------------------------------------------------------- models (lazy, shared)
class Models:
    asr_small = asr = asr_turbo = xtts = None

M = Models()

def load_xtts():
    if M.xtts is None:
        import torch
        torch.set_num_threads(NTHREADS)
        from TTS.api import TTS
        M.xtts = TTS("tts_models/multilingual/multi-dataset/xtts_v2").synthesizer.tts_model
    return M.xtts

def load_asr(turbo=False):
    from faster_whisper import WhisperModel, BatchedInferencePipeline
    if M.asr_small is None:
        M.asr_small = WhisperModel("small", device="cpu", compute_type="int8", cpu_threads=NTHREADS)
        M.asr = BatchedInferencePipeline(model=M.asr_small)
    if turbo and M.asr_turbo is None:
        M.asr_turbo = BatchedInferencePipeline(model=WhisperModel("large-v3-turbo", device="cpu", compute_type="int8", cpu_threads=NTHREADS))
    return M.asr_turbo if turbo else M.asr

def latents(path):
    import torch
    g, s = load_xtts().get_conditioning_latents(audio_path=[path], gpt_cond_len=30, max_ref_length=60, sound_norm_refs=False)
    return {"g": g, "s": s}, s.flatten()

def xtts_say(text, lang, lat, speed=1.0, quality="fast"):
    import numpy as np
    m = load_xtts(); txt = normalize(text, lang)
    kw = dict(temperature=0.65 if quality == "hq" else 0.7, length_penalty=1.0, repetition_penalty=5.0,
              top_k=50, top_p=0.85, speed=speed, enable_text_splitting=True)
    try:
        out = m.inference(txt, lang, lat["g"], lat["s"], **kw)
    except Exception:
        txt = re.sub(r"\d+", "", txt) or "..."
        out = m.inference(txt, lang, lat["g"], lat["s"], **kw)
    return np.asarray(out["wav"], dtype=np.float32)

GROQ_KEY_FILE = os.environ.get("VD_GROQ_KEY_FILE", "/teamspace/studios/this_studio/vd/secrets/groq.key")
LANG_NAMES = {"english": "en", "hindi": "hi", "spanish": "es", "french": "fr", "german": "de", "italian": "it", "portuguese": "pt",
              "russian": "ru", "japanese": "ja", "korean": "ko", "chinese": "zh", "arabic": "ar", "urdu": "ur", "bengali": "bn",
              "tamil": "ta", "telugu": "te", "marathi": "mr", "gujarati": "gu", "punjabi": "pa", "turkish": "tr", "dutch": "nl"}

def groq_transcribe(w16, quality):
    """Whisper on Groq's free API (fast). Returns (words, lang) or None to fall back to local faster-whisper."""
    import requests
    try: key = open(GROQ_KEY_FILE).read().strip()
    except Exception: return None
    if not key: return None
    mp3 = w16[:-4] + ".mp3"
    sh("ffmpeg", "-y", "-i", w16, "-ac", "1", "-ar", "16000", "-b:a", "48k", mp3)
    if os.path.getsize(mp3) > 24 * 1024 * 1024: return None
    model = "whisper-large-v3" if quality == "hq" else "whisper-large-v3-turbo"
    for a in range(3):
        try:
            with open(mp3, "rb") as f:
                r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions", headers={"Authorization": "Bearer " + key},
                                  files={"file": ("a.mp3", f, "audio/mpeg")},
                                  data=[("model", model), ("response_format", "verbose_json"),
                                        ("timestamp_granularities[]", "word"), ("timestamp_granularities[]", "segment")], timeout=300)
            if r.status_code == 429 or r.status_code >= 500: time.sleep(3 * (a + 1)); continue
            if r.status_code != 200: print("groq", r.status_code, r.text[:300]); return None
            j = r.json()
            words = [(float(x["start"]), float(x["end"]), " " + x["word"].strip()) for x in (j.get("words") or []) if x.get("word", "").strip()]
            if not words:
                words = [(float(x["start"]), float(x["end"]), " " + x["text"].strip()) for x in (j.get("segments") or []) if x.get("text", "").strip()]
            lang = str(j.get("language") or "").lower()
            return words, LANG_NAMES.get(lang, lang[:2] if len(lang) == 2 else lang)
        except Exception as e:
            print("groq error", e); time.sleep(2)
    return None

# ---------------------------------------------------------------- dub pipeline
def run_job(jid, src, lang, opts):
    import numpy as np, soundfile as sf
    t0 = time.time(); T = {}
    mode = opts.get("voice_mode", "clone"); quality = opts.get("quality", "fast")
    keep = opts.get("keep_music", True); mvol = float(opts.get("music_volume", 1.0))
    if lang not in XTTS_LANGS and mode != "preset": mode = "neural"
    def stage(name, p, msg, **kw):
        el = time.time() - t0
        eta = int(el / max(p, 1) * (100 - p)) if p > 15 else None
        set_status(jid, state="running", stage=name, progress=p, msg=msg, eta_sec=eta, timings=T, **kw)
    sep_proc = None
    try:
        w = os.path.join(JOBS, jid); wav = f"{w}/in.wav"; w16 = f"{w}/in16.wav"
        stage("extract", 3, "Extracting audio")
        ts = time.time()
        sh("ffmpeg", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "44100", wav)
        sh("ffmpeg", "-y", "-i", wav, "-ac", "1", "-ar", "16000", w16)
        T["extract"] = round(time.time() - ts, 1)
        a16 = sf.read(w16, dtype="float32")[0]
        total_ms = len(a16) / 16
        if keep:  # demucs in a parallel subprocess while we transcribe
            sep_proc = subprocess.Popen(["nice", "-n", "10", sys.executable, "-m", "demucs", "--two-stems=vocals", "-n", "htdemucs", "-j", "2",
                                         "--segment", "7", "-o", w, wav], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        stage("transcribe", 8, "Transcribing speech")
        ts = time.time()
        g = groq_transcribe(w16, quality) if os.environ.get("VD_GROQ", "1") == "1" else None
        if g:
            words, src_lang = g; ASR_USED = "groq"
            class _I: pass
            info = _I(); info.language = src_lang
        else:
            ASR_USED = "local"
            with _MLOCK:
                load_asr()
                try: src_lang = M.asr_small.detect_language(a16[:16000 * 30])[0]
                except Exception as e: print("detect", e); src_lang = None
                turbo = quality == "hq" or src_lang in ("hi", "ur", "bn", "ta", "te", "mr", "gu", "pa")
                asr = load_asr(turbo)
                segs, info = asr.transcribe(w16, batch_size=8, vad_filter=True, word_timestamps=True,
                                            beam_size=5 if quality == "hq" else 1)
                segs = list(segs)
            words = []
            for sg in segs:
                for wd in (sg.words or []):
                    if wd.word.strip(): words.append((wd.start, wd.end, wd.word))
                if not sg.words and sg.text.strip(): words.append((sg.start, sg.end, " " + sg.text.strip()))
        if not words: raise RuntimeError("No speech found in this file")
        merged, cur = [], None
        for (a, b, t) in words:
            if cur and (a - cur["end"] > 0.55 or cur["end"] - cur["start"] > 11):
                merged.append(cur); cur = None
            if cur is None: cur = {"start": a, "end": b, "text": t.strip()}
            else: cur["end"] = b; cur["text"] += t
            if t.strip().endswith((".", "?", "!", "।", "？", "。")) and cur["end"] - cur["start"] > 1.2:
                merged.append(cur); cur = None
        if cur: merged.append(cur)
        for m in merged: m["text"] = m["text"].strip()
        segs = merged; T["transcribe"] = round(time.time() - ts, 1)
        # speakers + gender
        stage("speakers", 18, "Detecting speakers")
        ts = time.time()
        embs = []
        cand = set(sorted(range(len(segs)), key=lambda j: -(segs[j]["end"] - segs[j]["start"]))[:60])
        with _MLOCK:
            for ci, s in enumerate(segs):
                if ci not in cand: embs.append(None); continue
                clip = a16[int(s["start"] * 16000):int(s["end"] * 16000)]
                if len(clip) < 16000 * 1.2: embs.append(None); continue
                p = f"{w}/c.wav"; sf.write(p, clip, 16000)
                try:
                    _, e = latents(p); e = e.numpy(); embs.append(e / (np.linalg.norm(e) + 1e-9))
                except Exception: embs.append(None)
        cents = []
        for i, e in enumerate(embs):
            if e is None: continue
            sims = [float(e @ c["c"]) for c in cents]
            if sims and max(sims) > 0.72:
                k = int(np.argmax(sims)); cents[k]["m"].append(i)
                c = cents[k]["c"] * (len(cents[k]["m"]) - 1) + e; cents[k]["c"] = c / np.linalg.norm(c)
            else: cents.append({"c": e, "m": [i]})
        if not cents: cents = [{"c": None, "m": list(range(len(segs)))}]
        else:
            for i, e in enumerate(embs):
                if e is None:
                    best = min(range(len(cents)), key=lambda k: min(abs(segs[j]["start"] - segs[i]["start"]) for j in cents[k]["m"]))
                    cents[best]["m"].append(i)
        big = max(range(len(cents)), key=lambda k: len(cents[k]["m"]))
        spk_of = {}
        for k, c in enumerate(cents):
            dur = sum(segs[j]["end"] - segs[j]["start"] for j in c["m"])
            for j in c["m"]: spk_of[j] = k if dur >= 2.5 or k == big else big
        speakers = {}
        vocals, bgp = wav, None
        if sep_proc is not None:
            stage("separate", 22, "Separating background music")
            _, err = sep_proc.communicate(); sep_proc = None
            vp, bp = f"{w}/htdemucs/in/vocals.wav", f"{w}/htdemucs/in/no_vocals.wav"
            if os.path.exists(vp) and os.path.exists(bp): vocals, bgp = vp, bp
            else: print("demucs failed:", (err or "")[-400:])
        T["separate_wait"] = round(time.time() - ts, 1)
        v44, vsr = sf.read(vocals, dtype="float32")
        if v44.ndim > 1: v44 = v44.mean(1)
        for k in sorted(set(spk_of.values())):
            idx = sorted([j for j in spk_of if spk_of[j] == k], key=lambda j: -(segs[j]["end"] - segs[j]["start"]))
            parts, tot = [], 0
            for j in idx:
                parts.append(v44[int(segs[j]["start"] * vsr):int(segs[j]["end"] * vsr)]); tot += segs[j]["end"] - segs[j]["start"]
                if tot > 20: break
            ref = np.concatenate(parts); rp = f"{w}/ref{k}.wav"; sf.write(rp, ref, vsr)
            r16 = np.interp(np.arange(0, len(ref), vsr / 16000), np.arange(len(ref)), ref).astype(np.float32)
            speakers[k] = {"id": k, "gender": gender_of(r16), "ref": rp}
        T["speakers"] = round(time.time() - ts, 1)
        # translate
        stage("translate", 28, "Translating", speakers=[{"id": k, "gender": v["gender"]} for k, v in speakers.items()])
        ts = time.time()
        dst = translate_all([s["text"] for s in segs], lang); T["translate"] = round(time.time() - ts, 1)
        lines = [{"start": round(s["start"], 2), "end": round(s["end"], 2), "src": s["text"], "dst": dst[i],
                  "speaker": spk_of.get(i, 0)} for i, s in enumerate(segs)]
        set_status(jid, lines=lines)
        # voices
        stage("voice", 35, "Generating voices")
        ts = time.time(); wavs = {}
        use_xtts = lang in XTTS_LANGS and (mode in ("clone", "custom") or (mode == "preset" and "Neural" not in str(opts.get("voice_id", ""))))
        if use_xtts:
            with _MLOCK:
                xt = load_xtts(); lat = {}
                if mode == "custom" and opts.get("sample"):
                    cs = f"{w}/custom.wav"; sh("ffmpeg", "-y", "-i", opts["sample"], "-ac", "1", "-ar", "22050", "-t", "30", cs)
                    l, _ = latents(cs); lat = {k: l for k in speakers}
                elif mode == "preset":
                    sp = xt.speaker_manager.speakers.get(opts.get("voice_id")) or next(iter(xt.speaker_manager.speakers.values()))
                    lat = {k: {"g": sp["gpt_cond_latent"], "s": sp["speaker_embedding"]} for k in speakers}
                else:
                    for k, v in speakers.items(): lat[k] = latents(v["ref"])[0]
                n = len(segs)
                for i, s in enumerate(segs):
                    slot = s["end"] - s["start"]; est = max(len(dst[i]), 1) / 14.0
                    sp_ = round(max(0.9, min(1.35, est / max(slot, 0.5))), 2)
                    wavs[i] = xtts_say(dst[i], lang, lat[spk_of.get(i, 0)], sp_, quality)
                    stage("voice", 35 + int(50 * (i + 1) / n), f"Generating voices ({i + 1}/{n})")
        else:
            vlist = asyncio.run(edge_voices(lang))
            pick = {}
            if mode == "preset" and opts.get("voice_id"):
                pick = {k: opts["voice_id"] for k in speakers}
            else:
                by_g = {"male": [v["id"] for v in vlist if v["gender"] == "male"], "female": [v["id"] for v in vlist if v["gender"] == "female"]}
                used = {"male": 0, "female": 0}
                for k, v in speakers.items():
                    lst = by_g[v["gender"]] or by_g["male"] or by_g["female"] or ["en-US-AriaNeural"]
                    pick[k] = lst[used[v["gender"]] % len(lst)]; used[v["gender"]] += 1
            async def all_edge():
                sem = asyncio.Semaphore(6)
                async def one(i, s):
                    async with sem:
                        slot = (s["end"] - s["start"]) * 1000
                        a = await edge_synth(dst[i], pick[spk_of.get(i, 0)])
                        d = len(a) / SR * 1000
                        if d > slot * 1.08:
                            rate = int(min(45, (d / slot - 1) * 100)); a = await edge_synth(dst[i], pick[spk_of.get(i, 0)], rate)
                        wavs[i] = a
                await asyncio.gather(*[one(i, s) for i, s in enumerate(segs)])
            asyncio.run(all_edge())
        T["voice"] = round(time.time() - ts, 1)
        # mix
        stage("mix", 88, "Syncing and mixing")
        ts = time.time()
        n_out = int(total_ms / 1000 * SR) + SR
        track = np.zeros(n_out, dtype=np.float32)
        v24 = np.interp(np.arange(0, len(v44), vsr / SR), np.arange(len(v44)), v44).astype(np.float32)
        for i, s in enumerate(segs):
            if i not in wavs: continue
            nxt = segs[i + 1]["start"] if i + 1 < len(segs) else total_ms / 1000
            a = fit_audio(wavs[i], (s["end"] - s["start"]) * 1000, (nxt - s["start"]) * 1000 + 150)
            orig = v24[int(s["start"] * SR):int(s["end"] * SR)]
            g = min(4.0, max(0.25, rms(orig) / max(rms(a), 1e-4))) if len(orig) else 1.0
            a = a * g
            fade = min(240, len(a) // 4)
            if fade > 0: a[:fade] *= np.linspace(0, 1, fade); a[-fade:] *= np.linspace(1, 0, fade)
            st = int(s["start"] * SR); en = min(n_out, st + len(a)); track[st:en] += a[:en - st]
        if bgp:
            bg, bsr = sf.read(bgp, dtype="float32")
            if bg.ndim > 1: bg = bg.mean(1)
            bg = np.interp(np.arange(0, len(bg), bsr / SR), np.arange(len(bg)), bg).astype(np.float32) * mvol
            m = min(len(bg), n_out); track[:m] += bg[:m]
        pk = np.max(np.abs(track)) + 1e-9
        if pk > 0.98: track = track / pk * 0.98
        sf.write(f"{w}/dubbed.wav", track[:int(total_ms / 1000 * SR)], SR)
        T["mix"] = round(time.time() - ts, 1)
        stage("finalize", 95, "Finalizing")
        ts = time.time()
        hasv = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_type",
                               "-of", "csv=p=0", src], capture_output=True, text=True).stdout.strip()
        if hasv:
            out = f"{w}/out.mp4"
            sh("ffmpeg", "-y", "-i", src, "-i", f"{w}/dubbed.wav", "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
               "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-shortest", out)
        else:
            out = f"{w}/out.mp3"; sh("ffmpeg", "-y", "-i", f"{w}/dubbed.wav", "-b:a", "192k", out)
        T["finalize"] = round(time.time() - ts, 1); T["total"] = round(time.time() - t0, 1)
        set_status(jid, state="done", stage="done", v=8, progress=100, msg="Done", eta_sec=0, file=os.path.basename(out),
                   lines=lines, timings=T, asr=ASR_USED, src_lang=getattr(info, "language", None),
                   speakers=[{"id": k, "gender": v["gender"]} for k, v in speakers.items()])
        for junk in ("in.wav", "in16.wav", "c.wav", "dubbed.wav"):
            try: os.remove(f"{w}/{junk}")
            except OSError: pass
    except Exception as e:
        tb = traceback.format_exc(); print(tb)
        set_status(jid, state="error", progress=0, msg=f"Dubbing failed: {str(e)[:250]}", where=tb[-800:], timings=T)
    finally:
        if sep_proc is not None:
            try: sep_proc.kill()
            except Exception: pass

def worker():
    while True:
        jid, src, lang, opts = Q.get()
        try:
            st = get_status(jid) or {}
            if st.get("state") in ("done", "error", "cancelled"): continue
            run_job(jid, src, lang, opts)
        except Exception:
            traceback.print_exc()
        finally:
            Q.task_done()

def requeue_unfinished():
    """After a restart (free Studio restarts every 4 h), re-run jobs that were queued/running."""
    pend = []
    for jid in os.listdir(JOBS):
        st = get_status(jid)
        if not st or st.get("state") not in ("queued", "running"): continue
        req = os.path.join(JOBS, jid, "request.json")
        if not os.path.exists(req):
            set_status(jid, state="error", msg="Server restarted, please try again"); continue
        with open(req) as f: r = json.load(f)
        pend.append((st.get("created", 0), jid, r))
    for _, jid, r in sorted(pend):
        set_status(jid, state="queued", stage="queued", progress=1, msg="Server restarted, resuming…")
        Q.put((jid, r["src"], r["lang"], r["opts"]))

def cleanup_old(days=3):
    cut = time.time() - days * 86400
    for jid in os.listdir(JOBS):
        p = os.path.join(JOBS, jid)
        try:
            if os.path.getmtime(p) < cut:
                subprocess.run(["rm", "-rf", p])
        except OSError: pass

def warmup():
    try:
        with _MLOCK:
            load_xtts()
            if not os.path.exists(GROQ_KEY_FILE): load_asr()
        print("warmup: models loaded", flush=True)
    except Exception: traceback.print_exc()

# ---------------------------------------------------------------- API
from fastapi import FastAPI, UploadFile, Form, HTTPException, File
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from typing import Optional

web = FastAPI(title="VoiceDub (Lightning)")
web.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
vcache = {}

@web.on_event("startup")
def _startup():
    cleanup_old()
    threading.Thread(target=worker, daemon=True).start()
    requeue_unfinished()
    if os.environ.get("VD_WARMUP", "1") == "1": threading.Thread(target=warmup, daemon=True).start()

def srt(lines, which):
    f = lambda t: "%02d:%02d:%02d,%03d" % (t // 3600, t % 3600 // 60, t % 60, int((t % 1) * 1000))
    return "\n".join(f"{i+1}\n{f(l['start'])} --> {f(l.get('end', l['start'] + 2))}\n{l[which]}\n" for i, l in enumerate(lines))

@web.get("/")
def root():
    return {"ok": True, "version": 3, "host": "lightning", "uptime_sec": int(time.time() - STARTED),
            "queue": Q.qsize(), "models_loaded": M.xtts is not None}

@web.get("/debug")
def debug():
    import torch
    ps = subprocess.run(["ps", "-eo", "pcpu,pmem,etimes,args", "--sort=-pcpu"], capture_output=True, text=True).stdout.splitlines()[:12]
    return {"load": os.getloadavg(), "cpus": os.cpu_count(), "torch_threads": torch.get_num_threads(),
            "top": [l[:160] for l in ps], "queue": Q.qsize()}

@web.get("/languages")
def languages():
    return [{"code": k, "name": v, "engine": "clone"} for k, v in XTTS_LANGS.items()] + \
           [{"code": k, "name": v[0], "engine": "neural"} for k, v in NEURAL_LANGS.items()]

STUDIO_F = ["Claribel Dervla", "Daisy Studious", "Gracie Wise", "Tammie Ema", "Alison Dietlinde", "Ana Florence",
            "Annmarie Nele", "Asya Anara", "Brenda Stern", "Gitta Nikolina", "Sofia Hellen", "Tammy Grit"]
STUDIO_M = ["Andrew Chipper", "Badr Odhiambo", "Dionisio Schuyler", "Royston Min", "Viktor Eka", "Abrahan Mack",
            "Adde Michal", "Baldur Sanjin", "Craig Gutsy", "Damien Black", "Gilberto Mathias", "Ilkin Urbano"]

@web.get("/voices")
async def voices(lang: str = "en"):
    out = []
    if lang in XTTS_LANGS:
        out += [{"id": n, "name": n + " (Studio)", "gender": "female", "engine": "xtts"} for n in STUDIO_F]
        out += [{"id": n, "name": n + " (Studio)", "gender": "male", "engine": "xtts"} for n in STUDIO_M]
    try:
        if lang not in vcache: vcache[lang] = await edge_voices(lang)
        out += vcache[lang]
    except Exception as e:
        print("voices", e)
    return out

PREVIEW_EN = "Hello! This is how your video will sound when it is dubbed with my voice."
PREVIEW_FIXED = {"hi": "नमस्ते! आपका वीडियो मेरी आवाज़ में डब होकर कुछ ऐसा सुनाई देगा।", "en": PREVIEW_EN}
ptext = {}

async def preview_text(lang):
    if lang in PREVIEW_FIXED: return PREVIEW_FIXED[lang]
    if lang in ptext: return ptext[lang]
    try: ptext[lang] = (await asyncio.to_thread(translate_all, [PREVIEW_EN], lang))[0]
    except Exception: return PREVIEW_EN
    return ptext[lang]

def _xtts_preview(text, lang, speaker, path):
    import numpy as np, soundfile as sf
    if not _MLOCK.acquire(timeout=75):
        raise TimeoutError("busy")
    try:
        if os.path.exists(path): return
        m = load_xtts()
        sp = m.speaker_manager.speakers[speaker]
        out = m.inference(normalize(text, lang), lang, sp["gpt_cond_latent"], sp["speaker_embedding"],
                          temperature=0.7, enable_text_splitting=True)
        sf.write(path + ".tmp.wav", np.asarray(out["wav"], dtype=np.float32), 24000)
        os.replace(path + ".tmp.wav", path)
    finally:
        _MLOCK.release()

@web.get("/preview")
async def preview(lang: str = "hi", voice_id: str = ""):
    import edge_tts
    if not voice_id: raise HTTPException(400, "voice_id required")
    text = await preview_text(lang)
    key = hashlib.md5(f"{lang}|{voice_id}|{text}".encode()).hexdigest()[:16]
    if "Neural" in voice_id:
        path = f"{PREV}/{key}.mp3"
        if not os.path.exists(path):
            await edge_tts.Communicate(text, voice_id).save(path + ".tmp")
            os.replace(path + ".tmp", path)
        return FileResponse(path, media_type="audio/mpeg")
    if lang not in XTTS_LANGS: raise HTTPException(400, "Studio voices need a voice-clone language")
    if voice_id not in STUDIO_F + STUDIO_M: raise HTTPException(404, "Unknown voice")
    path = f"{PREV}/{key}.wav"
    if not os.path.exists(path):
        try: await asyncio.to_thread(_xtts_preview, text, lang, voice_id, path)
        except KeyError: raise HTTPException(404, "Unknown voice")
        except TimeoutError: raise HTTPException(503, "Server is busy dubbing a video, try the preview again in a minute")
    return FileResponse(path, media_type="audio/wav")

@web.post("/dub")
async def dub(file: UploadFile = File(...), lang: str = Form("hi"), keep_music: bool = Form(True),
              voice_mode: str = Form("clone"), voice_id: str = Form(""), music_volume: float = Form(1.0),
              quality: str = Form("fast"), voice_sample: Optional[UploadFile] = File(None)):
    if lang not in XTTS_LANGS and lang not in NEURAL_LANGS: raise HTTPException(400, "Unsupported language")
    jid = uuid.uuid4().hex[:12]; d = os.path.join(JOBS, jid); os.makedirs(d)
    ext = os.path.splitext(file.filename or "x.mp4")[1] or ".mp4"; src = f"{d}/src{ext}"
    with open(src, "wb") as f:
        while chunk := await file.read(1 << 20): f.write(chunk)
    opts = {"voice_mode": voice_mode, "voice_id": voice_id, "keep_music": keep_music,
            "music_volume": max(0.0, min(1.5, music_volume)), "quality": quality}
    if voice_sample is not None and voice_sample.filename:
        sp = f"{d}/sample{os.path.splitext(voice_sample.filename)[1] or '.wav'}"
        with open(sp, "wb") as f:
            while chunk := await voice_sample.read(1 << 20): f.write(chunk)
        opts["sample"] = sp
    with open(f"{d}/request.json", "w") as f: json.dump({"src": src, "lang": lang, "opts": opts}, f)
    ahead = Q.qsize() + (1 if any((s or {}).get("state") == "running" for s in list(_JOBS.values())) else 0)
    set_status(jid, state="queued", stage="queued", progress=1, created=time.time(),
               msg="Queued" if not ahead else f"Waiting for {ahead} dub(s) ahead")
    Q.put((jid, src, lang, opts))
    return {"job_id": jid}

@web.get("/status/{jid}")
async def status(jid: str):
    if not re.fullmatch(r"[0-9a-f]{12}", jid): raise HTTPException(404, "Job not found")
    st = get_status(jid)
    if st is None: raise HTTPException(404, "Job not found")
    st = dict(st); st.pop("where", None); return st

@web.get("/result/{jid}")
async def result(jid: str):
    st = get_status(jid) if re.fullmatch(r"[0-9a-f]{12}", jid) else None
    if not st or st.get("state") != "done": raise HTTPException(409, "Not ready")
    return FileResponse(os.path.join(JOBS, jid, st["file"]), filename=f"voicedub_{jid}_{st['file']}")

@web.get("/srt/{jid}")
async def subtitles(jid: str, which: str = "dst"):
    st = get_status(jid) if re.fullmatch(r"[0-9a-f]{12}", jid) else None
    if not st or not st.get("lines"): raise HTTPException(409, "Not ready")
    return PlainTextResponse(srt(st["lines"], "src" if which == "src" else "dst"), media_type="application/x-subrip")

app = web
