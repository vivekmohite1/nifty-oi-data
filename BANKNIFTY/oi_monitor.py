#!/usr/bin/env python3
"""OI Record monitor (Angel One SmartAPI) for NIFTY, BANKNIFTY and CRUDEOIL.

एकच कोड तिन्ही फोल्डरमध्ये कॉपी करा. फोल्डरच्या नावावरून (NIFTY / BANKNIFTY / CRUDEOIL)
कोडला कळतं की कोणता instrument चालवायचा. हा कोड कोणतीही order लावत नाही.

चालवा:      python oi_monitor.py
नमुना test: python oi_monitor.py --demo   (खोटा डेटा, login लागत नाही)
"""
import os, sys, json, time, socket, subprocess, argparse, random, math, shutil
import datetime as dt
from pathlib import Path
import pandas as pd
import requests

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

BASE = Path(__file__).resolve().parent
MACHINE = os.getenv("MACHINE_NAME", socket.gethostname())
MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
COLS = ["ts", "machine", "expiry", "strike", "type", "oi", "volume", "ltp", "spot"]
PRESETS = {
    "NIFTY": {"title": "Nifty", "exch": "NFO", "name": "NIFTY", "spot": ["NSE", "99926000"], "gap": 500,
              "session": ["09:15", "15:30"], "push_min": 2},
    "BANKNIFTY": {"title": "BankNifty", "exch": "NFO", "name": "BANKNIFTY", "spot": ["NSE", "99926009"], "gap": 1000,
                  "session": ["09:15", "15:30"], "push_min": 7},
    "CRUDEOIL": {"title": "Crude Oil", "exch": "MCX", "name": "CRUDEOIL", "spot": None, "gap": 500,
                 "session": ["09:00", "23:30"], "push_min": 12},
}
WD = ["सोम", "मंगळ", "बुध", "गुरु", "शुक्र", "शनि", "रवि"]
ARGS, CFG = None, None
SIM = {"now": None}
OUT = BASE


def now():
    return SIM["now"] or dt.datetime.now().replace(microsecond=0)


def hm(m):
    return f"{int(m) // 60:02d}:{int(m) % 60:02d}"


def inr(x):
    s = f"{int(round(x))}"
    neg = s.startswith("-")
    s = s.lstrip("-")
    if len(s) > 3:
        head, tail, parts = s[:-3], s[-3:], []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return ("-" if neg else "") + s


def load_cfg():
    p = BASE / "config.json"
    user = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    ins = str(user.get("instrument") or BASE.name).upper()
    if ins not in PRESETS:
        raise SystemExit(f"फोल्डरचं नाव NIFTY, BANKNIFTY किंवा CRUDEOIL असं असावं (आत्ता: {BASE.name}).")
    cfg = {"git_sync": True, "interval_sec": 60, "sudden_oi_pct": 4, "sudden_px_pct": 10, "calm_oi_pct": 2,
           "keep_days": 14, "days_shown": 5, **PRESETS[ins], "ins": ins}
    if "level_gap" in user:
        cfg["gap"] = user["level_gap"]
    for k in ("session", "git_sync", "interval_sec", "sudden_oi_pct", "sudden_px_pct", "calm_oi_pct", "days_shown"):
        if k in user:
            cfg[k] = user[k]
    return cfg


def sess(cfg):
    f = lambda s: int(s[:2]) * 60 + int(s[3:5])
    return f(cfg["session"][0]), f(cfg["session"][1])


# ---------------------------------------------------------------- login / master / chain
def login():
    import pyotp
    from SmartApi import SmartConnect
    for _ in range(5):
        try:
            api = SmartConnect(api_key=os.environ["ANGEL_API_KEY"])
            r = api.generateSession(os.environ["ANGEL_CLIENT_CODE"], os.environ["ANGEL_PASSWORD"],
                                    pyotp.TOTP(os.environ["ANGEL_TOTP_SECRET"]).now())
            if r and r.get("status"):
                print("Angel login OK")
                return api
            print("login अयशस्वी:", r)
        except Exception as e:
            print("login error:", e)
        time.sleep(30)
    raise SystemExit("Angel login 5 प्रयत्नांनंतरही झाला नाही. variables तपासा.")


def load_master(cfg):
    cache = BASE / "cache"
    cache.mkdir(exist_ok=True)
    f = cache / f"master_{cfg['ins']}_{now().date()}.json"
    if not f.exists():
        print("Instrument master डाउनलोड होतोय ...")
        r = requests.get(MASTER_URL, timeout=180)
        r.raise_for_status()
        rows = [x for x in r.json() if x.get("exch_seg") == cfg["exch"] and x.get("name") == cfg["name"]]
        for old in cache.glob(f"master_{cfg['ins']}_*.json"):
            old.unlink()
        f.write_text(json.dumps(rows), encoding="utf-8")
    return json.loads(f.read_text(encoding="utf-8"))


def isopt(x):
    return x["symbol"].endswith(("CE", "PE"))


def prep_chain(master, today):
    rows = []
    for x in master:
        try:
            x["_e"] = dt.datetime.strptime(x["expiry"], "%d%b%Y").date()
            rows.append(x)
        except Exception:
            pass
    opts = [x for x in rows if isopt(x) and x["_e"] >= today]
    futs = sorted([x for x in rows if not isopt(x) and str(x.get("instrumenttype", "")).startswith("FUT")
                   and x["_e"] >= today], key=lambda x: x["_e"])
    monthly = {}
    for e in sorted({x["_e"] for x in opts}):
        monthly[(e.year, e.month)] = e  # प्रत्येक महिन्याचा शेवटचा expiry = monthly expiry
    return {"opts": opts, "futs": futs, "exps": sorted(monthly.values())[:2]}


def make_chain(pre, spot):
    exps = set(pre["exps"])
    raw = sorted(float(x["strike"]) for x in pre["opts"] if x["_e"] in exps)
    if not raw:
        raise SystemExit("Option contracts सापडले नाहीत.")
    med = raw[len(raw) // 2]
    div = 100.0 if abs(med / 100 - spot) < abs(med - spot) else 1.0
    chain = {(x["_e"].isoformat(), float(x["strike"]) / div, x["symbol"][-2:]): x["token"]
             for x in pre["opts"] if x["_e"] in exps}
    return {"exps": pre["exps"], "chain": chain}


# ---------------------------------------------------------------- data fetch / store
def quotes(api, exch, tokens):
    got = {}
    for i in range(0, len(tokens), 50):
        r = api.getMarketData("FULL", {exch: tokens[i:i + 50]})
        if not r or not r.get("status"):
            raise RuntimeError(f"getMarketData: {r}")
        for q in r["data"]["fetched"]:
            got[str(q["symbolToken"])] = q
        time.sleep(0 if ARGS.demo else 1.1)  # API मर्यादा: सुमारे 1 request/सेकंद
    return got


def get_spot(api, cfg, pre):
    if cfg["spot"]:
        ex, tk = cfg["spot"]
    else:
        ex, tk = cfg["exch"], pre["futs"][0]["token"]  # Crude: जवळचा futures = आधारभूत भाव
    q = quotes(api, ex, [tk])
    return float(q[tk]["ltp"])


def snapshot(api, cfg, pre, ch):
    spot = get_spot(api, cfg, pre)
    g = cfg["gap"]
    L = math.floor(spot / g) * g
    toks = {}
    for e in ch["exps"]:
        for j in range(-3, 5):  # भोवतालचे 8 स्तर
            for t in ("CE", "PE"):
                key = (e.isoformat(), float(L + j * g), t)
                if key in ch["chain"]:
                    toks[ch["chain"][key]] = key
    q = quotes(api, cfg["exch"], list(toks))
    ts, rows = now(), []
    for tk, (e, k, t) in toks.items():
        x = q.get(tk)
        if x:
            rows.append([ts, MACHINE, e, k, t, float(x.get("opnInterest") or 0), float(x.get("tradeVolume") or 0),
                         float(x["ltp"]), spot])
    return pd.DataFrame(rows, columns=COLS)


def tag(df, st):
    df["date"] = df["ts"].dt.date
    df["m"] = df["ts"].dt.hour * 60 + df["ts"].dt.minute - st
    return df


def save_rows(new):
    d = OUT / "data"
    d.mkdir(exist_ok=True)
    f = d / f"{now().date()}_{MACHINE}.csv"
    new.to_csv(f, mode="a", header=not f.exists(), index=False)


def load_history(cfg, st):
    d = OUT / "data"
    d.mkdir(exist_ok=True)
    cutoff = str(now().date() - dt.timedelta(days=cfg["keep_days"]))
    parts = [pd.read_csv(f, parse_dates=["ts"]) for f in sorted(d.glob("*.csv")) if f.name[:10] >= cutoff]
    if not parts:
        return tag(pd.DataFrame(columns=COLS).astype({"ts": "datetime64[ns]"}), st)
    df = pd.concat(parts, ignore_index=True)
    df["expiry"] = df["expiry"].astype(str)
    return tag(df.sort_values("ts").reset_index(drop=True), st)


# ---------------------------------------------------------------- analysis
def arr(sub, k, t, col, N):
    s = sub[(sub["strike"] == k) & (sub["type"] == t)].drop_duplicates("m", keep="last").set_index("m")[col]
    s = s.reindex(range(N)).ffill().bfill()
    return [None if pd.isna(v) else float(v) for v in s]


def day_data(df, d, e, ks, today):
    """एका दिवसाचा डेटा (प्रत्येक मिनिट). जुन्या दिवसांसाठी फक्त [सुरुवात, शेवट]."""
    dfd = df[df["date"] == d]
    sub = dfd[dfd["expiry"] == e]
    if sub.empty or int(dfd["m"].max()) < 0:
        return None
    N = int(dfd["m"].max()) + 1
    cur = d == today
    pick = (lambda a: a) if cur else (lambda a: [a[0], a[-1]])
    sp_s = dfd.drop_duplicates("m", keep="last").set_index("m")["spot"].reindex(range(N)).ffill().bfill()
    sp = pick([None if pd.isna(v) else float(v) for v in sp_s])
    lv = [{"k": k, **{t.lower(): {c: pick(arr(sub, k, t, col, N)) for c, col in (("o", "oi"), ("v", "volume"), ("p", "ltp"))}
                      for t in ("CE", "PE")}} for k in ks]
    return {"sp": sp, "lv": lv, "N": len(sp)}


def coverage(tsub, st, en, i):
    real = set(int(m) for m in tsub["m"])
    out = []
    for a in range(0, en - st, 60):
        z = min(a + 60, en - st, i + 1)
        out.append(True if (a > i or z <= a) else sum(1 for m in range(a, z) if m in real) >= 0.8 * (z - a))
    return out


def sig(o, p, i, n, typ):
    if i - n < 0 or any(v is None for v in (o[i], o[i - n], p[i], p[i - n])):
        return None
    do, dp = o[i] - o[i - n], p[i] - p[i - n]
    base = o[i] - do
    pc = do / base * 100 if base > 0 else 0.0
    od, pu = do > 0, dp > 0
    if typ == "CE":
        d, tx = ((2, "Call sellers बाहेर पडतायत") if (not od and pu) else (-2, "Call sellers जमा होतायत") if (od and not pu)
                 else (1, "नवीन Call खरेदी") if (od and pu) else (0, "Call खरेदीदार बाहेर"))
    else:
        d, tx = ((-2, "Put sellers बाहेर पडतायत") if (not od and pu) else (2, "Put sellers जमा होतायत") if (od and not pu)
                 else (-1, "नवीन Put खरेदी") if (od and pu) else (1, "Put खरेदीदार बाहेर"))
    return {"pc": pc, "dp": dp, "d": d, "tx": tx}


def judge(D, L, U, cfg, st, nreal, real):
    """दर 15 मिनिटांचा दिशा संकेत (वर / खाली / रेंज)."""
    i = D["N"] - 1
    j = i - i % 15
    lv = {x["k"]: x for x in D["lv"]}
    near = lambda c: any((c + d) in real for d in range(-2, 3))
    if nreal < 20 or j - 15 < 0 or not near(j) or not near(j - 15) or L not in lv or U not in lv:
        return {"cls": "", "text": "● डेटा जमा होतोय, थोड्या वेळाने दिशा दिसेल",
                "sub": f"{inr(L)} ते {inr(U)} | कोड नुकताच सुरू झाला किंवा मधे बंद होता, पुढचा आढावा {hm(st + j + 15)} ला"}, []
    arrow = lambda d: '<span class="up">▲ वर</span>' if d > 0 else '<span class="dn">▼ खाली</span>' if d < 0 else "● तटस्थ"
    sc, big, rs = 0, 0, []
    for lab, k, t in ((f"{inr(U)} Call", U, "CE"), (f"{inr(L)} Put", L, "PE")):
        a = lv[k][t.lower()]
        s = sig(a["o"], a["p"], j, 15, t)
        if s and abs(s["pc"]) >= cfg["calm_oi_pct"]:
            sc += s["d"]
            big += 1
            rs.append(f"{lab}: {s['tx']} (OI {s['pc']:+.1f}%, भाव {s['dp']:+.1f}) → {arrow(s['d'])}")
        else:
            rs.append(f"{lab}: शांत, मोठा बदल नाही")
    mo = D["sp"][j] - D["sp"][j - 15]
    mo_big = abs(mo) / D["sp"][j] * 100 >= 0.05
    if mo_big:
        sc += 1 if mo > 0 else -1
    rs.append(f"{cfg['title']} 15 मिनिटांत {mo:+.1f} → {arrow(mo if mo_big else 0)}")
    if big == 0 or sc == 0:
        cls, text = "", "● रेंजमध्येच, स्पष्ट दिशा नाही"
    elif sc >= 3:
        cls, text = "up", f"▲ वर ({inr(U)} कडे) जाण्याची शक्यता जास्त"
    elif sc > 0:
        cls, text = "up", f"▲ थोडा वरचा झुकाव ({inr(U)} कडे)"
    elif sc <= -3:
        cls, text = "dn", f"▼ खाली ({inr(L)} कडे) जाण्याची शक्यता जास्त"
    else:
        cls, text = "dn", f"▼ थोडा खालचा झुकाव ({inr(L)} कडे)"
    return {"cls": cls, "text": text,
            "sub": f"{inr(L)} ते {inr(U)} | {hm(st + j)} चा 15 मिनिटांचा आढावा, पुढचा {hm(st + j + 15)} ला"}, rs


def sudden_check(D, L, U, cfg, real):
    """5 मिनिटांत अचानक मोठा बदल (फक्त वरचा आणि खालचा स्तर)."""
    i = D["N"] - 1
    lv = {x["k"]: x for x in D["lv"]}
    near1 = lambda c: any((c + d) in real for d in (-1, 0, 1))
    if sum(1 for c in range(i - 5, i + 1) if c in real) < 4 or not near1(i) or not near1(i - 5) or L not in lv or U not in lv:
        return None
    best = None
    for k, t in ((U, "CE"), (U, "PE"), (L, "CE"), (L, "PE")):
        a = lv[k][t.lower()]
        s = sig(a["o"], a["p"], i, 5, t)
        if not s:
            continue
        b = a["p"][i] - s["dp"]
        pp = abs(s["dp"] / b * 100) if b > 0.5 else 0
        if abs(s["pc"]) >= cfg["sudden_oi_pct"] or pp >= cfg["sudden_px_pct"]:
            mg = max(abs(s["pc"]), pp / 2.5)
            if not best or mg > best["mg"]:
                best = {"mg": mg, "k": k, "t": t, "s": s}
    return best


def alert(text):
    print("\n!!!", text, "\n")
    if ARGS.demo:
        return
    try:
        import winsound
        for _ in range(3):
            winsound.Beep(1000, 350)
            time.sleep(0.1)
    except Exception:
        print("\a\a\a")
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", json={"chat_id": chat, "text": text}, timeout=10)
        except Exception as e:
            print("Telegram error:", e)


def update_sudden(state, best, ts, cfg):
    if best:
        key = (best["k"], best["t"], best["s"]["d"])
        last = state["last"].get(key)
        if last is None or (ts - last).total_seconds() >= 600:
            state["last"][key] = ts
            s = best["s"]
            side = "Call" if best["t"] == "CE" else "Put"
            state["sudden"] = {"t": ts.strftime("%H:%M"), "at": ts, "tx": s["tx"], "d": s["d"],
                               "msg": f"{inr(best['k'])} {side}: 5 मिनिटांत OI {s['pc']:+.1f}%, भाव {s['dp']:+.1f}"}
            word = "वर" if s["d"] > 0 else "खाली" if s["d"] < 0 else "अस्पष्ट"
            alert(f"{cfg['title']} अचानक मोठा बदल {state['sudden']['t']}: {state['sudden']['msg']} ({s['tx']}) → बाजार {word}")
            rec = OUT / "records"
            rec.mkdir(exist_ok=True)
            with open(rec / f"alerts_{ts.date()}_{MACHINE}.csv", "a", encoding="utf-8") as f:
                f.write(f"{ts},{cfg['ins']},{state['sudden']['msg']},{s['tx']},{word}\n")
    if state["sudden"] and (ts - state["sudden"]["at"]).total_seconds() > 900:
        state["sudden"] = None


def build_data(df, cfg, ch, state):
    st, en = sess(cfg)
    g = cfg["gap"]
    today = df["date"].max()
    dates = sorted(df["date"].unique())[-cfg["days_shown"]:][::-1]
    tdf = df[df["date"] == today]
    spot = float(tdf["spot"].iloc[-1])
    L = int(math.floor(spot / g) * g)
    U = L + g
    ks = [L - g, L, U, U + g]
    ts = tdf["ts"].max().to_pydatetime()
    exps = []
    for n, e in enumerate(ch["exps"]):
        es = e.isoformat()
        days = [day_data(df, d, es, ks, today) for d in dates]
        D = days[0]
        banner, reasons, sud, cov, rl = {"cls": "", "text": "● अजून डेटा आलेला नाही", "sub": ""}, [], None, [], []
        if D:
            tsub = tdf[tdf["expiry"] == es]
            i = D["N"] - 1
            nreal = int(tsub["m"].nunique())
            real = set(int(m) for m in tsub["m"])
            banner, reasons = judge(D, L, U, cfg, st, nreal, real)
            cov = coverage(tsub, st, en, i)
            rl = [1 if m in real else 0 for m in range(D["N"])]
            if n == 0:  # आवाज आणि अचानक बदल फक्त चालू महिन्याच्या expiry साठी
                update_sudden(state, sudden_check(D, L, U, cfg, real), ts, cfg)
                sud = state["sudden"] and {k: state["sudden"][k] for k in ("t", "msg", "tx", "d")}
        exps.append({"label": e.strftime("%d %b %Y"), "days": days, "cov": cov, "rl": rl, "banner": banner,
                     "reasons": reasons, "sudden": sud})
    labels = [f"{WD[d.weekday()]} {d.day} {d.strftime('%b')}" + (" (आज)" if d == today else "") for d in dates]
    return {"ins": {"n": cfg["title"], "g": g, "st": st, "en": en}, "gen": int(time.time()), "days": labels, "L": L, "exps": exps}


def write_data(data):
    txt = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    (OUT / "data.js").write_text("window.DATA=" + txt + ";", encoding="utf-8")


# ---------------------------------------------------------------- records (CSV)
HCOLS = ["date", "expiry", "level", "side", "block", "partial", "oi_end", "oi_change", "volume", "ltp_end", "ltp_change",
         "spot_end", "spot_change"]
DCOLS = ["date", "expiry", "level", "side", "oi_end", "oi_change", "volume", "ltp_close", "ltp_change", "spot_close"]


def write_records(df, cfg, ch):
    if df.empty:
        return
    st, en = sess(cfg)
    g = cfg["gap"]
    rec = OUT / "records"
    rec.mkdir(exist_ok=True)
    today = df["date"].max()
    spot = float(df[df["date"] == today]["spot"].iloc[-1])
    L = math.floor(spot / g) * g
    ks = [L + j * g for j in range(-3, 5)]
    r2 = lambda x: None if x is None else round(x, 2)
    dy, dates = [], sorted(df["date"].unique())
    for d in dates:
        hr = []
        fp = rec / f"hourly_{d}_{MACHINE}.csv"
        for e in ch["exps"]:
            es = e.isoformat()
            D = day_data(df, d, es, ks, d)
            if not D:
                continue
            i = D["N"] - 1
            for lvl in D["lv"]:
                for t in ("CE", "PE"):
                    a = lvl[t.lower()]
                    if a["o"][0] is None:
                        continue
                    dy.append([str(d), es, lvl["k"], t, r2(a["o"][i]), r2(a["o"][i] - a["o"][0]), r2(a["v"][i]),
                               r2(a["p"][i]), r2(a["p"][i] - a["p"][0]), r2(D["sp"][i])])
                    for b in range(0, en - st, 60):
                        if b > i:
                            break
                        z = min(b + 60, en - st, i)
                        hr.append([str(d), es, lvl["k"], t, f"{hm(st + b)}-{hm(min(st + b + 60, en))}",
                                   int(min(b + 60, en - st) > i), r2(a["o"][z]), r2(a["o"][z] - a["o"][b]),
                                   r2(a["v"][z] - a["v"][b]), r2(a["p"][z]), r2(a["p"][z] - a["p"][b]),
                                   r2(D["sp"][z]), r2(D["sp"][z] - D["sp"][b])])
        if hr and (d == today or not fp.exists()):
            pd.DataFrame(hr, columns=HCOLS).to_csv(fp, index=False)
    if dy:
        f = rec / f"daily_{MACHINE}.csv"
        new = pd.DataFrame(dy, columns=DCOLS)
        if f.exists():
            old = pd.read_csv(f)
            old = old[~old["date"].isin(new["date"].unique())]
            new = pd.concat([old, new], ignore_index=True)
        new.sort_values(["date", "expiry", "level", "side"]).to_csv(f, index=False)
    print("records लिहिले (records फोल्डर)")


# ---------------------------------------------------------------- git
def git(*a):
    r = subprocess.run(["git", *a], cwd=BASE, capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def git_pull():
    if ARGS.demo or not CFG["git_sync"]:
        return
    rc, out = git("pull", "--rebase", "--autostash")
    if rc:
        print("git pull ->", out[:200])


def git_push(msg):
    if ARGS.demo or not CFG["git_sync"]:
        return
    out = ""
    for _ in range(3):
        git("add", "data", "records")
        git("commit", "-m", msg)
        rc, out = git("push")
        if rc == 0:
            return
        git("pull", "--rebase", "--autostash")
        time.sleep(random.uniform(2, 8))
    print("git push अयशस्वी (डेटा PC वर सुरक्षित आहे):", out[:200])


# ---------------------------------------------------------------- demo (खोटा डेटा)
class FakeApi:
    def __init__(self, cfg, e1):
        self.spot = {"NIFTY": 25700.0, "BANKNIFTY": 59350.0, "CRUDEOIL": 7033.0}[cfg["ins"]]
        self.g, self.e1, self.oi, self.vol, self.r = cfg["gap"], e1.isoformat(), {}, {}, random.Random(5)

    def newday(self):
        self.vol = {}

    def getMarketData(self, mode, ex):
        (exch, toks), = ex.items()
        r, out = self.r, []
        self.spot += r.uniform(-1, 1) * self.g * 0.012
        for t in toks:
            if "|" not in t:
                q = {"ltp": self.spot}
            else:
                e, k, ty = t.split("|")
                k = float(k)
                base = 2e4 + 2e5 * math.exp(-abs(k - self.spot) / (self.g * 1.5))
                o = self.oi[t] = max(1000.0, self.oi.get(t, base) + r.uniform(-.52, .48) * base * .014)
                v = self.vol[t] = self.vol.get(t, 0) + r.uniform(0, .004) * base
                iv = max(self.spot - k, 0) if ty == "CE" else max(k - self.spot, 0)
                tv = self.spot * .011 * math.exp(-abs(self.spot - k) / (self.g * .8)) * (1 if e == self.e1 else 1.5)
                q = {"ltp": round(iv + tv, 1), "opnInterest": o, "tradeVolume": v}
            q["symbolToken"] = t
            out.append(q)
        return {"status": True, "data": {"fetched": out, "unfetched": []}}


def demo_master(cfg):
    today = dt.date.today()
    eom = lambda y, m: dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
    e1 = eom(today.year, today.month)
    e2 = eom(today.year + (today.month == 12), today.month % 12 + 1)
    g, sp = cfg["gap"], {"NIFTY": 25700, "BANKNIFTY": 59350, "CRUDEOIL": 7033}[cfg["ins"]]
    b0 = round(sp / g) * g
    rows = []
    for e in (e1, e2):
        for k in range(int(b0 - 8 * g), int(b0 + 9 * g), int(g)):
            for t in ("CE", "PE"):
                rows.append({"token": f"{e.isoformat()}|{k}|{t}", "symbol": f"{cfg['name']}{e:%d%b%y}{k}{t}".upper(),
                             "expiry": e.strftime("%d%b%Y").upper(), "strike": f"{k * 100}.000000", "lotsize": "1",
                             "instrumenttype": "OPTIDX", "name": cfg["name"], "exch_seg": cfg["exch"]})
    rows.append({"token": "FUT", "symbol": f"{cfg['name']}FUT", "expiry": e1.strftime("%d%b%Y").upper(), "strike": "-1.000000",
                 "lotsize": "1", "instrumenttype": "FUTCOM", "name": cfg["name"], "exch_seg": cfg["exch"]})
    return rows, e1


# ---------------------------------------------------------------- dashboard page
PAGE = r"""<!DOCTYPE html>
<html lang="mr"><head><meta charset="utf-8"><title>OI Record</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+Devanagari:wght@400;600;700&display=swap" rel="stylesheet">
<style>
:root{--bg:#f3f5f2;--sf:#fff;--ink:#17201b;--mute:#5d6b63;--line:#d9dfd9;--up:#0d7a45;--dn:#b3261e;--ac:#1c4d7a;--upbg:#e3f3ea;--dnbg:#fbe7e5}
@media (prefers-color-scheme:dark){:root{--bg:#101613;--sf:#18211c;--ink:#e8efe9;--mute:#9aa9a0;--line:#2c3a32;--up:#4cc489;--dn:#ff8a80;--ac:#7db4e6;--upbg:#173a28;--dnbg:#40201d}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:"Noto Sans Devanagari","Segoe UI",system-ui,sans-serif;line-height:1.5}
.w{max-width:1000px;margin:0 auto;padding:14px}
.top{display:flex;flex-wrap:wrap;gap:4px 20px;align-items:baseline;justify-content:space-between;border-bottom:2px solid var(--ink);padding-bottom:8px}
h1{font-size:20px;margin:0}h2{font-size:16px;margin:0 0 6px}.sp{font-size:26px;font-weight:700}.m{color:var(--mute);font-size:13px}
.tabs{display:flex;gap:8px;margin:12px 0 0;flex-wrap:wrap}
.tabs button{flex:1;min-width:200px;padding:10px;font:inherit;font-weight:600;border:2px solid var(--line);background:var(--sf);color:var(--ink);border-radius:6px;cursor:pointer}
.tabs button.on{border-color:var(--ac);background:var(--ac);color:var(--bg)}
.row{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:10px 0 0}
.b{padding:4px 12px;font:inherit;font-size:13px;border:1px solid var(--line);background:var(--sf);color:var(--ink);border-radius:14px;cursor:pointer}
.b.on{background:var(--ink);color:var(--bg)}
section{background:var(--sf);border:1px solid var(--line);border-radius:6px;padding:12px;margin-top:12px}
.sc{overflow-x:auto;margin-top:8px}
table{border-collapse:collapse;font-size:13px;width:100%;white-space:nowrap}
th,td{padding:5px 8px;text-align:right;border-bottom:1px solid var(--line)}
th{color:var(--mute);font-weight:600}
th:first-child,td:first-child{text-align:left;position:sticky;left:0;background:var(--sf)}
.up{color:var(--up)}.dn{color:var(--dn)}
.sr td{background:var(--bg);font-weight:600;text-align:center}
.g td,.g th{border-bottom:0}.g td:first-child{font-weight:600;color:var(--ac)}
.lg{font-size:12px;color:var(--mute);margin-top:6px}
.stk{position:sticky;top:0;z-index:5;margin-top:12px}
.vb{padding:10px 14px;border-radius:6px;border:2px solid var(--line);background:var(--sf)}.vb.up{border-color:var(--up);background:var(--upbg)}.vb.dn{border-color:var(--dn);background:var(--dnbg)}
.vd{font-size:22px;font-weight:700}summary{cursor:pointer;font-weight:600}
.alr{margin-top:6px;padding:10px;border:2px solid var(--dn);border-radius:6px;background:var(--bg);font-size:14px}
ul{margin:6px 0 0;padding-left:20px;font-size:14px}
</style></head>
<body><div class="w">
<div class="top"><h1 id="ttl">OI Record</h1><div><span class="sp" id="sp"></span> <span class="m" id="tm">data.js वाचतोय ...</span></div></div>
<div class="tabs"><button id="t1" onclick="location.hash='p1'"></button><button id="t2" onclick="location.hash='p2'"></button></div>
<div class="stk" id="dir"></div>
<section id="dr2"></section>
<section><h2 id="h1"></h2><div class="row" id="mt"></div><div class="sc" id="live"></div>
<div class="lg">▲ = बाजार वर जाण्यास पोषक, ▼ = खाली जाण्यास पोषक. संकेत गेल्या 15 मिनिटांच्या OI आणि भावाच्या बदलावरून. Call OI घटणं = वर पोषक, Put OI घटणं = खाली पोषक.</div></section>
<section><h2 id="h2"></h2><div class="row" id="lv"></div><div class="sc" id="hr"></div>
<div class="lg">प्रत्येक तासाचा OI बदल, Volume आणि भावाचा बदल. (अपूर्ण) = त्या तासात कोड पूर्ण वेळ चालला नाही (उदा. PC बदलताना). बदलाचे कॉलम `-` असतील तर त्या वेळी डेटा नव्हता. शेवटचा कॉलम संपूर्ण दिवसाचा.</div></section>
<section><h2 id="h3"></h2><div class="sc" id="dy"></div>
<div class="lg">प्रत्येक दिवसाचा record बाजूबाजूला, आज डावीकडे. स्तर वरच्या चिप्सवरून बदला.</div></section>
</div>
<script>
const $=s=>document.querySelector(s);
let DATA=null,S={e:0,m:'o',k:null,open:false};
const f=(x,s)=>x==null||isNaN(x)?'-':(s&&x>0?'+':'')+Math.round(x).toLocaleString('en-IN');
const fp=x=>x==null||isNaN(x)?'-':(x>0?'+':'')+x.toFixed(1);
const p1=x=>x==null||isNaN(x)?'-':x.toFixed(1);
const hm=t=>String(t/60|0).padStart(2,'0')+':'+String(t%60).padStart(2,'0');
const cls=(v,t,m)=>m!='o'||!v||isNaN(v)?'':((t=='ce')==(v<0)?'up':'dn');
const dtx=d=>d>0?'<span class="up">▲ वर</span>':d<0?'<span class="dn">▼ खाली</span>':'● अस्पष्ट';
function sg(a,t,i){const o=a.o[i]-a.o[i-15],p=a.p[i]-a.p[i-15],pc=o/(a.o[i]-o)*100;
 if(isNaN(pc))return'● -';if(Math.abs(pc)<3)return'● शांत';const od=pc>0,pu=p>0;
 if(t=='ce')return od?(pu?'▲ नवीन खरेदी':'▼ sellers जमा'):(pu?'▲ sellers बाहेर':'● खरेदीदार बाहेर');
 return od?(pu?'▼ नवीन खरेदी':'▲ sellers जमा'):(pu?'▼ sellers बाहेर':'▲ खरेदीदार बाहेर')}
const kc=s=>s[0]=='▲'?'up':s[0]=='▼'?'dn':'';
function norm(){const z=a=>a.map(x=>x==null?NaN:x);
 DATA.exps.forEach(E=>E.days=E.days.map(D=>{if(!D)return null;D.sp=z(D.sp);D.lv.forEach(l=>['ce','pe'].forEach(t=>['o','v','p'].forEach(c=>l[t][c]=z(l[t][c]))));return D}))}
function live(D,E){
 const I=DATA.ins,i=D.N-1,m=S.m,nm=m=='o'?'OI':m=='v'?'Volume':'भाव';
 const ok=n=>[-2,-1,0,1,2].some(d=>E.rl&&E.rl[i-n+d]);
 const side=(x,t)=>{const a=x[t],A=a[m],s=ok(15)?sg(a,t,i):'● -';
  return'<td>'+(m=='p'?p1(A[i]):f(A[i]))+'</td>'+[5,15,60].map(n=>{const v=ok(n)?A[i]-A[i-n]:NaN;return'<td class="'+cls(v,t,m)+'">'+(m=='p'?fp(v):f(v,1))+'</td>'}).join('')+'<td class="'+kc(s)+'">'+s+'</td>'};
 let h='<table><tr class="g"><th></th><th colspan="5">Call</th><th colspan="5">Put</th></tr><tr><th>स्तर</th>'+('<th>'+nm+'</th><th>5 मि</th><th>15 मि</th><th>1 तास</th><th>संकेत</th>').repeat(2)+'</tr>',sh=0;
 D.lv.filter(x=>x.k==DATA.L||x.k==DATA.L+I.g).sort((a,b)=>b.k-a.k).forEach(x=>{
  if(!sh&&x.k<=D.sp[i]){h+='<tr class="sr"><td colspan="11">'+I.n+' '+f(D.sp[i])+'</td></tr>';sh=1}
  h+='<tr><td><b>'+x.k.toLocaleString('en-IN')+'</b></td>'+side(x,'ce')+side(x,'pe')+'</tr>'});
 return h+'</table>'}
function tbl(cols){
 const row=(lab,fn)=>'<tr><td>'+lab+'</td>'+cols.map(c=>{if(c.e)return'<td>-</td>';const r=fn(c);return'<td class="'+(r[1]||'')+'">'+r[0]+'</td>'}).join('')+'</tr>';
 const ss=(t,T)=>[
  row(T+' OI (अखेर)',c=>[f(c.l[t].o[c.z])]),
  row(T+' OI बदल',c=>{const v=c.l[t].o[c.z]-c.l[t].o[c.a];return[f(v,1),cls(v,t,'o')]}),
  row(T+' Volume',c=>[f(c.l[t].v[c.z]-c.l[t].v[c.a])]),
  row(T+' भाव (बदल)',c=>{const p=c.l[t].p;return[p1(p[c.z])+' ('+fp(p[c.z]-p[c.a])+')']})].join('');
 return'<table><tr><th></th>'+cols.map(c=>'<th>'+c.lab+'</th>').join('')+'</tr>'+ss('ce','Call')+ss('pe','Put')+row(DATA.ins.n+' (अखेर)',c=>[f(c.sp[c.z])+' ('+fp(c.sp[c.z]-c.sp[c.a])+')'])+'</table>'}
function hcols(D,E){
 const I=DATA.ins,i=D.N-1,l=D.lv.find(x=>x.k==S.k),c=[];let b=0;
 for(let t=I.st;t<I.en;t+=60,b++){const a=t-I.st,z=Math.min(t+60,I.en)-I.st,lab=hm(t)+' - '+hm(Math.min(t+60,I.en));
  c.push(a>i?{lab,e:1}:{lab:lab+(z>i?' (चालू)':'')+(E.cov[b]===false?' (अपूर्ण)':''),a,z:Math.min(z,i),l,sp:D.sp})}
 c.push({lab:'संपूर्ण दिवस',a:0,z:i,l,sp:D.sp});return c}
function dcols(E){return DATA.days.map((lab,d)=>{const D=E.days[d],l=D&&D.lv.find(x=>x.k==S.k);return l?{lab,a:0,z:D.N-1,l,sp:D.sp}:{lab,e:1}})}
function dirHtml(E){const b=E.banner,s=E.sudden;
 return'<div class="vb '+b.cls+'"><div class="vd">'+b.text+'</div><div class="m">'+b.sub+'</div></div>'
 +(s?'<div class="alr"><b>⚠ अचानक मोठा बदल '+s.t+'</b><br>'+s.msg+'<br>'+s.tx+' → बाजार '+dtx(s.d)+' जाण्याची शक्यता</div>':'')}
function dr2Html(E){return'<details'+(S.open?' open':'')+' ontoggle="S.open=this.open"><summary>कारणं (क्लिक करा)</summary><ul>'+E.reasons.map(r=>'<li>'+r+'</li>').join('')+'</ul><div class="lg">अचानक बदल = 5 मिनिटांत OI मध्ये ठराविक % किंवा भावात ठराविक % बदल. तेव्हा PC वर आवाज येतो (आणि Telegram सेट असेल तर फोनवर). हा फक्त OI आणि भावाच्या बदलावरून अंदाज आहे, खात्री नाही.</div></details>'}
function render(){
 if(!DATA)return;
 const I=DATA.ins,E=DATA.exps[S.e]||DATA.exps[0],D=E.days[0],keep=[...document.querySelectorAll('.sc')].map(e=>e.scrollLeft);
 const old=Date.now()/1000-DATA.gen>180;
 $('#ttl').textContent=I.n+' OI Record';
 $('#t1').textContent='पान 1: चालू महिना ('+DATA.exps[0].label+')';
 if(DATA.exps[1]){$('#t2').style.display='';$('#t2').textContent='पान 2: पुढचा महिना ('+DATA.exps[1].label+')'}else $('#t2').style.display='none';
 const on=DATA.exps[S.e]?S.e:0;$('#t1').className=on?'':'on';$('#t2').className=on?'on':'';
 $('#dir').innerHTML=dirHtml(E);$('#dr2').innerHTML=dr2Html(E);
 if(!D){['#live','#hr','#dy'].forEach(q=>$(q).innerHTML='अजून डेटा आलेला नाही');return}
 const i=D.N-1;
 $('#sp').textContent=f(D.sp[i]);
 $('#tm').textContent='शेवटचा अपडेट '+hm(I.st+i)+' | स्तरांचं अंतर '+I.g+(old?' | ⚠ कोड चालू नाही किंवा बाजार बंद':'');
 if(!D.lv.find(x=>x.k==S.k))S.k=DATA.L;
 const kk=S.k.toLocaleString('en-IN');
 $('#mt').innerHTML=[['o','OI बदल'],['v','Volume'],['p','भाव']].map(a=>'<button class="b'+(a[0]==S.m?' on':'')+'" onclick="setM(\''+a[0]+'\')">'+a[1]+'</button>').join(' ');
 $('#lv').innerHTML='<span class="m">स्तर निवडा (चारही स्तरांचा record):</span> '+D.lv.map(x=>'<button class="b'+(x.k==S.k?' on':'')+'" onclick="setK('+x.k+')">'+x.k.toLocaleString('en-IN')+'</button>').join(' ');
 $('#h1').textContent='आत्ता काय चालू आहे: '+(DATA.L+I.g).toLocaleString('en-IN')+' (वर) आणि '+DATA.L.toLocaleString('en-IN')+' (खाली) (5 मि, 15 मि, 1 तास)';
 $('#h2').textContent='आजचा दिवस तासाप्रमाणे: स्तर '+kk;
 $('#h3').textContent='रोजचा record बाजूबाजूला (शेवटचे '+DATA.days.length+' दिवस): स्तर '+kk;
 $('#live').innerHTML=live(D,E);$('#hr').innerHTML=tbl(hcols(D,E));$('#dy').innerHTML=tbl(dcols(E));
 document.querySelectorAll('.sc').forEach((e,j)=>e.scrollLeft=keep[j]||0)}
function setM(m){S.m=m;render()}
function setK(k){S.k=k;render()}
function fromHash(){S.e=location.hash=='#p2'?1:0}
addEventListener('hashchange',()=>{fromHash();render()});
function load(){const s=document.createElement('script');s.src='data.js?t='+Date.now();
 s.onload=()=>{try{DATA=window.DATA;norm();render()}catch(e){$('#tm').textContent='पेज दाखवताना चूक: '+e}s.remove()};
 s.onerror=()=>{$('#tm').textContent='data.js मिळाली नाही. कोड चालू आहे का?';s.remove()};document.head.appendChild(s)}
fromHash();load();setInterval(load,20000);
</script></body></html>
"""


def write_page():
    (OUT / "dashboard.html").write_text(PAGE, encoding="utf-8")


# ---------------------------------------------------------------- main
def main():
    global ARGS, CFG, OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="खोटा डेटा, login लागत नाही")
    ARGS = ap.parse_args()
    cfg = CFG = load_cfg()
    st, en = sess(cfg)
    if ARGS.demo:
        OUT = BASE / "demo_out"
        shutil.rmtree(OUT, ignore_errors=True)
        OUT.mkdir()
    print(f"== {cfg['title']} | स्तरांचं अंतर {cfg['gap']} | PC: {MACHINE} | वेळ {cfg['session'][0]} ते {cfg['session'][1]} ==")
    if ARGS.demo:
        master, e1 = demo_master(cfg)
        api = FakeApi(cfg, e1)
    else:
        if now().weekday() >= 5:
            print("आज शनिवार/रविवार, बाजार बंद.")
            return
        git_pull()
        api, master = login(), load_master(cfg)
    pre = prep_chain(master, now().date())
    if not pre["exps"]:
        raise SystemExit("Expiry सापडले नाहीत.")
    ch = make_chain(pre, get_spot(api, cfg, pre))
    print("Expiry पान 1:", ch["exps"][0], "| पान 2:", ch["exps"][1] if len(ch["exps"]) > 1 else "-")
    write_page()
    df = load_history(cfg, st)
    state = {"sudden": None, "last": {}, "rec_min": None}
    steps = None
    if ARGS.demo:  # मागचे 3 दिवस आणि आजचे सुरुवातीचे 2 तास खोट्या डेटाने भरतो
        today = dt.date.today()
        for off in (3, 2, 1):
            d = today - dt.timedelta(days=off)
            api.newday()
            for m in range(st, en + 1, 5):
                SIM["now"] = dt.datetime.combine(d, dt.time(m // 60, m % 60))
                save_rows(snapshot(api, cfg, pre, ch))
        api.newday()
        for m in range(st, st + 120):
            if st + 60 <= m < st + 110:  # demo: PC बदलताना पडणारा खंड
                continue
            SIM["now"] = dt.datetime.combine(today, dt.time(m // 60, m % 60))
            save_rows(snapshot(api, cfg, pre, ch))
        df = load_history(cfg, st)
        steps = iter(range(st + 120, st + 160))
    try:
        while True:
            if ARGS.demo:
                m = next(steps, None)
                if m is None:
                    break
                SIM["now"] = dt.datetime.combine(dt.date.today(), dt.time(m // 60, m % 60))
            else:
                t = now()
                cm = t.hour * 60 + t.minute
                if cm < st:
                    print("बाजार उघडायची वाट पाहतोय ...", end="\r")
                    time.sleep(20)
                    continue
                if cm > en:
                    print("बाजार बंद झाला.")
                    break
            try:
                new = snapshot(api, cfg, pre, ch)
                if new.empty:
                    raise RuntimeError("एकही contract चा डेटा आला नाही")
                save_rows(new)
                df = pd.concat([df, tag(new, st)], ignore_index=True)
                data = build_data(df, cfg, ch, state)
                write_data(data)
                b = data["exps"][0]["banner"]
                print(f"{now():%H:%M:%S} {cfg['title']} {df['spot'].iloc[-1]:.0f} | {b['text']}")
                t = now()
                due = t.minute % 15 == cfg["push_min"] % 15 and state["rec_min"] != (t.hour, t.minute)
                if due or ARGS.demo and m == st + 159:
                    state["rec_min"] = (t.hour, t.minute)
                    write_records(df, cfg, ch)
                    git_push(f"{cfg['ins']} {MACHINE} {t:%Y-%m-%d %H:%M}")
            except Exception as e:
                print("Error:", e)
                if not ARGS.demo:
                    time.sleep(10)
                    try:
                        api = login()
                    except SystemExit as e2:
                        print(e2)
            time.sleep(0 if ARGS.demo else max(1, cfg["interval_sec"] - 4))
    except KeyboardInterrupt:
        print("\nथांबवलं.")
    finally:
        write_records(df, cfg, ch)
        git_push(f"final {cfg['ins']} {MACHINE} {now():%Y-%m-%d %H:%M}")


if __name__ == "__main__":
    main()
