# Gera data/rosters/<idDoTorneio>.json dos torneios já encerrados, para o popup de elenco ler 1 arquivo:
# - a lineup de cada jogo, do feed de estatísticas do lolesports (quem jogou e quantos jogos);
# - os coaches, do Leaguepedia (lol.fandom.com, CC BY-SA 3.0).
# E baixa para img/players/<idDoJogador>.webp a foto de cada jogador desses arquivos, do lolesports (o Leaguepedia
# bloqueia download das fotos). Torneio encerrado não muda: só gera o que ainda não existe. As fotos, sim: a cada
# rodada baixa de novo a que mudou no lolesports. Roda todo dia pelo GitHub Actions (.github/workflows/rosters.yml).
# Uso: python tools/rosters.py            (precisa do Pillow)
#      python tools/rosters.py <slug>...  refaz esses torneios, ex. cblol_split_1_2026
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SRC = (ROOT / "js" / "api.js").read_text(encoding="utf-8")
KEY = re.search(r'API_KEY = "([^"]+)"', SRC)[1]
LEAGUE_IDS = re.findall(r'"(\d+)"', re.search(r"const LEAGUES = \{(.*?)\};", SRC, re.S)[1])
FEED = "https://feed.lolesports.com/livestats/v1/window/"
WIKI = "https://lol.fandom.com/api.php?"
UA = {"User-Agent": "RiftSim/1.0 (+https://github.com/natanvferreira/Rift-Sim)"}
DIR = ROOT / "data" / "rosters"
PHOTOS = ROOT / "img" / "players"
PHOTOS_DB = ROOT / "data" / "photos.json"  # idDoJogador -> URL da foto baixada (o lolesports troca a URL quando troca a foto)
PHOTO_WIDTH = 144  # no popup a foto tem 72px; o dobro para telas de alta densidade


def get(url, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=30) as res:
        return res.read()


def api(path, **params):
    query = urllib.parse.urlencode({"hl": "pt-BR", **params})
    url = f"https://esports-api.lolesports.com/persisted/gw/{path}?{query}"
    return json.loads(get(url, {"x-api-key": KEY}))["data"]


def wiki(**params):
    for _ in range(5):
        time.sleep(1)  # a wiki é compartilhada: uma consulta por segundo
        data = json.loads(get(WIKI + urllib.parse.urlencode({"format": "json", **params}), UA))
        if "error" not in data:
            return data
        if data["error"].get("code") != "ratelimited":
            raise RuntimeError(data["error"].get("info"))
        time.sleep(30)
    raise RuntimeError("Leaguepedia: limite de consultas")


def cargo(tables, fields, where, join_on=None):
    rows = []
    while True:
        params = dict(action="cargoquery", tables=tables, fields=fields, where=where, limit=500, offset=len(rows))
        page = [r["title"] for r in wiki(**params, **({"join_on": join_on} if join_on else {}))["cargoquery"]]
        rows += page
        if len(page) < 500:
            return rows


def quoted(values):
    return ",".join('"' + v.replace('"', "") + '"' for v in values)


def chunks(values, n=40):
    values = sorted(values)
    return [values[i : i + n] for i in range(0, len(values), n)]


# [(idDoTime, os 5 jogadores dele)] de um jogo; erro de rede sobe e o torneio fica para a próxima rodada
def lineups(game_id):
    try:
        body = get(FEED + game_id)
    except urllib.error.HTTPError as e:
        if e.code in (204, 404):
            return []  # jogo que não aconteceu (md5 fechada em 3-0)
        raise
    if not body.strip():
        return []  # jogo sem estatísticas
    m = json.loads(body)["gameMetadata"]
    keep = ("esportsPlayerId", "summonerName", "role")
    return [
        (side["esportsTeamId"], [{k: p[k] for k in keep} for p in side["participantMetadata"]])
        for side in (m["blueTeamMetadata"], m["redTeamMetadata"])
    ]


# idDoTime -> {idDoJogador: nick sem a tag do time}: "LOUD Kaze" -> "Kaze"; no MSI 2024 vem grudada, "T1Faker" -> "Faker".
# A tag é o código (das partidas) que começa o nick dos 5 jogadores; o mesmo corte do tallyRoster no js/engine.js
def nicks(teams, codes):
    out = {}
    for team_id, games in teams.items():
        for side in games:
            names = [p["summonerName"] for p in side]
            tag = max((c for c in codes if all(n.startswith(c) and n[len(c):].strip() for n in names)), key=len, default="")
            for p in side:
                out.setdefault(team_id, {})[p["esportsPlayerId"]] = p["summonerName"].removeprefix(tag).strip()
    return out


# coaches: as páginas da wiki no período do torneio onde estão os nicks; o time na wiki é o da maioria dos
# jogadores (o mesmo nick pode existir em outra liga). Sai idDoTime -> [{ name, role }]
def leaguepedia(tour, teams, codes):
    by_team = nicks(teams, codes)
    period = f'T.DateStart <= "{tour["endDate"]}" AND T.Date >= "{tour["startDate"]}"'
    rows = []
    for names in chunks({n for ps in by_team.values() for n in ps.values()}):
        rows += cargo(
            "TournamentPlayers=TP,Tournaments=T,PlayerRedirects=PR",
            "PR.AllName=Name,TP.Team=Team,TP.OverviewPage=Page",
            f"{period} AND PR.AllName IN ({quoted(names)})",
            "TP.OverviewPage=T.OverviewPage,TP.Link=PR.OverviewPage",
        )
    found = {}  # idDoTime -> (time na wiki, páginas)
    for team_id, players in by_team.items():
        wanted = {n.lower() for n in players.values()}
        mine = [r for r in rows if r["Name"].lower() in wanted]
        if mine:
            lp_team = Counter(r["Team"] for r in mine).most_common(1)[0][0]
            found[team_id] = (lp_team, {r["Page"] for r in mine if r["Team"] == lp_team})
    staff = []
    for chunk in chunks({p for _, ps in found.values() for p in ps}):
        staff += cargo(
            "TournamentPlayers",
            "Team,Link,Player,Role,OverviewPage=Page",
            f'OverviewPage IN ({quoted(chunk)}) AND Team IN ({quoted({v[0] for v in found.values()})}) AND Role LIKE "%Coach%"',
        )
    coaches = {}
    for team_id, (lp_team, pages) in found.items():
        seen = {}
        for r in staff:
            if r["Team"] == lp_team and r["Page"] in pages:
                # a wiki desambigua nomes iguais: "Tom (Im Jae-hyeon)" -> "Tom"
                seen.setdefault(r["Link"], {"name": re.sub(r" \(.*\)$", "", r["Player"]), "role": r["Role"]})
        if seen:
            coaches[team_id] = list(seen.values())
    return coaches


# foto de quem aparece em algum elenco: baixa as novas e as que mudaram no lolesports; quem saiu de todos os
# times some do getTeams e fica com a última foto baixada
def sync_photos():
    wanted = {p["esportsPlayerId"] for f in DIR.glob("*.json") for games in json.loads(f.read_text(encoding="utf-8"))["teams"].values() for side in games for p in side}
    db = json.loads(PHOTOS_DB.read_text(encoding="utf-8")) if PHOTOS_DB.exists() else {}
    urls = {p["id"]: p["image"] for t in api("getTeams")["teams"] for p in t["players"] if p.get("image") and p["id"] in wanted}
    PHOTOS.mkdir(parents=True, exist_ok=True)
    changed = 0
    for pid, url in urls.items():
        file = PHOTOS / f"{pid}.webp"
        if db.get(pid) == url and file.exists():
            continue
        try:
            im = Image.open(io.BytesIO(get(re.sub(r"^http:", "https:", url))))
            im.thumbnail((PHOTO_WIDTH, PHOTO_WIDTH * 2))
            im.save(file, "WEBP", quality=80)
            db[pid] = url
            changed += 1
        except Exception as e:  # uma foto quebrada não impede as outras
            print(f"foto falhou: {url} ({e})")
    PHOTOS_DB.write_text(json.dumps(db, indent=0, sort_keys=True), encoding="utf-8")
    print(f"{len(db)} fotos, {changed} baixadas agora")


today = datetime.now(timezone.utc).date().isoformat()  # o js/api.js usa a mesma regra, em UTC
redo = set(sys.argv[1:])
DIR.mkdir(parents=True, exist_ok=True)
made = 0
for league_id in LEAGUE_IDS:
    for t in api("getTournamentsForLeague", leagueId=league_id)["leagues"][0]["tournaments"]:
        file = DIR / f"{t['id']}.json"
        # antes de 2024 a API não guarda os jogos; torneio em andamento o site busca ao vivo
        if (file.exists() and t["slug"] not in redo) or t["endDate"] >= today or t["startDate"] < "2024":
            continue
        if redo and t["slug"] not in redo:
            continue
        try:
            events = api("getCompletedEvents", tournamentId=t["id"])["schedule"]["events"] or []
            games = [g["id"] for e in events for g in e.get("games") or []]
            with ThreadPoolExecutor(8) as pool:
                results = list(pool.map(lineups, games))
            teams = {}
            for sides in results:
                for team_id, players in sides:
                    teams.setdefault(team_id, []).append(players)
            coaches = leaguepedia(t, teams, {tm["code"] for e in events for tm in e["match"]["teams"]})
        except Exception as e:  # sem arquivo: tenta de novo na próxima rodada
            print(f"falhou: {t['slug']} ({e})")
            continue
        data = {"teams": teams, "coaches": coaches}
        file.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        made += 1
        print(f"{t['slug']}: {len(games)} jogos, {sum(map(len, coaches.values()))} coaches")
print(f"{made} torneios gerados")
sync_photos()
