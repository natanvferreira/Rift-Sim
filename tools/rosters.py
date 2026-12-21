# Gera data/rosters/<idDoTorneio>.json dos torneios já encerrados: a lineup de cada jogo (feed de estatísticas)
# e as fotos dos jogadores, para o popup de elenco ler 1 arquivo em vez de ~20 chamadas + 1,5 MB de fotos.
# Torneio encerrado não muda: só gera o que ainda não existe. Roda todo dia pelo GitHub Actions
# (.github/workflows/rosters.yml); à mão: python tools/rosters.py   (só biblioteca padrão)
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = (ROOT / "js" / "api.js").read_text(encoding="utf-8")
KEY = re.search(r'API_KEY = "([^"]+)"', SRC)[1]
LEAGUE_IDS = re.findall(r'"(\d+)"', re.search(r"const LEAGUES = \{(.*?)\};", SRC, re.S)[1])
FEED = "https://feed.lolesports.com/livestats/v1/window/"
DIR = ROOT / "data" / "rosters"


def get(url, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=30) as res:
        return res.read()


def api(path, **params):
    query = urllib.parse.urlencode({"hl": "pt-BR", **params})
    url = f"https://esports-api.lolesports.com/persisted/gw/{path}?{query}"
    return json.loads(get(url, {"x-api-key": KEY}))["data"]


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


today = datetime.now(timezone.utc).date().isoformat()  # o js/api.js usa a mesma regra, em UTC
photos = None
DIR.mkdir(parents=True, exist_ok=True)
made = 0
for league_id in LEAGUE_IDS:
    for t in api("getTournamentsForLeague", leagueId=league_id)["leagues"][0]["tournaments"]:
        file = DIR / f"{t['id']}.json"
        # antes de 2024 a API não guarda os jogos; torneio em andamento o site busca ao vivo
        if file.exists() or t["endDate"] >= today or t["startDate"] < "2024":
            continue
        try:
            events = api("getCompletedEvents", tournamentId=t["id"])["schedule"]["events"] or []
            games = [g["id"] for e in events for g in e.get("games") or []]
            with ThreadPoolExecutor(8) as pool:
                results = list(pool.map(lineups, games))
        except Exception as e:  # sem arquivo: tenta de novo na próxima rodada
            print(f"falhou: {t['slug']} ({e})")
            continue
        teams = {}
        for sides in results:
            for team_id, players in sides:
                teams.setdefault(team_id, []).append(players)
        if photos is None:  # lista de todos os times (~1,5 MB): só baixa se houver torneio novo
            photos = {p["id"]: p["image"] for tm in api("getTeams")["teams"] for p in tm["players"] if p.get("image")}
        ids = {p["esportsPlayerId"] for sides in teams.values() for game in sides for p in game}
        data = {"teams": teams, "photos": {i: photos[i] for i in sorted(ids) if i in photos}}
        file.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        made += 1
        print(f"{t['slug']}: {len(games)} jogos")
print(f"{made} torneios gerados")
