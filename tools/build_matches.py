"""Builds per-map stats for the series in docs/data.json that have an EDL "url".

- EDL: one request per series page, only to read its map IDs (deadlockMatchId).
- deadlock-api: match metadata, Steam names, hero and item assets.
Every download is cached in tools/cache, so running it again makes no new requests.

    python tools/build_matches.py

Writes docs/matches/<match_id>.json, docs/assets.json and adds "maps": [ids] to each series.
"""
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DOCS = os.path.join(ROOT, "docs")
CACHE = os.path.join(HERE, "cache")
API = "https://api.deadlock-api.com"
UA = "deadlock-esports-hub/0.1"


def fetch(url, name):
    """GET url once; later runs read tools/cache/<name>."""
    path = os.path.join(CACHE, name)
    if os.path.exists(path):
        return open(path, "rb").read()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 3:
                raise
            print("  rate limited, waiting 30 s")
            time.sleep(30)
    open(path, "wb").write(body)
    print("  fetched", url)
    time.sleep(1.0)
    return body


def demo_query(mid, name, sql):
    """Rows of a SQL query over a finished match's demo (deadlock-api, async job), cached; None on failure."""
    path = os.path.join(CACHE, "demo", "%d_%s.json" % (mid, name))
    if os.path.exists(path):
        return json.load(open(path, encoding="utf-8"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    hdr = {"User-Agent": UA, "Content-Type": "application/json"}
    body = json.dumps({"match_id": mid, "query": sql, "format": "ndjson"}).encode()
    try:
        job = json.loads(urllib.request.urlopen(urllib.request.Request(API + "/v1/matches/demo/query", data=body, headers=hdr, method="POST"), timeout=60).read())
        for _ in range(60):
            st = json.loads(urllib.request.urlopen(urllib.request.Request(API + "/v1/matches/demo/query/" + job["job_id"], headers=hdr), timeout=60).read())
            if st.get("status") not in ("queued", "running", "pending", "processing"):
                break
            time.sleep(4)
        if st.get("status") != "done":
            print("   demo query failed:", st.get("error") or st.get("status"))
            return None
        raw = urllib.request.urlopen(urllib.request.Request(st["result_url"], headers=hdr), timeout=120).read()
        if st["result_url"].endswith(".zst"):
            from compression import zstd  # Python 3.14+
            raw = zstd.decompress(raw)
    except urllib.error.URLError as e:
        print("   demo query failed:", e)
        return None
    rows = [json.loads(l) for l in raw.decode().splitlines() if l.strip()]
    json.dump(rows, open(path, "w", encoding="utf-8"))
    print("  demo query", name, mid, len(rows), "rows")
    return rows


# team_objective_id from the match metadata: the kind of objective and its lane.
def objective(oid):
    if 1 <= oid <= 4:
        return "G", oid          # guardian
    if 5 <= oid <= 8:
        return "W", oid - 4      # walker
    if oid == 9:
        return "P", 0            # patron
    if oid in (10, 11):
        return "S", oid - 9      # shrine
    if 12 <= oid <= 15:
        return "BG", oid - 11    # base guardian
    return None, 0


def rifts(mid):
    """[(game second, in-game team 0/1 that captured)] for each Rift capture, from the demo."""
    R = '"m_pGameRules__%s"'
    rows = demo_query(mid, "koth", "SELECT tick, " + R % "m_nKothScoringTeam" + " AS st, " + R % "m_nTotalPausedTicks" + " AS pz FROM CCitadelGameRulesProxy")
    if rows is None:
        return None
    out, prev = [], None
    for r in sorted(rows, key=lambda r: r["tick"]):
        st = r.get("st")
        if st in (2, 3) and prev not in (2, 3):
            out.append((round((r["tick"] - (r.get("pz") or 0)) / 64), st - 2))
        prev = st
    return out


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


def match_player(steam, roster, tag):
    """Roster alias for a Steam name such as 'C9 Zeno' or 'YFP Calc', else None."""
    n = norm(steam)
    t = norm(tag)
    if t and n.startswith(t) and len(n) > len(t):
        n = n[len(t):]
    for alias in roster:
        a = norm(alias)
        if a and (a == n or (len(n) >= 3 and (a.startswith(n) or n.startswith(a) or a.endswith(n)))):
            return alias
    return None


def main():
    data = json.load(open(os.path.join(DOCS, "data.json"), encoding="utf-8"))
    heroes = {h["id"]: h for h in json.loads(fetch(API + "/v1/assets/heroes", "assets/heroes.json"))}
    items = {i["id"]: i for i in json.loads(fetch(API + "/v1/assets/items", "assets/items.json"))}
    used_heroes, used_items = set(), set()
    os.makedirs(os.path.join(DOCS, "matches"), exist_ok=True)

    for t in data["tournaments"]:
        for s in t["series"]:
            if not s.get("url") or any(x.get("live") for x in s.get("maps") or []):
                continue  # live maps stream in the browser: nothing to build
            print(t["name"], "-", s["stage"], s["a"], "vs", s["b"])
            html = fetch(s["url"], "edl/" + s["url"].rsplit("/", 1)[1] + ".html").decode("utf-8", "replace")
            found = re.findall(r'status:"completed"[^}]{0,80}?deadlockMatchId:(\d+|null),oracleMatchId:(\d+|null)', html)
            ids = list(dict.fromkeys(int(a if a != "null" else b) for a, b in found if a != "null" or b != "null"))
            s["maps"] = []
            for mid in ids:
                try:
                    raw = json.loads(fetch("%s/v1/matches/%d/metadata" % (API, mid), "api/%d.json" % mid))
                except urllib.error.HTTPError as e:
                    print("   map", mid, "-> no stats on deadlock-api (HTTP %d)" % e.code)
                    s["maps"].append({"id": mid, "stats": False})
                    continue
                s["maps"].append({"id": mid, "stats": True})
                m = raw.get("match_info", raw)
                accs = ",".join(str(p["account_id"]) for p in m["players"])
                steam = {p["account_id"]: p.get("personaname") or "" for p in
                         json.loads(fetch(API + "/v1/players/steam?account_ids=" + accs, "api/steam_%d.json" % mid))}

                # Which in-game side (0/1) is series team a?
                score = {0: 0, 1: 0}
                for p in m["players"]:
                    ra = [x.split(":", 1)[1] for x in data["teams"].get(s["a"], {}).get("players", [])]
                    if match_player(steam.get(p["account_id"], ""), ra, data["teams"].get(s["a"], {}).get("tag", "")):
                        score[p["team"]] += 1
                side_a = 0 if score[0] >= score[1] else 1

                out = {"id": mid, "duration": m["duration_s"], "teams": []}
                for side, name in ((side_a, s["a"]), (1 - side_a, s["b"])):
                    info = data["teams"].get(name, {"players": [], "tag": ""})
                    roster = {x.split(":", 1)[1]: x.split(":", 1)[0] for x in info["players"]}
                    players = []
                    for p in [p for p in m["players"] if p["team"] == side]:
                        sname = steam.get(p["account_id"], "")
                        alias = match_player(sname, roster, info.get("tag", ""))
                        last = p["stats"][-1] if p.get("stats") else {}
                        build = []
                        for it in sorted(p.get("items", []), key=lambda x: x["game_time_s"]):
                            meta = items.get(it["item_id"])
                            if meta and meta.get("type") == "upgrade":
                                build.append([it["item_id"], it["game_time_s"], it.get("sold_time_s") or 0])
                                used_items.add(it["item_id"])
                        used_heroes.add(p["hero_id"])
                        players.append({
                            "name": alias or re.sub(r"^\s*%s\s+" % re.escape(info.get("tag", "")), "", sname, flags=re.I) or str(p["account_id"]),
                            "cc": roster.get(alias) if alias else None,
                            "hero": p["hero_id"], "k": p["kills"], "d": p["deaths"], "a": p["assists"],
                            "souls": p["net_worth"], "pdmg": last.get("player_damage", 0), "lh": p.get("last_hits", 0),
                            "level": p.get("level", 0), "build": build,
                            "nw": [[x["time_stamp_s"], x["net_worth"]] for x in p.get("stats", [])],
                        })
                    players.sort(key=lambda x: -x["souls"])
                    out["teams"].append({"name": name, "won": m["winning_team"] == side,
                                         "kills": sum(x["k"] for x in players), "souls": sum(x["souls"] for x in players),
                                         "players": players})

                # Soul lead of team a over time, from the players' stat snapshots.
                stamps = sorted({x[0] for tm in out["teams"] for pl in tm["players"] for x in pl["nw"]} | {0, m["duration_s"]})
                def souls_at(tm, ts):
                    total = 0
                    for pl in tm["players"]:
                        pts = [x for x in pl["nw"] if x[0] <= ts]
                        total += pts[-1][1] if pts else 0
                    return total
                lead = [[ts, souls_at(out["teams"][0], ts) - souls_at(out["teams"][1], ts)] for ts in stamps[:-1]]
                lead.append([m["duration_s"], out["teams"][0]["souls"] - out["teams"][1]["souls"]])
                out["lead"] = lead
                for tm in out["teams"]:
                    for pl in tm["players"]:
                        del pl["nw"]
                # Chart markers. Kills: [second, index of the team that got it, victim hero].
                # Objectives: [second, index of the team that took it, kind, lane].
                idx = lambda team: 0 if team == side_a else 1
                out["kills"] = sorted([d["game_time_s"], idx(1 - p["team"]), p["hero_id"]]
                                      for p in m["players"] for d in p.get("death_details") or [])
                objs = []
                for o in m.get("objectives") or []:
                    kind, lane = objective(o["team_objective_id"])
                    if kind and o.get("destroyed_time_s"):
                        objs.append([o["destroyed_time_s"], idx(1 - o["team"]), kind, lane])
                for b in m.get("mid_boss") or []:
                    objs.append([b["destroyed_time_s"], idx(b["team_claimed"]), "MB", 0])
                for t_s, team in rifts(mid) or []:
                    objs.append([t_s, idx(team), "R", 0])
                out["objs"] = sorted(objs)
                json.dump(out, open(os.path.join(DOCS, "matches", "%d.json" % mid), "w", encoding="utf-8"), separators=(",", ":"))
                print("   map", mid, "->", " vs ".join("%s %d" % (x["name"], x["kills"]) for x in out["teams"]),
                      "| unmatched:", [pl["name"] for tm in out["teams"] for pl in tm["players"] if not pl["cc"]])

    # Every playable hero and every shop item, not only the ones finished maps used: live maps
    # can show any of them.
    used_heroes |= {h for h, x in heroes.items() if x.get("player_selectable") and not x.get("disabled")}
    used_items |= {i for i, x in items.items() if x.get("type") == "upgrade" and x.get("shopable")}
    assets = {
        "heroes": {str(h): {"name": heroes[h]["name"], "img": heroes[h]["images"].get("icon_image_small_webp") or heroes[h]["images"].get("icon_image_small")}
                   for h in sorted(used_heroes) if h in heroes},
        "items": {str(i): {"name": items[i]["name"], "img": items[i].get("shop_image_webp") or items[i].get("image_webp"),
                           "slot": items[i].get("item_slot_type"), "tier": items[i].get("item_tier")}
                  for i in sorted(used_items) if i in items},
    }
    json.dump(assets, open(os.path.join(DOCS, "assets.json"), "w", encoding="utf-8"), separators=(",", ":"))
    json.dump(data, open(os.path.join(DOCS, "data.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("heroes", len(assets["heroes"]), "items", len(assets["items"]))


if __name__ == "__main__":
    main()
