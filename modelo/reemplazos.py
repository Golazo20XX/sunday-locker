"""
Reemplazos: a quién le llega el volumen de un jugador que no juega (lesión, bye no; solo bajas).

Para cada jugador de RB/WR/TE con volumen que puede faltar (Out, IR, Doubtful, Questionable, regreso
futuro), se calcula cuántas oportunidades extra por partido (targets y, si es RB, acarreos) recibe
cada compañero cuando él no está:
  1) Partidos de 2026 de su equipo SIN él: lo que cada compañero hizo sin él menos lo que hizo con él.
  2) Si hay pocos o ningún partido sin él: el siguiente en el depth chart de Sleeper en su mismo puesto
     (ej. WR2 → el WR que lo sigue) se lleva la mitad de su volumen y otro 35 % se reparte entre los
     compañeros según su uso. Con 1-2 partidos de muestra se mezclan las dos cosas.
El volumen extra se pasa a puntos con los pts por target / acarreo de la posición (tasas de uso).
Reemplaza al antiguo "volumen heredado" (que daba a todos el mismo % de aumento, así que un suplente
con poco uso casi no subía aunque fuera el reemplazo directo).
"""
import numpy as np
import pandas as pd

POS_V = ("RB", "WR", "TE")
MIN_OPP = 2.0      # oportunidades por partido mínimas para que su baja importe
K_PRIOR = 1.5      # partidos "ficticios" del depth chart al mezclar con lo observado
SIG = 0.5          # parte del volumen que va al siguiente del depth chart
RESTO = 0.35       # parte que se reparte entre los demás compañeros
CAP_TOTAL = 0.95   # lo repartido no supera este % del volumen del que falta


class Reemplazos:
    def __init__(self, df, pg26, slp, gsis_a_sl, tasas):
        self.idx = df.index
        self.tasas = tasas
        self.W = {}       # id que falta -> Series de pts extra por partido (índice = df.index)
        self.motivo = {}  # (id que falta, id que hereda) -> texto
        pg = pg26[pg26["pos"].isin(POS_V)]
        dc = {}
        for i in df.index:
            sp = slp.get(gsis_a_sl.get(i, ""), {}) or {}
            dc[i] = (sp.get("depth_chart_position"), sp.get("depth_chart_order"))
        sem_eq = pg26.groupby("nfl")["week"].apply(lambda s: set(int(x) for x in s)).to_dict()
        cand = df[df["pos"].isin(POS_V) & (df["opp_g"].fillna(0) >= MIN_OPP)
                  & ((df["prob"] < 1) | (df["regreso"] > 0))]
        for x, rx in cand.iterrows():
            tm, px = rx["nfl"], rx["pos"]
            comp = df[(df["nfl"] == tm) & df["pos"].isin(POS_V) & (df.index != x)]
            if not len(comp):
                continue
            gx = pg[(pg["id"] == x) & (pg["nfl"] == tm)]
            con_w = set(int(w) for w in gx["week"])
            sin_w = sem_eq.get(tm, set()) - con_w if len(con_w) else set()
            vol_x = float(rx["opp_g"])
            # --- 2) depth chart (prior)
            prior = pd.Series(0.0, index=comp.index)
            pos_dc, ord_dc = dc.get(x, (None, None))
            sig = None
            if pos_dc and ord_dc:
                mismos = [(dc[j][1], j) for j in comp.index
                          if dc[j][0] == pos_dc and dc[j][1] and dc[j][1] > ord_dc
                          and not (df.at[j, "prob"] == 0 or df.at[j, "regreso"] > 0)]
                if mismos:
                    sig = min(mismos)[1]
                    prior[sig] += SIG * vol_x
            grupo = comp[comp["pos"] == "RB"] if px == "RB" else comp[comp["pos"].isin(("WR", "TE"))]
            sh = grupo["opp_g"].fillna(0)
            parte = RESTO if sig is not None else SIG + RESTO
            if sh.sum() > 0:
                prior[grupo.index] += parte * vol_x * sh / sh.sum()
            # --- 1) observado: con y sin él
            obs = pd.Series(np.nan, index=comp.index)
            n_sin = pd.Series(0, index=comp.index)
            if sin_w:
                for j in comp.index:
                    gj = pg[(pg["id"] == j) & (pg["nfl"] == tm)]
                    if not len(gj):
                        continue
                    op = gj["tgt"] + (gj["carr"] if (px == "RB" and comp.at[j, "pos"] == "RB") else 0)
                    c = op[gj["week"].isin(con_w)]
                    s = op[gj["week"].isin(sin_w)]
                    if len(c) and len(s):
                        obs[j] = max(0.0, float(s.mean() - c.mean()))
                        n_sin[j] = len(s)
            gan = pd.Series(np.where(obs.notna(), (n_sin * obs.fillna(0) + K_PRIOR * prior) / (n_sin + K_PRIOR),
                                     prior), index=comp.index)
            tot = gan.sum()
            if tot > CAP_TOTAL * vol_x and tot > 0:
                gan *= CAP_TOTAL * vol_x / tot
            # a puntos: targets con la tasa de su posición; acarreos de RB con la tasa de acarreo
            pts = pd.Series(0.0, index=self.idx)
            for j, g in gan.items():
                if g <= 0.05:
                    continue
                a = tasas.get(comp.at[j, "pos"], {})
                if px == "RB" and comp.at[j, "pos"] == "RB":
                    rx_c, rx_t = float(rx.get("carr") or 0), float(rx.get("tgt") or 0)
                    fc = rx_c / (rx_c + rx_t) if rx_c + rx_t > 0 else 0.7
                    ppo = fc * a.get("c", 0.6) + (1 - fc) * a.get("t", 1.4)
                else:
                    ppo = a.get("t", 1.4)
                pts[j] = g * ppo
                fuente = (f"{int(n_sin[j])} partido(s) sin él" if obs.notna()[j] else "") + \
                         (" + " if obs.notna()[j] and j == sig else "") + ("siguiente en el depth chart" if j == sig else "")
                self.motivo[(x, j)] = (f"+{g:.1f} oportunidades por partido si falta {rx['nombre']}"
                                       + (f" ({fuente})" if fuente else ""))
            if pts.sum() > 0:
                self.W[x] = pts

    def extra(self, disp):
        """Pts extra por partido de cada jugador según quién falta esa semana (disp = prob de jugar)."""
        out = pd.Series(0.0, index=self.idx)
        for x, s in self.W.items():
            f = 1 - float(disp.get(x, 1))
            if f > 0:
                out = out.add(s * f, fill_value=0)
        return out

    def notas(self, disp):
        """{id que hereda: texto} para la semana (solo bajas con prob de jugar <= 50 %)."""
        out = {}
        for (x, j), t in self.motivo.items():
            if float(disp.get(x, 1)) <= 0.5:
                out[j] = (out[j] + " · " if j in out else "") + t
        return out
