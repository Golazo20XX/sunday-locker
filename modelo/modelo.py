"""
Modelo propio de proyecciones fantasy (sin FantasyPros).
Fuentes automáticas: nflverse (estadísticas, jugada a jugada, calendario y líneas de Vegas),
Sleeper (estado de lesión, rosters de las ligas, semana actual) y ESPN (fecha estimada de regreso).
Salida: data/modelo_<liga>.json para la app + historial/ con las proyecciones guardadas cada semana.
"""
import io, json, os, re, sys, unicodedata
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import requests

# ---------------------------------------------------------------- CONFIGURACIÓN
TEMPORADA = 2026
ULT_SEM, PLAYOFF = 17, 15
LIGAS = {"Football Ecuatoriano": "1387905805835051008",
         "Football Is Life": "1387310811537506304"}

PTS = dict(pass_yd=0.04, pass_td=6, inter=-2, dos=2, rush_yd=0.1, rush_td=6,
           rec=0.5, rec_yd=0.1, rec_td=6, fum=-2,
           fg_corto=3, fg_40=4, fg_50=5, pat=1, fg_falla=-1, pat_falla=-1,
           sack=1, d_int=2, d_fr=2, d_td=6, safety=2)
PA_TABLA = [(0, 10), (1, 8), (7, 5), (14, 2), (21, 0), (28, -1), (35, -4)]

P = dict(
    K26=2.0,          # juegos de 'confianza' 2026 (más bajo = reacciona más rápido)
    K26_CAMBIO=0.7,   # ... cuando el rol cambió mucho
    CAMBIO_MIN=1.4, CAMBIO_MAX=2.0,
    USO=0.35,         # peso de los pts esperados por uso vs pts reales
    MIN_G25=3,
    FORMA=0.30,       # peso de la forma reciente (últimos FORMA_N partidos)
    FORMA_N=4,
    NOVATO_PRIOR_G=2, # juegos ficticios hacia el nivel de reemplazo si hay poca muestra
    DVP=0.5, DVP_REG=6,
    VEGAS=0.6,
    VOL_ABS=0.7, VOL_CAP=dict(WR=0.6, TE=0.4, RB=1.0), FADE_LO=4, FADE_HI=12,
    QB_FAC=dict(WR=0.92, TE=0.85, RB=0.86), QB_MIN_PASES=50,
    ENC=0.35, CAL_DST=0.8, CAL_K=0.92,
    TOP_CAL=dict(QB=12, RB=30, WR=42, TE=12),
    REEMPLAZO=dict(QB=13, RB=28, WR=43, TE=13, K=13, DST=13),  # nivel titular de la liga
)
POS = ["QB", "RB", "WR", "TE", "K", "DST"]

NV = "https://github.com/nflverse/nflverse-data/releases/download"
URL = dict(
    stats=NV + "/stats_player/stats_player_week_{y}.csv",
    pbp=NV + "/pbp/play_by_play_{y}.parquet",
    games="https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv",
    ids="https://raw.githubusercontent.com/dynastyprocess/data/master/files/db_playerids.csv",
    sl_state="https://api.sleeper.app/v1/state/nfl",
    sl_players="https://api.sleeper.app/v1/players/nfl",
    sl_rosters="https://api.sleeper.app/v1/league/{lg}/rosters",
    sl_users="https://api.sleeper.app/v1/league/{lg}/users",
    espn_inj="https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries",
)
PBP_COLS = ["season_type", "week", "play_type", "rusher_player_id", "receiver_player_id", "yardline_100",
            "rushing_yards", "receiving_yards", "rush_touchdown", "pass_touchdown", "complete_pass",
            "fumble_lost", "two_point_attempt"]
RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.environ.get("MODELO_LOCAL")  # carpeta con archivos de prueba (sin internet)


# ---------------------------------------------------------------- UTILIDADES
def norm(n):
    n = unicodedata.normalize("NFKD", str(n)).encode("ascii", "ignore").decode().lower()
    n = re.sub(r"[.'’]", "", n)
    n = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b", "", n)
    return re.sub(r"\s+", " ", n).strip()


def bajar(clave, fmt="csv", **kw):
    url = URL[clave].format(**kw)
    if LOCAL:
        nombre = clave + ("_" + "_".join(str(v) for v in kw.values()) if kw else "")
        ruta = os.path.join(LOCAL, nombre + "." + fmt)
        if not os.path.exists(ruta):
            return None
        if fmt == "json":
            return json.load(open(ruta, encoding="utf-8"))
        return pd.read_parquet(ruta, columns=PBP_COLS) if fmt == "parquet" else pd.read_csv(ruta, low_memory=False)
    try:
        r = requests.get(url, timeout=120, headers={"User-Agent": "fantasy-modelo"})
        r.raise_for_status()
    except Exception as e:
        print(f"AVISO: no pude bajar {url}: {e}")
        return None
    if fmt == "json":
        return r.json()
    if fmt == "parquet":
        return pd.read_parquet(io.BytesIO(r.content), columns=PBP_COLS)
    return pd.read_csv(io.BytesIO(r.content), low_memory=False)


def col(df, c):
    return df[c].fillna(0) if c in df.columns else 0


# ---------------------------------------------------------------- PUNTOS DE LA LIGA
def pts_jugador(s):
    p = (col(s, "passing_yards") * PTS["pass_yd"] + col(s, "passing_tds") * PTS["pass_td"]
         + col(s, "passing_interceptions") * PTS["inter"]
         + (col(s, "passing_2pt_conversions") + col(s, "rushing_2pt_conversions")
            + col(s, "receiving_2pt_conversions")) * PTS["dos"]
         + col(s, "rushing_yards") * PTS["rush_yd"] + col(s, "rushing_tds") * PTS["rush_td"]
         + col(s, "receptions") * PTS["rec"] + col(s, "receiving_yards") * PTS["rec_yd"]
         + col(s, "receiving_tds") * PTS["rec_td"]
         + (col(s, "sack_fumbles_lost") + col(s, "rushing_fumbles_lost")
            + col(s, "receiving_fumbles_lost")) * PTS["fum"]
         + col(s, "special_teams_tds") * 6)
    k = ((col(s, "fg_made_0_19") + col(s, "fg_made_20_29") + col(s, "fg_made_30_39")) * PTS["fg_corto"]
         + col(s, "fg_made_40_49") * PTS["fg_40"]
         + (col(s, "fg_made_50_59") + col(s, "fg_made_60_")) * PTS["fg_50"]
         + col(s, "pat_made") * PTS["pat"] + col(s, "fg_missed") * PTS["fg_falla"]
         + col(s, "pat_missed") * PTS["pat_falla"])
    return np.where(s["position"].eq("K"), k, p)


def pts_pa(pa):
    out = 0
    for desde, v in PA_TABLA:
        if pa >= desde:
            out = v
    return out


# ---------------------------------------------------------------- CARGA DE DATOS
def cargar_partidos(stats, pbp, games, y):
    """Una fila por jugador-partido (incluye una fila por DST) con puntos y uso."""
    s = stats[(stats["season_type"] == "REG")].copy()
    s["pts"] = pts_jugador(s)
    s = s.rename(columns={"player_id": "id", "player_display_name": "nombre",
                          "position": "pos", "team": "nfl", "opponent_team": "rival"})
    s["carr"] = col(s, "carries")
    s["tgt"] = col(s, "targets")
    s["pases"] = col(s, "attempts")
    s["rz_c"] = 0.0
    s["rz_t"] = 0.0
    if pbp is not None and len(pbp):
        b = pbp[(pbp["season_type"] == "REG") & (pbp["yardline_100"] <= 20)]
        rc = b.groupby(["rusher_player_id", "week"]).size().rename("rz_c")
        rt = b[b["play_type"] == "pass"].groupby(["receiver_player_id", "week"]).size().rename("rz_t")
        s = s.drop(columns=["rz_c", "rz_t"])
        s = s.merge(rc, left_on=["id", "week"], right_index=True, how="left")
        s = s.merge(rt, left_on=["id", "week"], right_index=True, how="left")
        s[["rz_c", "rz_t"]] = s[["rz_c", "rz_t"]].fillna(0)
    s = s[s["pos"].isin(["QB", "RB", "WR", "TE", "K"])]
    jug = s[["id", "nombre", "pos", "nfl", "rival", "week", "pts", "carr", "tgt", "rz_c", "rz_t", "pases"]]

    # DST: estadísticas defensivas sumadas por equipo + puntos permitidos del calendario
    d = stats[stats["season_type"] == "REG"].groupby(["team", "week"]).agg(
        sacks=("def_sacks", "sum"), ints=("def_interceptions", "sum"),
        fr=("fumble_recovery_opp", "sum"), tds=("def_tds", "sum"),
        st=("special_teams_tds", "sum"), sf=("def_safeties", "sum")).reset_index()
    g = games[(games["season"] == y) & (games["game_type"] == "REG") & games["home_score"].notna()]
    pa = pd.concat([
        g[["home_team", "week", "away_score", "away_team"]].set_axis(["team", "week", "pa", "rival"], axis=1),
        g[["away_team", "week", "home_score", "home_team"]].set_axis(["team", "week", "pa", "rival"], axis=1)])
    d = pa.merge(d, on=["team", "week"], how="left").fillna(0)
    d["pts"] = (d["sacks"] * PTS["sack"] + d["ints"] * PTS["d_int"] + d["fr"] * PTS["d_fr"]
                + (d["tds"] + d["st"]) * PTS["d_td"] + d["sf"] * PTS["safety"] + d["pa"].map(pts_pa))
    dst = pd.DataFrame({"id": d["team"] + " DST", "nombre": d["team"] + " DST", "pos": "DST",
                        "nfl": d["team"], "rival": d["rival"], "week": d["week"], "pts": d["pts"]})
    for c in ["carr", "tgt", "rz_c", "rz_t", "pases"]:
        dst[c] = 0.0
    return pd.concat([jug, dst], ignore_index=True)


def tasas_uso(pbp, pos_de):
    """Pts de la liga por carrera / target (fuera y dentro de zona roja), por posición."""
    res = {}
    if pbp is None or not len(pbp):
        return {p: dict(c=0.6, cz=1.3, t=1.4, tz=2.2) for p in ["RB", "WR", "TE"]}
    b = pbp[(pbp["season_type"] == "REG") & (pbp.get("two_point_attempt", 0) != 1)].copy()
    rz = b["yardline_100"] <= 20
    ru = b[b["play_type"] == "run"].copy()
    ru["p"] = ru["rushing_yards"].fillna(0) * PTS["rush_yd"] + ru["rush_touchdown"].fillna(0) * PTS["rush_td"] \
        + ru["fumble_lost"].fillna(0) * PTS["fum"]
    ru["pos"] = ru["rusher_player_id"].map(pos_de)
    pa = b[(b["play_type"] == "pass") & b["receiver_player_id"].notna()].copy()
    pa["p"] = pa["complete_pass"].fillna(0) * (PTS["rec"] + pa["receiving_yards"].fillna(0) * PTS["rec_yd"]) \
        + pa["pass_touchdown"].fillna(0) * PTS["rec_td"]
    pa["pos"] = pa["receiver_player_id"].map(pos_de)
    for p in ["RB", "WR", "TE"]:
        r1, r2 = ru[ru["pos"] == p], pa[pa["pos"] == p]
        res[p] = dict(c=r1.loc[~rz[r1.index], "p"].mean(), cz=r1.loc[rz[r1.index], "p"].mean(),
                      t=r2.loc[~rz[r2.index], "p"].mean(), tz=r2.loc[rz[r2.index], "p"].mean())
        res[p] = {k: (0 if pd.isna(v) else float(v)) for k, v in res[p].items()}
    return res


def calendario(games, y):
    g = games[(games["season"] == y) & (games["game_type"] == "REG")].copy()
    tz = ZoneInfo("America/New_York")
    g["inicio"] = [pd.Timestamp(f"{d} {(t if isinstance(t, str) else '13:00')}").tz_localize(tz).to_pydatetime()
                   for d, t in zip(g["gameday"], g["gametime"])]
    filas = []
    for _, r in g.iterrows():
        tot, spr = r.get("total_line"), r.get("spread_line")
        ih = ia = np.nan
        if pd.notna(tot) and pd.notna(spr):
