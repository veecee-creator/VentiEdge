import os, math, sqlite3, time, difflib, unicodedata, email.utils, bisect, heapq
from datetime import datetime, timezone, timedelta
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from urllib.parse import urlparse
from pydantic import BaseModel
from fastapi.staticfiles import StaticFiles

def _load_env():
    """Read keys from a .env file next to app.py (never commit that file)."""
    try:
        for line in open(".env", encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


_load_env()
FD_KEY = os.getenv("FOOTBALL_DATA_KEY", "")
ODDS_KEY = os.getenv("ODDS_API_KEY", "")
OP_KEY = os.getenv("ODDSPAPI_KEY", "")
OP_TOURN = {"PL": 17, "PD": 8, "SA": 23, "BL1": 35, "FL1": 34, "CL": 7, "EL": 679,
            "DED": 37, "PPL": 238, "ELC": 18, "BSA": 325, "WC": 16, "EC": 1}
KE_BOOKS = {"betika": "Betika", "odibets": "Odibets"}
LEAGUES = {"PL": "soccer_epl", "PD": "soccer_spain_la_liga", "SA": "soccer_italy_serie_a",
           "BL1": "soccer_germany_bundesliga", "FL1": "soccer_france_ligue_one",
           "CL": "soccer_uefa_champs_league", "EL": "soccer_uefa_europa_league",
           "DED": "soccer_netherlands_eredivisie", "PPL": "soccer_portugal_primeira_liga",
           "ELC": "soccer_efl_champ", "BSA": "soccer_brazil_campeonato",
           "WC": "soccer_fifa_world_cup", "EC": "soccer_uefa_european_championship"}
SEASONS = (2023, 2024, 2025, 2026)
MODEL_WEIGHT = 0.4
MIN_EDGE = 0.03
DB = "football.db"
app = FastAPI(title="VentiEdge")
if os.path.isdir("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS matches(id INTEGER PRIMARY KEY, competition TEXT, season INT,
        utc_date TEXT, status TEXT, home_team TEXT, away_team TEXT, home_goals INT, away_goals INT)""")
    c.execute("CREATE TABLE IF NOT EXISTS scorers(league TEXT, player TEXT, team TEXT, goals INT, penalties INT, played INT)")
    c.execute("CREATE TABLE IF NOT EXISTS teams(name TEXT PRIMARY KEY, crest TEXT)")
    c.execute("""CREATE TABLE IF NOT EXISTS odds(event_id TEXT, league TEXT, commence TEXT, home TEXT,
        away TEXT, book TEXT, oh REAL, od REAL, oa REAL, ts TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS kenya(home TEXT, away TEXT, commence TEXT, book TEXT,
        oh REAL, od REAL, oa REAL, ts TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS bets(id INTEGER PRIMARY KEY AUTOINCREMENT, placed TEXT, fixture TEXT,
        pick TEXT, site TEXT, odds REAL, stake REAL, result TEXT DEFAULT 'pending')""")
    c.execute("CREATE TABLE IF NOT EXISTS odds_hist(event_id TEXT, league TEXT, commence TEXT, home TEXT, away TEXT, ts TEXT, "
              "bo REAL, bd REAL, ba REAL, fh REAL, fd REAL, fa REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS absences(id INTEGER PRIMARY KEY AUTOINCREMENT, team TEXT, player TEXT, kind TEXT, pct REAL, added TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS refresh_log(name TEXT PRIMARY KEY, ts TEXT)")
    for col in ("commence", "side", "home", "away", "market", "league", "strength"):
        try:
            c.execute(f"ALTER TABLE bets ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass
    try:
        c.execute("ALTER TABLE bets ADD COLUMN edge REAL")
    except sqlite3.OperationalError:
        pass


def backup():
    """Daily copy of football.db into backups/ (keeps the last 7)."""
    try:
        os.makedirs("backups", exist_ok=True)
        f = f"backups/football-{datetime.now().date()}.db"
        if os.path.exists(DB) and not os.path.exists(f):
            a = sqlite3.connect(DB)
            b = sqlite3.connect(f)
            a.backup(b)
            b.close()
            a.close()
        for old in sorted(os.listdir("backups"))[:-7]:
            os.remove(os.path.join("backups", old))
    except Exception:
        pass


backup()

_NOW = {"t": 0.0, "dt": None, "src": "computer"}


def web_now():
    """Read current UTC time from an HTTP Date header; fall back to computer clock."""
    if _NOW["dt"] and time.time() - _NOW["t"] < 600:
        return _NOW["dt"] + timedelta(seconds=time.time() - _NOW["t"]), _NOW["src"]
    for url in ("https://www.cloudflare.com", "https://www.google.com", "https://api.football-data.org"):
        try:
            d = email.utils.parsedate_to_datetime(requests.head(url, timeout=5).headers["Date"])
            _NOW.update(t=time.time(), dt=d, src="web")
            return d, "web"
        except Exception:
            continue
    _NOW.update(t=time.time(), dt=datetime.now(timezone.utc), src="computer")
    return _NOW["dt"], "computer"


def snapshot(c, rows, ts):
    """Save best prices and no-vig consensus probabilities for odds movement/closing-line analysis."""
    ev = {}
    for x in rows:
        ev.setdefault(x[0], []).append(x)
    out = []
    for eid, rs in ev.items():
        W = sum(3 if "pinnacle" in x[5].lower() else 1 for x in rs)
        f = [0.0, 0.0, 0.0]
        for x in rs:
            wt = 3 if "pinnacle" in x[5].lower() else 1
            inv = [1/x[6], 1/x[7], 1/x[8]]
            s = sum(inv)
            for i in range(3):
                f[i] += inv[i]/s*wt/W
        out.append((eid, rs[0][1], rs[0][2], rs[0][3], rs[0][4], ts,
                    max(x[6] for x in rs), max(x[7] for x in rs), max(x[8] for x in rs), *f))
    c.executemany("INSERT INTO odds_hist VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", out)
    c.execute("DELETE FROM odds_hist WHERE ts < ?",
              ((datetime.now(timezone.utc) - timedelta(days=90)).isoformat(),))


def refresh_allowed(name, seconds):
    c = db()
    row = c.execute("SELECT ts FROM refresh_log WHERE name=?", (name,)).fetchone()
    if row:
        last = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
        elapsed = (datetime.now(timezone.utc)-last).total_seconds()
        if elapsed < seconds:
            wait = max(1, int(seconds-elapsed))
            raise HTTPException(429, f"{name} refresh is rate-limited. Try again in about {wait//60}m {wait%60}s to protect your API quota.")


def mark_refresh(name):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO refresh_log(name,ts) VALUES (?,?)",
                  (name, datetime.now(timezone.utc).isoformat()))


# ---------- data ingestion ----------
@app.post("/api/refresh/matches")
def refresh_matches():
    refresh_allowed("results", 6*3600)
    if not FD_KEY:
        raise HTTPException(400, "Set FOOTBALL_DATA_KEY first.")
    c = db()
    n = 0
    skipped = []
    for lg in LEAGUES:
        for s in SEASONS:
            r = requests.get(
                f"https://api.football-data.org/v4/competitions/{lg}/matches",
                headers={"X-Auth-Token": FD_KEY},
                params={"season": s}, timeout=30
            )
            if r.status_code in (403, 404):
                skipped.append(f"{lg} {s}")
                time.sleep(6.5)
                if r.status_code == 403 and lg == "EL":
                    break
                continue
            if r.status_code != 200:
                raise HTTPException(502, f"football-data.org {r.status_code}: {r.text[:120]}")
            for m in r.json()["matches"]:
                ft = m["score"]["fullTime"]
                c.execute("INSERT OR REPLACE INTO matches VALUES (?,?,?,?,?,?,?,?,?)",
                          (m["id"], lg, s, m["utcDate"], m["status"],
                           m["homeTeam"]["name"], m["awayTeam"]["name"], ft["home"], ft["away"]))
                n += 1
                for side in ("homeTeam", "awayTeam"):
                    c.execute("INSERT OR REPLACE INTO teams VALUES (?,?)",
                              (m[side]["name"], m[side].get("crest")))
            c.commit()
            time.sleep(6.5)
    mark_refresh("results")
    return {"matches": n, "skipped": skipped}


@app.post("/api/refresh/odds")
def refresh_odds():
    refresh_allowed("international odds", 15*60)
    if not ODDS_KEY:
        raise HTTPException(400, "Set ODDS_API_KEY first.")
    rows, ts = [], datetime.now(timezone.utc).isoformat()
    for lg, sk in LEAGUES.items():
        r = requests.get(
            f"https://api.the-odds-api.com/v4/sports/{sk}/odds",
            timeout=30,
            params=dict(apiKey=ODDS_KEY, regions="eu,uk", markets="h2h", oddsFormat="decimal")
        )
        if r.status_code == 404:
            continue
        if r.status_code != 200:
            raise HTTPException(502, f"The Odds API {r.status_code}: {r.text[:120]}")
        for ev in r.json():
            for bk in ev["bookmakers"]:
                m = next((m for m in bk["markets"] if m["key"] == "h2h"), None)
                if not m:
                    continue
                o = {x["name"]: x["price"] for x in m["outcomes"]}
                if ev["home_team"] in o and ev["away_team"] in o and "Draw" in o:
                    rows.append((ev["id"], lg, ev["commence_time"], ev["home_team"], ev["away_team"],
                                 bk["title"], o[ev["home_team"]], o["Draw"], o[ev["away_team"]], ts))
    c = db()
    c.execute("DELETE FROM odds")
    c.executemany("INSERT INTO odds VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    snapshot(c, rows, ts)
    c.commit()
    mark_refresh("international odds")
    return {"odds_rows": len(rows)}


@app.post("/api/refresh/kenya")
def refresh_kenya():
    refresh_allowed("Kenyan odds", 10*3600)
    if not OP_KEY:
        raise HTTPException(400, "Set ODDSPAPI_KEY first.")

    def get(path, **p):
        p["apiKey"] = OP_KEY
        time.sleep(1)
        r = requests.get(f"https://api.oddspapi.io/v4/{path}", params=p, timeout=60)
        if r.status_code != 200:
            raise HTTPException(502, f"OddsPapi {r.status_code}: {r.text[:120]}")
        return r.json()

    today = datetime.now(timezone.utc).date()
    ids = set(OP_TOURN.values())
    fx = {
        f["fixtureId"]: f
        for f in get("fixtures", **{
            "sportId": 10, "from": today.isoformat(),
            "to": (today + timedelta(days=8)).isoformat()
        })
        if f.get("tournamentId") in ids
    }
    rows, ts = [], datetime.now(timezone.utc).isoformat()
    skipped = []
    for slug, title in KE_BOOKS.items():
        try:
            evs = get("odds-by-tournaments", bookmaker=slug,
                      tournamentIds=",".join(map(str, sorted(ids))))
        except HTTPException as ex:
            if "400" in str(ex.detail):
                skipped.append(slug)
                continue
            raise
        for ev in evs:
            f = fx.get(ev.get("fixtureId"), {})
            h = f.get("participant1Name") or ev.get("participant1Name")
            a = f.get("participant2Name") or ev.get("participant2Name")
            try:
                oc = ev["bookmakerOdds"][slug]["markets"]["101"]["outcomes"]
            except (KeyError, TypeError):
                continue
            pr = [(oc.get(k, {}).get("players", {}).get("0") or {}).get("price")
                  for k in ("101", "102", "103")]
            if h and a and all(pr):
                rows.append((h, a, ev["startTime"], title, pr[0], pr[1], pr[2], ts))
    c = db()
    c.execute("DELETE FROM kenya")
    c.executemany("INSERT INTO kenya VALUES (?,?,?,?,?,?,?,?)", rows)
    c.commit()
    mark_refresh("Kenyan odds")
    return {"kenya_rows": len(rows), "fixtures_seen": len(fx), "not_available": skipped}


# ---------- model ----------
DROP = {"fc", "afc", "cf", "ac", "as", "ssc", "us", "sv", "fsv", "vfb", "vfl",
        "rc", "rcd", "ud", "sc", "1", "04", "05", "1899", "1846", "calcio", "de", "club"}


def norm(s):
    s = "".join(ch for ch in unicodedata.normalize("NFKD", s.lower())
                if ch.isalnum() or ch == " ")
    return " ".join(w for w in s.split() if w not in DROP)


def team_names(c, lg):
    q = ("SELECT home_team t FROM matches WHERE competition NOT IN ('WC','EC') "
         "UNION SELECT away_team FROM matches WHERE competition NOT IN ('WC','EC')") if lg in EURO else \
        "SELECT home_team t FROM matches WHERE competition=? UNION SELECT away_team FROM matches WHERE competition=?"
    return {norm(r["t"]): r["t"] for r in c.execute(q, () if lg in EURO else (lg, lg))}


def match_team(name, cands):
    n = norm(name)
    for c in cands:
        if n == c or (len(n) > 3 and (n in c or c in n)):
            return cands[c]
    m = difflib.get_close_matches(n, list(cands), 1, 0.6)
    return cands[m[0]] if m else None
HALF_LIFE = 220
RHO = -0.08
K_SHRINK = 3.0
MODEL_CACHE = {}
SET = {"wf": 0.20, "whp": 0.05}


def load_settings():
    try:
        for x in db().execute("SELECT k, v FROM settings"):
            if x["k"] in SET:
                SET[x["k"]] = x["v"]
    except Exception:
        pass


load_settings()

ADJ = {}
ABS_PLAYERS = {}
ABS_DAYS = 14


def load_adj():
    ADJ.clear()
    ABS_PLAYERS.clear()
    cut = (datetime.now(timezone.utc) - timedelta(days=ABS_DAYS)).isoformat()
    for x in db().execute("SELECT * FROM absences WHERE added > ?", (cut,)):
        v = ADJ.setdefault(x["team"], [1.0, 1.0])
        if x["kind"] == "attack":
            v[0] = max(0.70, v[0] * (1 - x["pct"] / 100))
        else:
            v[1] = min(1.30, v[1] * (1 + x["pct"] / 100))
        if x["player"]:
            ABS_PLAYERS.setdefault(x["team"], set()).add(x["player"].strip().lower())


load_adj()


def rates(m, h, a, adj=True):
    ah, dh = ADJ.get(h, (1, 1)) if adj else (1, 1)
    aa, da = ADJ.get(a, (1, 1)) if adj else (1, 1)
    return (
        m["mu"] * m["adv"] * m["att"][h] * ah * m["dfn"][a] * da,
        m["mu"] * m["att"][a] * aa * m["dfn"][h] * dh
    )


def fit(rows, asof):
    """Fit attack/defence strengths using weighted historical goals."""
    G = []
    for r in rows:
        age = (asof - datetime.fromisoformat(r["utc_date"].replace("Z", "+00:00"))).days
        if age >= 0:
            G.append((r["home_team"], r["away_team"], r["home_goals"],
                      r["away_goals"], 0.5 ** (age / HALF_LIFE)))
    if len(G) < 60:
        return None

    T = {t for g in G for t in g[:2]}
    att = dict.fromkeys(T, 1.0)
    dfn = dict.fromkeys(T, 1.0)
    mu, adv = 1.2, 1.25

    for _ in range(25):
        na, da, nd, dd = ({t: 0.0 for t in T} for _ in range(4))
        for h, a, hg, ag, w in G:
            na[h] += w * hg
            da[h] += w * mu * adv * dfn[a]
            na[a] += w * ag
            da[a] += w * mu * dfn[h]
            nd[h] += w * ag
            dd[h] += w * mu * att[a]
            nd[a] += w * hg
            dd[a] += w * mu * adv * att[h]

        att = {t: (na[t] + K_SHRINK) / (da[t] + K_SHRINK) for t in T}
        dfn = {t: (nd[t] + K_SHRINK) / (dd[t] + K_SHRINK) for t in T}
        ma, md = sum(att.values()) / len(T), sum(dfn.values()) / len(T)
        att = {t: v / ma for t, v in att.items()}
        dfn = {t: v / md for t, v in dfn.items()}

        mu = sum(w * (hg + ag) for h, a, hg, ag, w in G) / sum(
            w * (adv * att[h] * dfn[a] + att[a] * dfn[h])
            for h, a, hg, ag, w in G
        )
        adv = sum(w * hg for h, a, hg, ag, w in G) / sum(
            w * mu * att[h] * dfn[a] for h, a, hg, ag, w in G
        )

    return dict(mu=mu, adv=adv, att=att, dfn=dfn)


EURO = ("CL", "EL")


def get_model(lg):
    q = ("SELECT utc_date,home_team,away_team,home_goals,away_goals FROM matches "
         "WHERE status='FINISHED' AND home_goals IS NOT NULL")
    rows = db().execute(
        q + (" AND competition NOT IN ('WC','EC')" if lg in EURO else " AND competition=?"),
        () if lg in EURO else (lg,)
    ).fetchall()
    key = ("EURO" if lg in EURO else lg, len(rows))
    if key not in MODEL_CACHE:
        MODEL_CACHE[key] = fit(rows, datetime.now(timezone.utc))
    return MODEL_CACHE[key]


def pois(k, l):
    return math.exp(-l) * l**k / math.factorial(k)


def predict(m, h, a, adj=True):
    lh, la = rates(m, h, a, adj)
    tau = {
        (0, 0): 1 - lh * la * RHO,
        (0, 1): 1 + lh * RHO,
        (1, 0): 1 + la * RHO,
        (1, 1): 1 - RHO
    }
    ph = pd = pa = o25 = tot = 0
    for i in range(9):
        for j in range(9):
            p = pois(i, lh) * pois(j, la) * tau.get((i, j), 1)
            tot += p
            if i > j:
                ph += p
            elif i == j:
                pd += p
            else:
                pa += p
            if i + j > 2:
                o25 += p
    return [ph/tot, pd/tot, pa/tot], round(lh, 2), round(la, 2), round(o25/tot, 3)


def rest_days(c, team, kickoff):
    d = c.execute(
        "SELECT MAX(utc_date) d FROM matches WHERE (home_team=? OR away_team=?) "
        "AND status='FINISHED' AND utc_date<?",
        (team, team, kickoff)
    ).fetchone()["d"]
    if not d:
        return None
    return (
        datetime.fromisoformat(kickoff.replace("Z", "+00:00")) -
        datetime.fromisoformat(d.replace("Z", "+00:00"))
    ).days


# ---------- picks ----------
def same_team(a, b):
    x, y = norm(a), norm(b)
    return (
        x == y or
        (len(x) > 3 and len(y) > 3 and (x in y or y in x)) or
        difflib.SequenceMatcher(None, x, y).ratio() >= 0.75
    )


def kenya_odds(rows, home, away, commence):
    out = {}
    t0 = datetime.fromisoformat(commence.replace("Z", "+00:00"))
    for r in rows:
        try:
            gap = abs((
                datetime.fromisoformat(r["commence"].replace("Z", "+00:00")) - t0
            ).total_seconds())
        except Exception:
            continue
        if gap < 43200 and same_team(r["home"], home) and same_team(r["away"], away):
            out[r["book"]] = [r["oh"], r["od"], r["oa"]]
    return out


def form(c, lg, team):
    rows = c.execute(
        "SELECT home_team,home_goals,away_goals FROM matches "
        "WHERE status='FINISHED' AND home_goals IS NOT NULL "
        "AND (home_team=? OR away_team=?) ORDER BY utc_date DESC LIMIT 5",
        (team, team)
    ).fetchall()
    out = ""
    for r in rows:
        gf, ga = (
            (r["home_goals"], r["away_goals"])
            if r["home_team"] == team
            else (r["away_goals"], r["home_goals"])
        )
        out += "W" if gf > ga else "D" if gf == ga else "L"
    return out[::-1]


# ---------- head-to-head and likely correct scores ----------
def h2h(c, h, a, limit=5):
    rows = c.execute(
        "SELECT competition,utc_date,home_team,away_team,home_goals,away_goals "
        "FROM matches WHERE status='FINISHED' AND home_goals IS NOT NULL "
        "AND ((home_team=? AND away_team=?) OR (home_team=? AND away_team=?)) "
        "ORDER BY utc_date DESC LIMIT ?",
        (h, a, a, h, limit)
    ).fetchall()

    meets, hw, dr, aw, gh, ga = [], 0, 0, 0, 0, 0
    for r in rows:
        f, g = (
            (r["home_goals"], r["away_goals"])
            if r["home_team"] == h
            else (r["away_goals"], r["home_goals"])
        )
        gh += f
        ga += g
        hw += f > g
        dr += f == g
        aw += f < g
        meets.append(dict(
            date=r["utc_date"][:10], comp=r["competition"],
            home=r["home_team"], away=r["away_team"],
            hg=r["home_goals"], ag=r["away_goals"]
        ))

    n = len(rows)
    return dict(
        meetings=meets, n=n, h_wins=hw, draws=dr, a_wins=aw,
        h_avg=gh/n if n else None, a_avg=ga/n if n else None
    )


def recent_goals(c, team, n=5):
    rows = c.execute(
        "SELECT home_team,home_goals,away_goals FROM matches "
        "WHERE status='FINISHED' AND home_goals IS NOT NULL "
        "AND (home_team=? OR away_team=?) ORDER BY utc_date DESC LIMIT ?",
        (team, team, n)
    ).fetchall()
    if not rows:
        return None, None, 0
    f = sum(r["home_goals"] if r["home_team"] == team else r["away_goals"] for r in rows)
    g = sum(r["away_goals"] if r["home_team"] == team else r["home_goals"] for r in rows)
    return f/len(rows), g/len(rows), len(rows)


def grid(lh, la, size=8):
    tau = {
        (0, 0): 1 - lh * la * RHO,
        (0, 1): 1 + lh * RHO,
        (1, 0): 1 + la * RHO,
        (1, 1): 1 - RHO
    }
    P = [[pois(i, lh) * pois(j, la) * tau.get((i, j), 1)
          for j in range(size)] for i in range(size)]
    t = sum(map(sum, P))
    return [[x/t for x in row] for row in P]


def insight(c, m, h, a):
    if not (h and a):
        return None
    H = h2h(c, h, a)
    hf, hc, hn = recent_goals(c, h)
    af, ac, an = recent_goals(c, a)

    if m and h in m["att"] and a in m["att"]:
        lh, la = rates(m, h, a)
        basis = "model"
    elif hn >= 3 and an >= 3:
        lh = (hf + ac) / 2 * 1.08
        la = (af + hc) / 2 / 1.04
        basis = "form only"
    else:
        return dict(h2h=H, scores=[], basis="not enough data", xg=None)

    wf = SET["wf"] if hn >= 3 and an >= 3 else 0.0
    wh = min(4 * SET["whp"], SET["whp"] * H["n"])
    fh = (hf + ac) / 2 if wf else lh
    fa = (af + hc) / 2 if wf else la
    hh = H["h_avg"] if H["n"] else lh
    ha = H["a_avg"] if H["n"] else la
    lh2 = (1 - wf - wh) * lh + wf * fh + wh * hh
    la2 = (1 - wf - wh) * la + wf * fa + wh * ha
    P = grid(lh2, la2)
    top = sorted(
        ((P[i][j], i, j) for i in range(8) for j in range(8)),
        reverse=True
    )[:2]
    return dict(
        h2h=H, basis=basis, xg=[round(lh2, 2), round(la2, 2)],
        weights=dict(form=wf, h2h=wh),
        scores=[dict(score=f"{i}-{j}", p=round(p, 4)) for p, i, j in top]
    )
@app.get("/api/picks")
def picks():
    load_adj()
    c = db()
    now_dt, src = web_now()
    now = now_dt.isoformat()
    rows = c.execute(
        "SELECT * FROM odds WHERE commence > ? ORDER BY commence", (now,)
    ).fetchall()
    ke_rows = c.execute("SELECT * FROM kenya").fetchall()
    events = {}
    for r in rows:
        events.setdefault(r["event_id"], []).append(r)

    models, teams, out = {}, {}, []
    crests = {r["name"]: r["crest"] for r in c.execute("SELECT name, crest FROM teams")}

    for eid, rs in events.items():
        r0 = rs[0]
        lg = r0["league"]
        if lg not in models:
            models[lg] = get_model(lg)
            teams[lg] = team_names(c, lg)

        best = [max(rs, key=lambda r: r[k]) for k in ("oh", "od", "oa")]
        bo = [best[0]["oh"], best[1]["od"], best[2]["oa"]]
        fair = [0, 0, 0]
        W = sum(3 if "pinnacle" in r["book"].lower() else 1 for r in rs)
        for r in rs:
            wt = 3 if "pinnacle" in r["book"].lower() else 1
            inv = [1/r["oh"], 1/r["od"], 1/r["oa"]]
            s = sum(inv)
            for i in range(3):
                fair[i] += inv[i]/s*wt/W

        probs, xg, mp, tag = fair, None, None, "market"
        h = match_team(r0["home"], teams[lg])
        a = match_team(r0["away"], teams[lg])
        if models[lg] and h in models[lg]["att"] and a in models[lg]["att"] and h != a:
            mp, lh, la, o25 = predict(models[lg], h, a)
            probs = [MODEL_WEIGHT*mp[i] + (1-MODEL_WEIGHT)*fair[i] for i in range(3)]
            xg, tag = [lh, la, o25], "model+market"

        edges = [probs[i]*bo[i] - 1 for i in range(3)]
        k = max(range(3), key=lambda i: edges[i])
        inv_sum = sum(1/o for o in bo)
        ke = kenya_odds(ke_rows, r0["home"], r0["away"], r0["commence"])

        ke_best = []
        for i, side in enumerate(("Home", "Draw", "Away")):
            offers = [(vals[i], book) for book, vals in ke.items()
                      if vals[i] and vals[i] > 1]
            ke_best.append(
                dict(odds=max(offers)[0], book=max(offers)[1]) if offers else None
            )

        ke_edges = [
            probs[i]*ke_best[i]["odds"]-1 if ke_best[i] else None
            for i in range(3)
        ]
        ke_candidates = [i for i in range(3) if ke_best[i]]
        ke_k = max(ke_candidates, key=lambda i: ke_edges[i]) if ke_candidates else None
        ke_pick = None

        if ke_k is not None and ke_edges[ke_k] >= MIN_EDGE:
            ke_pick = dict(
                side=["Home", "Draw", "Away"][ke_k],
                edge=ke_edges[ke_k],
                odds=ke_best[ke_k]["odds"],
                book=ke_best[ke_k]["book"],
                price_source="Kenyan bookmaker",
                stake_pct=max(
                    0, 0.25*ke_edges[ke_k]/(ke_best[ke_k]["odds"]-1)*100
                ),
                score=round(ke_edges[ke_k]*math.sqrt(probs[ke_k])*100, 2),
                strength=(
                    "Strong" if mp and mp[ke_k] > fair[ke_k] and ke_edges[ke_k] >= 0.06
                    else "Good" if mp and mp[ke_k] > fair[ke_k] and ke_edges[ke_k] >= 0.04
                    else "Lean"
                )
            )

        out.append(dict(
            league=lg, home=r0["home"], away=r0["away"],
            commence=r0["commence"], books=len(rs),
            kenya=ke, kenya_best=ke_best, kenya_pick=ke_pick,
            home_crest=crests.get(h), away_crest=crests.get(a),
            probs=probs, model=mp, xg=xg, basis=tag,
            best=[dict(odds=bo[i], book=best[i]["book"]) for i in range(3)],
            pick=dict(
                side=["Home", "Draw", "Away"][k], edge=edges[k],
                odds=bo[k], book=best[k]["book"],
                price_source="International market",
                stake_pct=max(0, 0.25*edges[k]/(bo[k]-1)*100),
                score=round(edges[k]*math.sqrt(probs[k])*100, 2),
                strength=(
                    "Strong" if mp and mp[k] > fair[k] and edges[k] >= 0.06
                    else "Good" if mp and mp[k] > fair[k] and edges[k] >= 0.04
                    else "Lean"
                )
            ) if edges[k] >= MIN_EDGE else None,
            form=[form(c, lg, h) if h else "", form(c, lg, a) if a else ""],
            rest=[
                rest_days(c, h, r0["commence"]) if h else None,
                rest_days(c, a, r0["commence"]) if a else None
            ],
            insight=insight(c, models[lg], h, a),
            news=[t for t in (h, a) if t in ADJ],
            goals_lean=(
                "Over 2.5" if xg and xg[2] >= 0.62
                else "Under 2.5" if xg and xg[2] <= 0.38
                else None
            ),
            arb=dict(
                profit=(1/inv_sum-1)*100,
                stakes=[round(100/o/inv_sum, 2) for o in bo]
            ) if inv_sum < 1 else None
        ))

    return dict(
        events=out,
        odds_updated=rows[0]["ts"] if rows else None,
        now=now,
        time_source=src
    )


@app.get("/api/teams")
def team_table(league: str = "PL"):
    c = db()
    season = c.execute(
        "SELECT MAX(season) m FROM matches WHERE competition=?", (league,)
    ).fetchone()["m"]
    rows = c.execute(
        "SELECT * FROM matches WHERE competition=? AND season=? AND status='FINISHED' ORDER BY utc_date",
        (league, season)
    ).fetchall()
    T = {}
    model = get_model(league)

    for r in rows:
        for t, gf, ga in (
            (r["home_team"], r["home_goals"], r["away_goals"]),
            (r["away_team"], r["away_goals"], r["home_goals"])
        ):
            x = T.setdefault(t, dict(team=t, p=0, w=0, d=0, l=0, gf=0, ga=0, form=""))
            x["p"] += 1
            x["gf"] += gf
            x["ga"] += ga
            res = "W" if gf > ga else "D" if gf == ga else "L"
            x[res.lower()] += 1
            x["form"] += res

    crests = {r["name"]: r["crest"] for r in c.execute("SELECT name, crest FROM teams")}
    for x in T.values():
        x["crest"] = crests.get(x["team"])
        x["pts"] = 3*x["w"] + x["d"]
        x["form"] = x["form"][-5:]
        ok = bool(model) and x["team"] in model["att"]
        x["attack"] = round(model["att"][x["team"]], 2) if ok else None
        x["defense"] = round(model["dfn"][x["team"]], 2) if ok else None

    return sorted(T.values(), key=lambda x: (-x["pts"], -(x["gf"]-x["ga"])))


EDG = [
    (0, .4, "Under 40%"),
    (.4, .5, "40-50%"),
    (.5, .6, "50-60%"),
    (.6, .7, "60-70%"),
    (.7, 1.01, "70%+")
]


@app.get("/api/backtest")
def backtest(league: str = "PL", days: int = 365):
    """Replay historical matches using only information available before each match."""
    rows = [
        dict(r) for r in db().execute(
            "SELECT utc_date,home_team,away_team,home_goals,away_goals FROM matches "
            "WHERE competition=? AND status='FINISHED' AND home_goals IS NOT NULL ORDER BY utc_date",
            (league,)
        )
    ]
    if len(rows) < 300:
        raise HTTPException(400, "Not enough past results. Click Update results first.")

    for r in rows:
        r["dt"] = datetime.fromisoformat(r["utc_date"].replace("Z", "+00:00"))

    last = rows[-1]["dt"]
    cs = last - timedelta(days=days)
    n = hit = home_hit = 0
    brier = ll = 0.0
    freq = [0, 0, 0]
    bins = {}

    while cs <= last:
        ce = cs + timedelta(days=14)
        test = [r for r in rows if cs <= r["dt"] < ce]
        m = fit([r for r in rows if r["dt"] < cs], cs) if test else None

        for r in (test if m else []):
            if r["home_team"] not in m["att"] or r["away_team"] not in m["att"]:
                continue
            p = predict(m, r["home_team"], r["away_team"], adj=False)[0]
            k = (
                0 if r["home_goals"] > r["away_goals"]
                else 1 if r["home_goals"] == r["away_goals"]
                else 2
            )
            top = max(p)
            ok = p.index(top) == k
            n += 1
            freq[k] += 1
            hit += ok
            home_hit += k == 0
            brier += sum((p[i] - (i == k)) ** 2 for i in range(3))
            ll += -math.log(max(p[k], 1e-9))
            b = bins.setdefault(
                next(l for lo, hi, l in EDG if lo <= top < hi),
                [0, 0, 0.0]
            )
            b[0] += 1
            b[1] += ok
            b[2] += top
        cs = ce

    if not n:
        raise HTTPException(400, "No matches could be tested yet.")

    return dict(
        matches=n,
        accuracy=hit/n,
        baseline_accuracy=home_hit/n,
        brier=brier/n,
        logloss=ll/n,
        baseline_logloss=-sum(f/n*math.log(f/n) for f in freq if f),
        calibration=[
            dict(range=l, n=b[0], predicted=b[2]/b[0], actual=b[1]/b[0])
            for _, _, l in EDG if (b := bins.get(l))
        ]
    )
# ---------- my bets ----------
class Bet(BaseModel):
    fixture: str
    pick: str = ""
    site: str
    odds: float
    stake: float
    commence: str = ""
    side: str = ""
    home: str = ""
    away: str = ""
    market: str = "1X2"
    league: str = ""
    strength: str = ""
    edge: float = 0.0


@app.get("/api/bets")
def list_bets():
    return [dict(r) for r in db().execute("SELECT * FROM bets ORDER BY id DESC")]


@app.post("/api/bets")
def add_bet(b: Bet):
    if b.odds <= 1 or b.stake <= 0:
        raise HTTPException(400, "Odds must be above 1 and stake above 0.")
    c = db()
    c.execute(
        "INSERT INTO bets(placed,fixture,pick,site,odds,stake,commence,side,home,away,market,league,strength,edge) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (datetime.now(timezone.utc).isoformat(), b.fixture, b.pick, b.site,
         b.odds, b.stake, b.commence, b.side, b.home, b.away,
         b.market, b.league, b.strength, b.edge)
    )
    c.commit()
    return {"ok": True}


@app.post("/api/bets/{bid}/{result}")
def settle_bet(bid: int, result: str):
    if result not in ("won", "lost", "void"):
        raise HTTPException(400, "Result must be won, lost or void.")
    c = db()
    c.execute("UPDATE bets SET result=? WHERE id=?", (result, bid))
    c.commit()
    return {"ok": True}


@app.delete("/api/bets/{bid}")
def delete_bet(bid: int):
    c = db()
    c.execute("DELETE FROM bets WHERE id=?", (bid,))
    c.commit()
    return {"ok": True}


@app.post("/api/bets/autosettle")
def autosettle():
    """Settle supported pending 1X2 bets from saved match results."""
    c = db()
    n = 0
    ms = c.execute(
        "SELECT utc_date,home_team,away_team,home_goals,away_goals FROM matches "
        "WHERE status='FINISHED' AND home_goals IS NOT NULL AND utc_date > ?",
        ((datetime.now(timezone.utc) - timedelta(days=60)).isoformat(),)
    ).fetchall()

    for b in c.execute("SELECT * FROM bets WHERE result='pending'").fetchall():
        if " v " not in b["fixture"]:
            continue
        h, a = [x.strip() for x in b["fixture"].split(" v ", 1)]
        pk = b["pick"].strip()

        for m in ms:
            if m["utc_date"][:10] < b["placed"][:10]:
                continue
            if not (same_team(m["home_team"], h) and same_team(m["away_team"], a)):
                continue

            hg, ag = m["home_goals"], m["away_goals"]
            if pk.lower() == "draw":
                won = hg == ag
            elif pk.lower().endswith(" to win"):
                t = pk[:-7]
                won = hg > ag if same_team(t, h) else ag > hg if same_team(t, a) else None
            else:
                won = None

            if won is not None:
                c.execute(
                    "UPDATE bets SET result=? WHERE id=?",
                    ("won" if won else "lost", b["id"])
                )
                n += 1
            break

    c.commit()
    return {"settled": n}


# ---------- extra markets ----------
@app.post("/api/refresh/scorers")
def refresh_scorers():
    """Top scorers per league from football-data.org."""
    if not FD_KEY:
        raise HTTPException(400, "Set FOOTBALL_DATA_KEY first.")
    rows = []
    for lg in LEAGUES:
        r = requests.get(
            f"https://api.football-data.org/v4/competitions/{lg}/scorers",
            headers={"X-Auth-Token": FD_KEY},
            params={"limit": 60},
            timeout=30
        )
        if r.status_code in (403, 404):
            time.sleep(6.5)
            continue
        if r.status_code != 200:
            raise HTTPException(502, f"football-data.org {r.status_code}: {r.text[:120]}")
        for x in r.json().get("scorers", []):
            rows.append((
                lg, x["player"]["name"], x["team"]["name"],
                x.get("goals") or 0, x.get("penalties") or 0,
                x.get("playedMatches") or 0
            ))
        time.sleep(6.5)

    c = db()
    c.execute("DELETE FROM scorers")
    c.executemany("INSERT INTO scorers VALUES (?,?,?,?,?,?)", rows)
    c.commit()
    return {"scorers": len(rows)}


def score_grid(m, h, a):
    lh, la = rates(m, h, a)
    tau = {
        (0, 0): 1 - lh*la*RHO,
        (0, 1): 1 + lh*RHO,
        (1, 0): 1 + la*RHO,
        (1, 1): 1 - RHO
    }
    P = [
        [pois(i, lh) * pois(j, la) * tau.get((i, j), 1)
         for j in range(10)]
        for i in range(10)
    ]
    t = sum(map(sum, P))
    return [[x/t for x in row] for row in P], lh, la


# ---------- all-market analysis: top pick per market, cross-checked with home/away form and head-to-head ----------
def side_games(c, team, venue, n=6):
    """Last n finished games for a team played only at home or only away, as (home goals, away goals)."""
    col = "home_team" if venue == "home" else "away_team"
    rows = c.execute(
        f"SELECT home_goals hg, away_goals ag FROM matches WHERE status='FINISHED' "
        f"AND home_goals IS NOT NULL AND {col}=? ORDER BY utc_date DESC LIMIT ?", (team, n)
    ).fetchall()
    return [(r["hg"], r["ag"]) for r in rows]


def split_summary(games, venue):
    n = len(games)
    if not n:
        return None
    if venue == "home":
        w, d, l = (sum(x > y for x, y in games), sum(x == y for x, y in games), sum(x < y for x, y in games))
        gf, ga = sum(x for x, y in games) / n, sum(y for x, y in games) / n
    else:
        w, d, l = (sum(x < y for x, y in games), sum(x == y for x, y in games), sum(x > y for x, y in games))
        gf, ga = sum(y for x, y in games) / n, sum(x for x, y in games) / n
    return dict(n=n, w=w, d=d, l=l, gf=round(gf, 2), ga=round(ga, 2))


# Every source is a list of (home-side goals, away-side goals), so one rule works for all of them.
COND = {
    "Home": lambda x, y: x > y, "Draw": lambda x, y: x == y, "Away": lambda x, y: x < y,
    "1X": lambda x, y: x >= y, "X2": lambda x, y: x <= y, "12": lambda x, y: x != y,
    "GG": lambda x, y: x > 0 and y > 0, "NG": lambda x, y: x == 0 or y == 0,
}
for _L in (1.5, 2.5, 3.5):
    COND[f"O{_L}"] = lambda x, y, L=_L: x + y > L
    COND[f"U{_L}"] = lambda x, y, L=_L: x + y < L

CONF_CUT = {"1X2": (.60, .45), "Double chance": (.80, .70), "GG": (.65, .55),
            "Draw no bet": (.70, .58), "Over/Under": (.65, .55)}


def evidence(srcs, key):
    f = COND.get(key)
    if not f:
        return []
    return [dict(src=name, rate=round(sum(f(x, y) for x, y in g) / len(g), 3), n=len(g))
            for name, g in srcs if len(g) >= 3]


def confidence(group, p, ev):
    hi, mid = CONF_CUT["Over/Under" if group.startswith("Over/Under") else group]
    lvl = 2 if p >= hi else 1 if p >= mid else 0
    # if most recent-game sources disagree with the model, drop one level
    if len(ev) >= 2 and sum(e["rate"] >= .5 for e in ev) < len(ev) / 2:
        lvl = max(0, lvl - 1)
    return ("Close", "Medium", "High")[lvl]


def market_picks(P, hn, an, srcs):
    n = len(P)
    hw = sum(P[i][j] for i in range(n) for j in range(n) if i > j)
    dr = sum(P[i][i] for i in range(n))
    aw = max(0.0, 1 - hw - dr)
    ov = {L: sum(P[i][j] for i in range(n) for j in range(n) if i + j > L) for L in (1.5, 2.5, 3.5)}
    bt = sum(P[i][j] for i in range(1, n) for j in range(1, n))
    nd = max(hw + aw, 1e-12)
    book = [
        ("1X2", [("Home", f"{hn} to win", hw), ("Draw", "Draw", dr), ("Away", f"{an} to win", aw)]),
        ("Double chance", [("1X", f"{hn} or draw", hw + dr), ("X2", f"{an} or draw", dr + aw),
                           ("12", "Either team wins (no draw)", hw + aw)]),
        ("Over/Under 2.5", [("O2.5", "Over 2.5 goals", ov[2.5]), ("U2.5", "Under 2.5 goals", 1 - ov[2.5])]),
        ("GG", [("GG", "GG (both teams score)", bt), ("NG", "No GG (one side blanks)", 1 - bt)]),
        ("Over/Under 1.5", [("O1.5", "Over 1.5 goals", ov[1.5]), ("U1.5", "Under 1.5 goals", 1 - ov[1.5])]),
        ("Over/Under 3.5", [("O3.5", "Over 3.5 goals", ov[3.5]), ("U3.5", "Under 3.5 goals", 1 - ov[3.5])]),
        ("Draw no bet", [("DNBH", f"{hn} (draw no bet)", hw / nd), ("DNBA", f"{an} (draw no bet)", aw / nd)]),
    ]
    groups = []
    for g, opts in book:
        key, label, p = max(opts, key=lambda o: o[2])
        ev = evidence(srcs, key)
        groups.append(dict(
            group=g, key=key, label=label, p=round(p, 4), conf=confidence(g, p, ev),
            evidence=ev, agree=sum(e["rate"] >= .5 for e in ev),
            alts=[dict(label=o[1], p=round(o[2], 4)) for o in opts if o[0] != key]
        ))
    rk = {"High": 2, "Medium": 1, "Close": 0}
    core = [x for x in groups if x["group"] in ("1X2", "Over/Under 2.5", "GG")]
    best = max(core, key=lambda x: (rk[x["conf"]], x["p"]))
    return groups, best


@app.get("/api/markets")
def markets():
    """Model-only probabilities; compare them with bookmaker prices yourself."""
    load_adj()
    c = db()
    now_dt, src = web_now()
    evs = c.execute(
        "SELECT DISTINCT event_id, league, commence, home, away FROM odds "
        "WHERE commence > ? ORDER BY commence",
        (now_dt.isoformat(),)
    ).fetchall()
    crests = {r["name"]: r["crest"] for r in c.execute("SELECT name, crest FROM teams")}
    sc = {}
    for x in c.execute("SELECT * FROM scorers"):
        sc.setdefault((x["league"], x["team"]), []).append(dict(x))

    cache, out = {}, []
    for r in evs:
        lg = r["league"]
        if lg not in cache:
            names = team_names(c, lg)
            season = c.execute(
                "SELECT MAX(season) s FROM matches WHERE competition=?", (lg,)
            ).fetchone()["s"]
            gf = {}
            for x in c.execute(
                "SELECT home_team,away_team,home_goals,away_goals FROM matches "
                "WHERE competition=? AND season=? AND status='FINISHED' "
                "AND home_goals IS NOT NULL",
                (lg, season)
            ):
                for t, g in (
                    (x["home_team"], x["home_goals"]),
                    (x["away_team"], x["away_goals"])
                ):
                    v = gf.setdefault(t, [0, 0])
                    v[0] += g
                    v[1] += 1
            cache[lg] = (
                get_model(lg), names,
                {t: (g + 3*1.3)/(n + 3) for t, (g, n) in gf.items()}
            )

        m, names, avg = cache[lg]
        h = match_team(r["home"], names)
        a = match_team(r["away"], names)
        if not (m and h in m["att"] and a in m["att"] and h != a):
            continue

        ins = insight(c, m, h, a)
        if ins and ins.get("xg"):
            lh, la = ins["xg"]          # model blended with recent form and head-to-head
            P = grid(lh, la, 10)
        else:
            P, lh, la = score_grid(m, h, a)
        H = (ins or {}).get("h2h") or {"meetings": []}
        h2g = [(x["hg"], x["ag"]) if x["home"] == h else (x["ag"], x["hg"]) for x in H["meetings"]]
        hg_, ag_ = side_games(c, h, "home"), side_games(c, a, "away")
        groups, best = market_picks(P, r["home"], r["away"], [
            (f"{r['home']} at home", hg_), (f"{r['away']} away", ag_), ("Head-to-head", h2g)])
        ou = []
        for L in (0.5, 1.5, 2.5, 3.5, 4.5):
            over = sum(
                P[i][j] for i in range(10) for j in range(10)
                if i + j > L
            )
            ou.append(dict(line=L, over=over, under=1-over))

        btts = sum(P[i][j] for i in range(1, 10) for j in range(1, 10))
        home_win = sum(
            P[i][j] for i in range(10) for j in range(10) if i > j
        )
        draw = sum(P[i][i] for i in range(10))
        away_win = max(0.0, 1-home_win-draw)
        double_chance = dict(
            home_draw=home_win+draw,
            draw_away=draw+away_win,
            home_away=home_win+away_win
        )
        dnb = dict(
            home=home_win/max(home_win+away_win, 1e-12),
            away=away_win/max(home_win+away_win, 1e-12)
        )

        def top_scorers(team, lam):
            ratio = min(2.0, max(0.5, lam/avg.get(team, 1.3)))
            res = [
                dict(
                    player=s["player"],
                    p=1-math.exp(
                        -(s["goals"]/max(s["played"], 1))*ratio
                    ),
                    goals=s["goals"],
                    played=s["played"]
                )
                for s in sc.get((lg, team), [])
                if not any(
                    n in s["player"].lower()
                    for n in ABS_PLAYERS.get(team, ())
                )
            ]
            return sorted(res, key=lambda x: -x["p"])[:3]

        out.append(dict(
            league=lg, home=r["home"], away=r["away"],
            commence=r["commence"],
            home_crest=crests.get(h), away_crest=crests.get(a),
            xg=[round(lh, 2), round(la, 2)],
            ou=ou,
            btts=dict(yes=btts, no=1-btts),
            double_chance=double_chance,
            dnb=dnb,
            scorers=dict(
                home=top_scorers(h, lh),
                away=top_scorers(a, la)
            ),
            insight=ins,
            picks=groups, best=best,
            split=dict(home=split_summary(hg_, "home"), away=split_summary(ag_, "away"))
        ))

    return dict(
        events=out,
        now=now_dt.isoformat(),
        time_source=src,
        scorers_loaded=bool(sc),
        unavailable=dict(
            corners="Needs match statistics that your current data feeds do not include.",
            bookings="Needs match statistics that your current data feeds do not include."
        )
    )


@app.get("/api/crest")
def crest(u: str):
    """Serve team logos from our own origin so they can be drawn into downloaded images."""
    if urlparse(u).hostname not in ("crests.football-data.org", "upload.wikimedia.org") or not u.startswith("https://"):
        raise HTTPException(400, "Logo host not allowed.")
    r = requests.get(u, timeout=10, headers={"User-Agent": "VentiEdge/1.0"})
    if r.status_code != 200:
        raise HTTPException(404, "Logo not found.")
    return Response(r.content, media_type=r.headers.get("content-type", "image/png"),
                    headers={"Cache-Control": "public, max-age=604800"})


@app.get("/api/debug/leagues")
def debug_leagues():
    """Show why a league may look empty."""
    c = db()
    now = web_now()[0].isoformat()
    out = {}
    for lg in LEAGUES:
        fin = c.execute(
            "SELECT COUNT(*) n FROM matches WHERE competition=? AND status='FINISHED'",
            (lg,)
        ).fetchone()["n"]
        allm = c.execute(
            "SELECT COUNT(*) n FROM matches WHERE competition=?", (lg,)
        ).fetchone()["n"]
        ev = c.execute(
            "SELECT DISTINCT event_id, home, away FROM odds WHERE league=? AND commence>?",
            (lg, now)
        ).fetchall()
        names = team_names(c, lg)
        known = sum(
            1 for e in ev
            if match_team(e["home"], names) and match_team(e["away"], names)
        )
        out[lg] = dict(
            matches_saved=allm,
            finished=fin,
            upcoming_with_odds=len(ev),
            fixtures_with_known_teams=known,
            model_ready=bool(get_model(lg)),
            hint=(
                "no results saved: click Update results" if not allm else
                "no upcoming odds: click Update odds (or no fixtures this week)" if not ev else
                "odds found but no team names matched: model unavailable, market-only picks"
                if not known else "ok"
            )
        )
    return out


# ---------- closing-line tracking ----------
@app.get("/api/clv")
def clv():
    """Compare the odds taken with the market's last no-vig price before kickoff."""
    c = db()
    now = web_now()[0]
    out = {}
    vals = []
    pdt = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))
    hist = c.execute("SELECT * FROM odds_hist ORDER BY ts DESC").fetchall()

    for b in c.execute(
        "SELECT * FROM bets WHERE commence IS NOT NULL AND commence != '' "
        "AND side IN ('Home','Draw','Away')"
    ).fetchall():
        k = ("Home", "Draw", "Away").index(b["side"])
        ko = pdt(b["commence"])
        placed = pdt(b["placed"])
        if ko > now:
            out[b["id"]] = dict(status="waiting")
            continue

        hit = next((
            x for x in hist
            if placed < pdt(x["ts"]) <= ko
            and abs((pdt(x["commence"])-ko).total_seconds()) < 3600
            and same_team(x["home"], b["home"])
            and same_team(x["away"], b["away"])
        ), None)

        if not hit:
            out[b["id"]] = dict(status="none")
            continue

        f = (hit["fh"], hit["fd"], hit["fa"])[k]
        hrs = (ko-pdt(hit["ts"])).total_seconds()/3600
        x = dict(
            status="ok" if hrs <= 6 else "early",
            clv=b["odds"]*f-1,
            close_fair=1/f,
            close_best=(hit["bo"], hit["bd"], hit["ba"])[k],
            hours_before=hrs
        )
        out[b["id"]] = x
        if x["status"] == "ok":
            vals.append(x["clv"])

    return dict(
        items=out,
        summary=dict(
            n=len(vals),
            avg=sum(vals)/len(vals) if vals else 0,
            beat=sum(v > 0 for v in vals)
        )
    )


# ---------- odds movement and betting performance ----------
@app.get("/api/movement")
def odds_movement(league: str = ""):
    """Compare earliest and latest saved 1X2 snapshots for upcoming fixtures."""
    c = db()
    now = web_now()[0].isoformat()
    sql = "SELECT * FROM odds_hist WHERE commence > ?"
    args = [now]
    if league:
        sql += " AND league=?"
        args.append(league)
    sql += " ORDER BY ts"
    rows = c.execute(sql, args).fetchall()
    grouped = {}
    for r in rows:
        grouped.setdefault(r["event_id"], []).append(r)

    out = []
    for eid, hist in grouped.items():
        if len(hist) < 2:
            continue
        first, last = hist[0], hist[-1]
        elapsed = (
            datetime.fromisoformat(last["ts"].replace("Z", "+00:00")) -
            datetime.fromisoformat(first["ts"].replace("Z", "+00:00"))
        ).total_seconds()
        if elapsed < 60:
            continue

        old = [first["bo"], first["bd"], first["ba"]]
        new = [last["bo"], last["bd"], last["ba"]]
        delta = [
            (new[i]/old[i]-1)*100 if old[i] else 0
            for i in range(3)
        ]
        out.append(dict(
            event_id=eid, league=last["league"],
            home=last["home"], away=last["away"],
            commence=last["commence"],
            snapshots=len(hist),
            first_seen=first["ts"], last_seen=last["ts"],
            old=old, new=new, change=delta,
            movement=(
                "shortening" if min(delta) < -0.5
                else "drifting" if max(delta) > 0.5
                else "stable"
            )
        ))

    out.sort(key=lambda x: min(x["change"]))
    return dict(
        items=out,
        count=len(out),
        note="Movement is based on saved best prices at refresh times; it is not a prediction. At least two snapshots spanning one minute are required."
    )


@app.get("/api/bet-analytics")
def bet_analytics():
    bets = [
        dict(x) for x in db().execute("SELECT * FROM bets ORDER BY placed,id")
    ]
    settled = [b for b in bets if b["result"] in ("won", "lost", "void")]
    profit = 0.0
    curve = []
    groups = {}
    by_league = {}
    by_strength = {}
    by_market = {}

    for b in settled:
        pnl = (
            b["stake"]*(b["odds"]-1) if b["result"] == "won"
            else -b["stake"] if b["result"] == "lost"
            else 0
        )
        if b["result"] != "void":
            profit += pnl
        curve.append(dict(
            date=b["placed"],
            profit=round(profit, 2),
            match=b["fixture"]
        ))

        label = (b.get("pick") or "Unknown").split(" ")[0][:24]
        g = groups.setdefault(
            label,
            dict(label=label, bets=0, staked=0.0, profit=0.0, wins=0)
        )
        g["bets"] += 1
        g["staked"] += b["stake"]
        g["profit"] += pnl
        g["wins"] += b["result"] == "won"

        for bucket, key in (
            (by_league, b.get("league") or "Unknown"),
            (by_strength, b.get("strength") or "Unknown"),
            (by_market, b.get("market") or "Unknown")
        ):
            z = bucket.setdefault(
                key,
                dict(label=key, bets=0, staked=0.0, profit=0.0, wins=0)
            )
            z["bets"] += 1
            z["staked"] += b["stake"]
            z["profit"] += pnl
            z["wins"] += b["result"] == "won"

    n = sum(b["result"] in ("won", "lost") for b in settled)
    st = sum(
        b["stake"] for b in settled if b["result"] in ("won", "lost")
    )
    return dict(
        total=len(bets),
        settled=len(settled),
        pending=sum(b["result"] == "pending" for b in bets),
        wins=sum(b["result"] == "won" for b in settled),
        losses=sum(b["result"] == "lost" for b in settled),
        voids=sum(b["result"] == "void" for b in settled),
        profit=round(profit, 2),
        roi=profit/st if st else 0,
        win_rate=sum(b["result"] == "won" for b in settled)/n if n else 0,
        curve=curve,
        by_pick=list(groups.values()),
        by_league=list(by_league.values()),
        by_strength=list(by_strength.values()),
        by_market=list(by_market.values())
    )


# ---------- team news ----------
class Absence(BaseModel):
    team: str
    player: str = ""
    kind: str
    pct: float = 10


def all_team_names(c):
    return {
        norm(x["t"]): x["t"]
        for x in c.execute(
            "SELECT home_team t FROM matches UNION SELECT away_team FROM matches"
        )
    }


@app.get("/api/absences")
def list_absences():
    c = db()
    cut = (datetime.now(timezone.utc)-timedelta(days=ABS_DAYS)).isoformat()
    items = [
        dict(x) for x in c.execute(
            "SELECT * FROM absences WHERE added > ? ORDER BY id DESC", (cut,)
        )
    ]
    return dict(
        items=items,
        teams=sorted(all_team_names(c).values()),
        days=ABS_DAYS
    )


@app.post("/api/absences")
def add_absence(x: Absence):
    if x.kind not in ("attack", "defence"):
        raise HTTPException(400, "Kind must be attack or defence.")
    if not 1 <= x.pct <= 25:
        raise HTTPException(400, "Size must be between 1 and 25 percent.")
    c = db()
    team = match_team(x.team, all_team_names(c))
    if not team:
        raise HTTPException(400, f"No saved team matches '{x.team}'. Pick a name from the list.")
    c.execute(
        "INSERT INTO absences(team,player,kind,pct,added) VALUES (?,?,?,?,?)",
        (team, x.player.strip(), x.kind, x.pct,
         datetime.now(timezone.utc).isoformat())
    )
    c.commit()
    load_adj()
    return {"ok": True, "team": team}


@app.delete("/api/absences/{aid}")
def delete_absence(aid: int):
    c = db()
    c.execute("DELETE FROM absences WHERE id=?", (aid,))
    c.commit()
    load_adj()
    return {"ok": True}


# ---------- correct-score backtest and weight tuning ----------
SC_CACHE = {}


def pmf(l, k=8):
    out = [math.exp(-l)]
    for i in range(1, k):
        out.append(out[-1]*l/i)
    return out


@app.get("/api/backtest/scores")
def backtest_scores(league: str = "PL", days: int = 365):
    """Backtest two-most-likely scores and test form/H2H weights."""
    rows = [
        dict(x) for x in db().execute(
            "SELECT utc_date,home_team,away_team,home_goals,away_goals FROM matches "
            "WHERE competition=? AND status='FINISHED' AND home_goals IS NOT NULL ORDER BY utc_date",
            (league,)
        )
    ]
    if len(rows) < 300:
        raise HTTPException(400, "Not enough past results. Click Update results first.")

    key = (league, days, len(rows))
    if key not in SC_CACHE:
        TL, TD, ML = {}, {}, {}
        for x in rows:
            x["dt"] = datetime.fromisoformat(x["utc_date"].replace("Z", "+00:00"))
            TL.setdefault(x["home_team"], []).append(
                (x["dt"], x["home_goals"], x["away_goals"])
            )
            TL.setdefault(x["away_team"], []).append(
                (x["dt"], x["away_goals"], x["home_goals"])
            )
            ML.setdefault(frozenset((x["home_team"], x["away_team"])), []).append(x)

        for t, l in TL.items():
            TD[t] = [v[0] for v in l]

        def last5(t, dt):
            i = bisect.bisect_left(TD[t], dt)
            L = TL[t][max(0, i-5):i]
            if not L:
                return 0.0, 0.0, 0
            return (
                sum(v[1] for v in L)/len(L),
                sum(v[2] for v in L)/len(L),
                len(L)
            )

        S = []
        last = rows[-1]["dt"]
        cs = last-timedelta(days=days)
        while cs <= last:
            ce = cs+timedelta(days=14)
            test = [x for x in rows if cs <= x["dt"] < ce]
            m = fit([x for x in rows if x["dt"] < cs], cs) if test else None

            for x in (test if m else []):
                h, a = x["home_team"], x["away_team"]
                if h not in m["att"] or a not in m["att"]:
                    continue
                lh, la = rates(m, h, a, adj=False)
                hf, hc, hn = last5(h, x["dt"])
                af, ac, an = last5(a, x["dt"])
                prior = [
                    v for v in ML[frozenset((h, a))]
                    if v["dt"] < x["dt"]
                ][-5:]
                n = len(prior)
                gh = sum(
                    v["home_goals"] if v["home_team"] == h else v["away_goals"]
                    for v in prior
                )
                ga = sum(
                    v["away_goals"] if v["home_team"] == h else v["home_goals"]
                    for v in prior
                )
                S.append((
                    lh, la, hf, hc, hn, af, ac, an, n,
                    gh/n if n else 0.0,
                    ga/n if n else 0.0,
                    x["home_goals"], x["away_goals"]
                ))
            cs = ce

        SC_CACHE.clear()
        SC_CACHE[key] = S

    S = SC_CACHE[key]
    if not S:
        raise HTTPException(400, "No matches could be tested yet.")

    def combo(wf, whp):
        t1 = t2 = 0
        ll = 0.0
        for lh, la, hf, hc, hn, af, ac, an, n, hv, av, hg, ag in S:
            f = wf if hn >= 3 and an >= 3 else 0.0
            w = min(4*whp, whp*n)
            x = (
                (1-f-w)*lh +
                f*((hf+ac)/2 if f else lh) +
                w*(hv if n else lh)
            )
            y = (
                (1-f-w)*la +
                f*((af+hc)/2 if f else la) +
                w*(av if n else la)
            )
            px, py = pmf(x), pmf(y)
            tau = {
                (0, 0): 1-x*y*RHO,
                (0, 1): 1+x*RHO,
                (1, 0): 1+y*RHO,
                (1, 1): 1-RHO
            }
            tot = (
                sum(px)*sum(py) +
                sum(px[i]*py[j]*(v-1) for (i, j), v in tau.items())
            )
            top = heapq.nlargest(
                2,
                (
                    (px[i]*py[j]*tau.get((i, j), 1)/tot, i, j)
                    for i in range(8) for j in range(8)
                )
            )
            t1 += (top[0][1], top[0][2]) == (hg, ag)
            t2 += (hg, ag) in (
                (top[0][1], top[0][2]),
                (top[1][1], top[1][2])
            )
            p = (
                px[hg]*py[ag]*tau.get((hg, ag), 1)/tot
                if hg < 8 and ag < 8 else 1e-4
            )
            ll += math.log(max(p, 1e-9))

        N = len(S)
        return dict(
            wf=wf, whp=whp,
            top1=t1/N, top2=t2/N,
            logscore=ll/N
        )

    res = sorted(
        (
            combo(a, b)
            for a in (0, .1, .2, .3, .4)
            for b in (0, .025, .05, .075, .1)
        ),
        key=lambda d: -d["logscore"]
    )
    return dict(
        matches=len(S),
        results=res[:5],
        best=res[0],
        current=combo(SET["wf"], SET["whp"]),
        model_only=combo(0, 0),
        in_use=dict(SET)
    )


class Weights(BaseModel):
    wf: float
    whp: float


@app.post("/api/settings/weights")
def set_weights(w: Weights):
    if not (0 <= w.wf <= 0.5 and 0 <= w.whp <= 0.125):
        raise HTTPException(400, "Weights out of range.")
    c = db()
    for k, v in (("wf", w.wf), ("whp", w.whp)):
        c.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, v))
    c.commit()
    load_settings()
    return dict(SET)


@app.get("/")
def index():
    return FileResponse("static/index.html")
