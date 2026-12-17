"""The learning system. Four feedback loops:

1. Market model   — neural network + gradient-boosted trees (blend learned on validation data; see models.py),
                    retrained on full history + newest candles, with
                    recency weighting. A new model (challenger) only replaces the live one (champion)
                    if it does at least as well on the most recent, unseen data (walk-forward holdout).
2. Calibration    — every prediction is logged and graded once its horizon passes. An isotonic
                    calibrator maps raw model output -> real hit rate observed live.
3. Threshold      — the entry threshold is re-tuned from graded predictions to maximise net
                    expectancy after fees.
4. Trade meta-model — learns from the bot's own closed trades which setups actually made money
                    and vetoes / down-sizes the kinds of trades that keep losing.
"""
import os
import threading
import time

import joblib
import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score
from sqlalchemy import func, select

from . import config
from .db import ModelVersion, Prediction, Trade, get_settings, log, now, session, set_setting
from . import teachers
from .advisors import ALL_FEATURES, attach as attach_advisors
from .context import CONTEXT_FEATURES

FEATURE_SET = set(ALL_FEATURES)
from . import mtf
from .models import model_X
from .features import (FEATURES, add_realistic_labels, build_features, label_signature, round_trip_cost,
                       simulate_trades)
from .market_data import BENCH, load_candles
from .models import GBM, Ensemble, NeuralNet, best_blend_weight
from .reality import bad_ranges, feature_ranges

META_FEATURES = ["prob", "atr_pct", "vol_ratio", "rsi14", "btc_r24", "ema50_d", "r24", "vol_z"]


def coin_score(p, y, net, threshold):
    """How the model's own picks on one coin turned out (net after realistic costs)."""
    out = {"n": int(len(y))}
    try:
        out["auc"] = float(roc_auc_score(y, p)) if len(set(y)) > 1 else 0.5
    except ValueError:
        out["auc"] = 0.5
    sig = p >= threshold
    out["signals"] = int(sig.sum())
    out["signal_avg_net"] = float(net[sig].mean()) if sig.any() else None
    out["signal_win_rate"] = float((net[sig] > 0).mean()) if sig.any() else None
    return out


class Brain:
    def __init__(self):
        self.lock = threading.RLock()
        self.model = None
        self.version = None
        self.calibrator = None
        self.meta = None
        self.training = False
        self.last_train_ts = 0
        self.status = {}
        self.edge_ok = False  # does the champion show a real after-fee edge on unseen data?
        self.feature_ranges = None  # what "normal" looked like in the champion's training data

    @staticmethod
    def has_edge(metrics):
        h = (metrics or {}).get("holdout") or {}
        return h.get("auc", 0.5) >= 0.52 and h.get("best_avg_net", 0) > 0 and h.get("best_trades", 0) >= 30

    def _stage(self, text):
        self.status["train_stage"] = text

    # ---------- persistence ----------
    def load(self):
        with session() as s:
            mv = s.scalars(select(ModelVersion).where(ModelVersion.status == "champion")
                           .order_by(ModelVersion.id.desc())).first()
        if mv:
            try:
                with self.lock:
                    self.model = joblib.load(self.model_path(mv.path))
                    self.feature_ranges = (mv.metrics or {}).get("feature_ranges")
                    self.version = mv.id
                    self.edge_ok = self.has_edge(mv.metrics)
                    self.last_train_ts = mv.created_at
                log(f"Loaded champion model v{mv.id}")
            except Exception as e:
                log(f"Could not load model v{mv.id}: {e}", "warn")
        self.refit_calibrator()
        self.refit_meta()

    # ---------- dataset ----------
    def build_dataset(self, settings, symbols=None):
        """Features from the trading timeframe + realistic labels simulated on the hourly path."""
        tf = settings["timeframe"]
        tfs = 4 * 3600 if tf == "4h" else 3600
        btc = load_candles(BENCH, tf)
        since = (now() - settings["history_days"] * 86400) if settings.get("history_days") else 0
        frames = []
        for sym in symbols or settings["symbols"]:
            df = load_candles(sym, tf)
            if len(df) < 300:
                continue
            f = build_features(df, None if sym == BENCH else btc)
            f = mtf.attach(f, sym, tfs)  # the same market on 1m, 5m, 15m, 1h, 4h and 1d candles
            f = attach_advisors(f, sym, tfs, settings)  # what CPTB and PCBP were saying at each candle
            f = add_realistic_labels(f, load_candles(sym, "1h"), tfs, settings)
            for r in bad_ranges(sym):  # data you marked as wrong never becomes a lesson
                touch = (f["ts"] <= r.end) & (f["ts"] + tfs + settings["horizon_hours"] * 3600 >= r.start)
                f = f[~touch]
            f["symbol"] = sym
            f["source"] = "candle"
            frames.append(f[f["ts"] >= since] if since else f)
        if not frames:
            return pd.DataFrame()
        data = pd.concat(frames, ignore_index=True)
        del frames
        data = data.dropna(subset=FEATURES[:20])  # warm-up rows; the models handle remaining NaNs
        # model inputs as float32: half the memory for years of hourly rows x every candle size (the models
        # work in their own precision; these are ratios and z-scores, not prices)
        feat = [c for c in data.columns if c in FEATURE_SET and data[c].dtype == np.float64]
        data[feat] = data[feat].astype(np.float32)
        return data

    def prediction_gate(self, settings=None) -> dict:
        """Are the predictions good enough for trade data to start teaching? Checked before every training run
        and every refit of the losing-setups filter. Until it opens, the bot still trades (on paper) and keeps
        every trade; they all become lessons the moment it opens."""
        from .reality import confidence_report
        st = settings or get_settings()
        need_n, need_auc = int(st.get("trade_learning_min_graded", 300)), float(st.get("trade_learning_min_auc", 0.55))
        with session() as s:
            graded = s.scalar(select(func.count(Prediction.id)).where(
                Prediction.resolved.is_(True), Prediction.outcome.is_not(None), Prediction.abstain_reason.is_(None),
                Prediction.excluded.is_not(True))) or 0
            mv = s.get(ModelVersion, self.version) if self.version else None
            auc = ((mv.metrics or {}).get("holdout") or {}).get("auc") if mv else None
        conf = confidence_report(200)  # the trade signals (prob >= entry threshold), when there are 30+
        with session() as s:  # and every recent graded prediction, so a bot that rarely signals isn't stuck
            rec = s.execute(select(Prediction.prob, Prediction.outcome).where(
                Prediction.resolved.is_(True), Prediction.outcome.is_not(None), Prediction.abstain_reason.is_(None),
                Prediction.excluded.is_not(True), Prediction.prob.is_not(None))
                .order_by(Prediction.id.desc()).limit(need_n or 300)).all()
        if len(rec) >= 30:
            said, real = float(np.mean([r[0] for r in rec])), float(np.mean([r[1] for r in rec]))
            honest = abs(said - real) <= 0.10 and not (conf.get("n", 0) >= 30 and conf.get("overconfident"))
            conf_detail = (f"said {said * 100:.0f}% → {real * 100:.0f}% real on the last {len(rec)} predictions"
                           + (f"; signals {conf['stated'] * 100:.0f}% → {conf['actual'] * 100:.0f}%" if conf.get("n", 0) >= 30 else ""))
        else:
            honest, conf_detail = False, "needs 30+ graded predictions"
        checks = [
            {"name": "Graded predictions", "ok": graded >= need_n, "detail": f"{graded:,} of {need_n:,}",
             "value": graded, "need": need_n},
            {"name": "Skill on unseen data", "ok": auc is not None and auc >= need_auc,
             "detail": f"AUC {auc:.3f} (needs {need_auc:.2f})" if auc is not None else "no model yet",
             "value": auc, "need": need_auc, "floor": 0.5},
            {"name": "Honest confidence", "ok": honest, "detail": conf_detail},
        ]
        on = bool(st.get("trade_learning_gate", True))
        ok = (not on) or all(c["ok"] for c in checks)
        out = {"ok": ok, "enabled": on, "checks": checks, "at": now()}
        self.status["trade_gate"] = out
        return out

    def trade_samples(self, settings):
        """The bot's own closed trades (paper + live) as extra training examples: same features it saw when it
        bought, labelled by what really happened after Alpaca's fills and fees. Only once the predictions have
        proven good (prediction_gate)."""
        if not self.prediction_gate(settings)["ok"]:
            return pd.DataFrame()
        with session() as s:
            trades = s.scalars(select(Trade).where(Trade.excluded.is_not(True)).order_by(Trade.id)).all()
        rows = []
        for t in trades:
            f = t.features or {}
            if t.prob is None or t.pnl_pct is None or any(f.get(k) is None for k in FEATURES[:20]):
                continue
            rows.append({**{k: (np.nan if f.get(k) is None else f.get(k)) for k in ALL_FEATURES},
                         "ts": int(t.entry_ts), "symbol": t.symbol,
                         "fwd_ret": float(t.pnl_pct), "y": float(t.pnl_pct > settings["min_edge"]),
                         "source": f"trade_{t.mode}"})
        return pd.DataFrame(rows)

    # ---------- evaluation ----------
    @staticmethod
    def advisor_value(fit_part, hold, w):
        """Do CPTB's and PCBP's opinions actually help? The same quick model is trained twice on the same rows,
        with and without the advisor inputs, and both are scored on the same unseen (holdout) data."""
        both = pd.concat([fit_part, hold])
        out = {"holdout_rows": int(len(hold)),
               "rows_with_cptb": int((both["has_cptb"] > 0).sum()),
               "rows_with_pcbp": int((both["has_pcbp"] > 0).sum()),
               "rows_with_ctx": int((both["has_ctx"] > 0).sum()),
               "pcbp_rows_from_model": int((both.get("source_pcbp", pd.Series(dtype=str)) == "pcbp_model").sum()),
               "cptb_rows_from_model": int((both.get("source_cptb", pd.Series(dtype=str)) == "cptb_model").sum())}
        try:
            cov = ((hold["has_cptb"] > 0) | (hold["has_pcbp"] > 0) | (hold["has_ctx"] > 0)).to_numpy()
            train_cov = int(((fit_part["has_cptb"] > 0) | (fit_part["has_pcbp"] > 0) | (fit_part["has_ctx"] > 0)).sum())
            out["holdout_rows_with_advisors"] = int(cov.sum())
            if hold["y"].nunique() < 2 or train_cov < 100 or cov.sum() < 50:
                out["note"] = "not enough advisor history yet to measure; it grows every hour the bots run"
                return out
            plain = GBM().fit(fit_part[FEATURES], fit_part["y"], sample_weight=w)
            advised = GBM().fit(fit_part[ALL_FEATURES], fit_part["y"], sample_weight=w)
            pa, pb = plain.predict_proba(hold)[:, 1], advised.predict_proba(hold)[:, 1]
            out["_preds"] = (pa, pb)  # for the teachers' exam (not stored)
            y = hold["y"].to_numpy()
            out["auc_without"] = round(float(roc_auc_score(y, pa)), 4)
            out["auc_with"] = round(float(roc_auc_score(y, pb)), 4)
            if len(np.unique(y[cov])) > 1:
                out["covered_auc_without"] = round(float(roc_auc_score(y[cov], pa[cov])), 4)
                out["covered_auc_with"] = round(float(roc_auc_score(y[cov], pb[cov])), 4)
                out["helps"] = bool(out["covered_auc_with"] > out["covered_auc_without"] + 0.002)
            # the market context on its own: the same comparison on the rows that had a reading
            cc = (hold["has_ctx"] > 0).to_numpy()
            if cc.sum() >= 50 and int((fit_part["has_ctx"] > 0).sum()) >= 100 and len(np.unique(y[cc])) > 1:
                ctx = GBM().fit(fit_part[FEATURES + CONTEXT_FEATURES], fit_part["y"], sample_weight=w)
                pc = ctx.predict_proba(hold)[:, 1]
                out["context_auc_without"] = round(float(roc_auc_score(y[cc], pa[cc])), 4)
                out["context_auc_with"] = round(float(roc_auc_score(y[cc], pc[cc])), 4)
                out["context_helps"] = bool(out["context_auc_with"] > out["context_auc_without"] + 0.002)
        except Exception as e:  # measuring must never break training
            out["error"] = f"{type(e).__name__}: {e}"
        return out

    @staticmethod
    def evaluate(p, y, fwd, cost_actual, threshold):
        out = {"n": int(len(y))}
        try:
            out["auc"] = float(roc_auc_score(y, p))
        except ValueError:
            out["auc"] = 0.5
        out["logloss"] = float(log_loss(y, np.clip(p, 1e-4, 1 - 1e-4), labels=[0, 1]))
        out["brier"] = float(brier_score_loss(y, p))
        out["base_rate"] = float(np.mean(y))
        best = (-1e9, threshold, 0, 0.0)
        for t in np.arange(0.50, 0.86, 0.01):
            m = p >= t
            k = int(m.sum())
            if k < 30:
                continue
            net = fwd[m] - cost_actual
            score = float(net.mean() * np.sqrt(k))
            if score > best[0]:
                best = (score, float(round(t, 2)), k, float(net.mean()))
        m = p >= threshold
        net = fwd[m] - cost_actual
        out["trades_at_threshold"] = int(m.sum())
        out["avg_net_ret_at_threshold"] = float(net.mean()) if m.any() else 0.0
        out["win_rate_at_threshold"] = float((net > 0).mean()) if m.any() else 0.0
        out["score"] = float(net.mean() * np.sqrt(m.sum())) if m.sum() >= 10 else -1.0
        out["best_threshold"], out["best_trades"], out["best_avg_net"] = best[1], best[2], best[3]
        out["best_score"] = best[0] if best[0] > -1e9 else -1.0
        return out

    # ---------- training ----------
    def train(self, reason="scheduled"):
        if self.training:
            return {"ok": False, "msg": "Training already running"}
        self.training = True
        t0 = time.time()
        self.status["train_started"] = int(t0)
        self.status["train_reason"] = reason
        try:
            st = get_settings()
            self._stage("building dataset from price history")
            data = self.build_dataset(st)
            if data.empty or "y" not in data:
                msg = "No price history to train on yet — waiting for the Alpaca backfill to finish."
                log(msg, "warn")
                self.status["last_result"] = {"ok": False, "msg": msg, "ts": int(time.time())}
                return {"ok": False, "msg": msg}
            trades = self.trade_samples(st)
            # the teachers' real trades on their own Alpaca accounts (CPTB's), seen through this bot's features
            gate = self.status.get("trade_gate") or self.prediction_gate(st)
            teach, teach_info = (teachers.teacher_trade_samples(data, st, 4 * 3600 if st["timeframe"] == "4h" else 3600)
                                 if gate["ok"] else (pd.DataFrame(), {"waiting_for_predictions": True}))
            extra = [x for x in (trades, teach) if len(x)]
            if extra:
                data = pd.concat([data, *extra], ignore_index=True)
            labeled = data.dropna(subset=["y"]).sort_values("ts").reset_index(drop=True)
            del data, extra  # the labelled copy is all that's used from here; free the rest before fitting
            f32 = [c for c in labeled.columns if c in FEATURE_SET and labeled[c].dtype == np.float64]
            labeled[f32] = labeled[f32].astype(np.float32)  # trade rows came in as float64
            n_trade_rows = int((labeled["source"] != "candle").sum())
            if len(labeled) < 2000:
                msg = f"Not enough data to train ({len(labeled)} rows). Let it backfill first."
                log(msg, "warn")
                self.status["last_result"] = {"ok": False, "msg": msg, "ts": int(time.time())}
                return {"ok": False, "msg": msg}

            # Walk-forward split: last 15% of time is the unseen exam, with a purge gap = horizon
            ts_sorted = np.sort(labeled["ts"].unique())
            cut = ts_sorted[int(len(ts_sorted) * 0.85)]
            gap = st["horizon_hours"] * 3600
            # The advisors' history only covers the months the other bots have been running. If the usual split
            # put all of it in the exam, the model could never learn from it, so split inside that period:
            # its first half is learned from, the next 20% validates, the newest 30% is the unseen exam.
            adv_ts = np.sort(labeled.loc[(labeled["has_cptb"] > 0) | (labeled["has_pcbp"] > 0)
                                         | (labeled["has_ctx"] > 0), "ts"].unique())
            adv_vcut = None
            if len(adv_ts) >= 200:
                cut = max(cut, adv_ts[int(len(adv_ts) * 0.7)])
                adv_vcut = adv_ts[int(len(adv_ts) * 0.5)]
            train = labeled[labeled["ts"] < cut - gap]
            hold = labeled[(labeled["ts"] >= cut) & (labeled["source"] == "candle")]  # graded on market data only

            def weights(df):
                age_days = (df["ts"].max() - df["ts"]) / 86400
                w = 0.5 ** (age_days / st["recency_half_life_days"])
                # real trades carry real execution: paper counts 3x, live 6x a candle sample
                mult = df["source"].map({"trade_paper": 3.0, "trade_live": 6.0,
                                         "teacher_cptb_paper": 2.0, "teacher_cptb_live": 4.0,
                                         "teacher_pcbp_paper": 2.0, "teacher_pcbp_live": 4.0}).fillna(1.0)
                return (w * mult).to_numpy()

            model_type = st.get("model_type", "ensemble")
            # inner time split of the training part: the network early-stops on (and the blend weight is
            # chosen from) a validation slice it never trains on
            tr_ts = np.sort(train["ts"].unique())
            vcut = tr_ts[int(len(tr_ts) * 0.85)]
            if adv_vcut is not None:
                vcut = max(vcut, min(adv_vcut, tr_ts[-1]))
            fit_part, val_part = train[train["ts"] < vcut - gap], train[train["ts"] >= vcut]
            self.status["nn_curve"], self.status["nn_progress"] = [], None

            def on_epoch(row, max_epochs):
                self.status["nn_curve"].append(row)
                self.status["nn_progress"] = {"epoch": row["epoch"], "max": max_epochs}
                extra = f", val loss {row['val_loss']:.4f}, val AUC {row['val_auc']:.3f}" if "val_loss" in row else ""
                self._stage(f"neural network epoch {row['epoch']} — train loss {row['train_loss']:.4f}{extra}")

            components, blend_w, nn_curve, nn_epochs = {}, None, None, None
            # do CPTB's/PCBP's opinions help on unseen data? In "auto" mode a version that measurably does
            # better without them leaves them out (they keep being recorded and are re-tested every run)
            self._stage("measuring whether the advisors help")
            advisor_value = self.advisor_value(fit_part, hold, weights(fit_part))
            mode = st.get("advisor_mode", "auto")
            use_adv = mode == "always" or (mode == "auto" and advisor_value.get("helps", True))
            if mode == "off":
                use_adv = False
            feats = ALL_FEATURES if use_adv else FEATURES
            advisor_value.update(used=use_adv, mode=mode)
            Xf, yf, wf = fit_part[feats], fit_part["y"], weights(fit_part)
            if model_type in ("ensemble", "neural"):
                self._stage(f"training neural network on {len(fit_part):,} rows")
                nn = NeuralNet().fit(Xf, yf, wf, val_part[feats], val_part["y"], on_epoch=on_epoch)
                nn_curve, nn_epochs = nn.curve, nn.best_epoch
            if model_type in ("ensemble", "gbm"):
                self._stage(f"training gradient-boosted trees on {len(fit_part):,} rows")
                gbm = GBM().fit(Xf, yf, sample_weight=wf)
            if model_type == "ensemble":
                blend_w = best_blend_weight(val_part["y"].values, nn.predict_proba(val_part)[:, 1],
                                            gbm.predict_proba(val_part)[:, 1])
                challenger = Ensemble(nn, gbm, blend_w)
            else:
                challenger = nn if model_type == "neural" else gbm
            for name, mdl in (("neural", locals().get("nn")), ("gbm", locals().get("gbm")), ("blend", challenger)):
                if mdl is not None and not (name == "blend" and model_type != "ensemble"):
                    components[name] = round(float(roc_auc_score(hold["y"], mdl.predict_proba(hold)[:, 1])), 4) \
                        if hold["y"].nunique() > 1 else 0.5

            def make_final():
                """Refit the chosen architecture on ALL labeled data (network runs its best epoch count)."""
                X, y, w = labeled[feats], labeled["y"], weights(labeled)
                parts = {}
                if model_type in ("ensemble", "neural"):
                    self.status["nn_final"] = []
                    parts["nn"] = NeuralNet().fit(X, y, w, epochs=nn_epochs,
                                                  on_epoch=lambda r, m: (self.status["nn_final"].append(r),
                                                                         self._stage(f"final network epoch {r['epoch']}/{m}")))
                    parts["nn"].curve = nn_curve  # keep the validation learning curve for the dashboard
                    parts["nn"].best_epoch = nn_epochs
                if model_type in ("ensemble", "gbm"):
                    parts["gbm"] = GBM().fit(X, y, sample_weight=w)
                if model_type == "ensemble":
                    return Ensemble(parts["nn"], parts["gbm"], blend_w)
                return parts.get("nn") or parts["gbm"]

            cost_actual = 0.0  # fwd_ret is already the net result after fees, spread, stops and targets
            ph = challenger.predict_proba(hold)[:, 1]
            # the exam: master alone vs with the teachers vs each teacher alone, same unseen candles
            exam = None
            preds = advisor_value.pop("_preds", None)
            if preds is not None:
                try:
                    exam = teachers.exam(hold, preds[0], preds[1], ph)
                except Exception as e:  # noqa: BLE001  (grading must never break training)
                    exam = {"error": f"{type(e).__name__}: {e}"}
            cm = self.evaluate(ph, hold["y"].values, hold["fwd_ret"].values, cost_actual, st["entry_threshold"])
            per_symbol = {}  # each coin's own exam result (used by the coin picker)
            for sym in hold["symbol"].unique():
                m = (hold["symbol"] == sym).to_numpy()
                if m.sum() >= 50:
                    per_symbol[sym] = coin_score(ph[m], hold["y"].values[m], hold["fwd_ret"].values[m],
                                                 st["entry_threshold"])

            self._stage("testing on unseen recent data")
            # Fair comparison: the champion was trained on everything up to `trained_until`, so it can only
            # be graded on rows newer than that. With little new data we compare recorded out-of-sample scores.
            champ_metrics, compare_on, cm_meta = None, None, {}
            with self.lock:
                champ, champ_id = self.model, self.version
            if champ is not None:
                with session() as s:
                    cmv = s.get(ModelVersion, champ_id)
                    cm_meta = dict(cmv.metrics or {}) if cmv else {}
                    if cmv:
                        cm_meta["timeframe"], cm_meta["horizon"] = cmv.timeframe, cmv.horizon
                until = cm_meta.get("trained_until", 10**12)
                fresh = hold[hold["ts"] > until]
                if len(fresh) >= 300:
                    try:
                        pf = challenger.predict_proba(fresh)[:, 1]
                        pc = champ.predict_proba(model_X(champ, fresh))[:, 1]
                        args = (fresh["y"].values, fresh["fwd_ret"].values, cost_actual, st["entry_threshold"])
                        cm_fresh, champ_metrics = self.evaluate(pf, *args), self.evaluate(pc, *args)
                        compare_on = f"{len(fresh)} rows the champion never saw"
                    except Exception:
                        champ_metrics = None
                if champ_metrics is None and cm_meta.get("holdout"):
                    champ_metrics, cm_fresh = cm_meta["holdout"], cm
                    compare_on = "each model's own walk-forward holdout"

            def skill(m):
                return max(m["best_score"], m["score"]) + 5 * (m["auc"] - 0.5)

            sig = label_signature(st)
            config_changed = champ is not None and (
                cm_meta.get("timeframe", st["timeframe"]) != st["timeframe"]
                or cm_meta.get("horizon", st["horizon_bars"]) != st["horizon_bars"]
                # a model trained for a different definition of "win" (older grading, other costs/stops/horizon)
                # predicts a different target; its scores aren't comparable, so the retrained one takes over
                or cm_meta.get("label_sig") != sig
                # an explicit model-type switch forces the new type in; a champion from before model types existed
                # (trees-only, no "model_type" recorded) has to be beaten fairly instead of being thrown away
                or ("model_type" in cm_meta and cm_meta["model_type"] != model_type))
            if champ is None:
                promote, why = True, "no champion yet"
            elif config_changed:
                promote, why = True, ("what counts as a win changed (grading rules, horizon, costs, stops or model type) — "
                                      "old model predicts a different target; it stays available under Retired")
            elif champ_metrics is None:
                promote, why = True, "no comparable champion metrics"
            else:
                ch_s, cp_s = skill(cm_fresh), skill(champ_metrics)
                promote = ch_s >= cp_s - 0.05
                why = f"challenger {ch_s:.3f} vs champion {cp_s:.3f} on {compare_on}"

            metrics = {"holdout": cm, "champion_on_same_holdout": champ_metrics, "reason": reason,
                       "train_rows": int(len(train)), "holdout_rows": int(len(hold)),
                       "holdout_from": int(cut), "trained_until": int(labeled["ts"].max()),
                       "timeframe": st["timeframe"], "horizon": st["horizon_bars"],
                       "label_cost": round_trip_cost(st), "label_sig": sig, "horizon_hours": st["horizon_hours"],
                       "trade_samples": n_trade_rows, "candle_samples": int(len(labeled) - n_trade_rows),
                       "base_rate": float(hold["y"].mean()) if len(hold) else None,
                       "seconds": round(time.time() - t0, 1),
                       "model_type": model_type, "components_auc": components, "blend_w_nn": blend_w,
                       "nn_curve": nn_curve, "nn_best_epoch": nn_epochs, "per_symbol": per_symbol,
                       "advisor_value": advisor_value, "teacher_exam": exam, "teacher_trades": teach_info,
                       "trade_gate": gate,
                       "samples_by_source": {k: int(v) for k, v in labeled["source"].value_counts().items()}}

            path = str(config.MODEL_DIR / f"model_{now()}.joblib")
            if promote:
                self._stage("training final model on all data")
                # Final model learns from everything, including the exam period
                final = make_final()
                joblib.dump(final, path)
                metrics["feature_ranges"] = feature_ranges(labeled[labeled["source"] == "candle"])
            with session() as s:
                if promote:
                    for old in s.scalars(select(ModelVersion).where(ModelVersion.status == "champion")):
                        old.status = "retired"
                mv = ModelVersion(path=os.path.basename(path) if promote else "", timeframe=st["timeframe"],
                                  horizon=st["horizon_bars"], n_samples=int(len(labeled)), metrics=metrics,
                                  status="champion" if promote else "rejected", notes=why)
                s.add(mv)
                s.flush()
                vid = mv.id
            if promote:
                with self.lock:
                    self.model, self.version = final, vid
                    self.feature_ranges = metrics.get("feature_ranges")
                    self.edge_ok = self.has_edge(metrics)
                if not self.edge_ok:
                    log("New model shows no after-fee edge on unseen data — live trading is blocked "
                        "until a model proves itself (paper keeps trading to learn).", "warn")
                # Seed the threshold from the backtest until live track record takes over
                if st["auto_threshold"] and cm["best_trades"] >= 30 and self.calibrator is None:
                    set_setting("entry_threshold", float(np.clip(cm["best_threshold"], 0.55, 0.85)))
            self.last_train_ts = now()
            if st.get("auto_delete_retired"):
                try:
                    self.prune(int(st.get("keep_retired_models", 5)))
                except Exception as e:
                    log(f"Auto model cleanup failed: {e}", "warn")
            comp = ", ".join(f"{k} {v:.3f}" for k, v in components.items())
            log(f"Training ({reason}, {model_type}): v{vid} {'PROMOTED' if promote else 'rejected'} — {why}; "
                f"holdout AUC {cm['auc']:.3f} [{comp}]"
                f"{f', network stopped at epoch {nn_epochs}' if nn_epochs else ''}"
                f"{f', blend {blend_w:.0%} neural' if blend_w is not None else ''}; {cm['trades_at_threshold']} sim trades, "
                f"avg net {cm['avg_net_ret_at_threshold'] * 100:.2f}%")
            self.status["last_result"] = {"ok": True, "promoted": promote, "version": vid, "ts": int(time.time()),
                                          "seconds": round(time.time() - t0, 1), "msg": why}
            return {"ok": True, "promoted": promote, "version": vid, "metrics": metrics}
        except Exception as e:
            log(f"Training failed: {e!r}", "error")
            self.status["last_result"] = {"ok": False, "msg": f"failed: {e!r}", "ts": int(time.time())}
            return {"ok": False, "msg": str(e)}
        finally:
            self.training = False
            self._stage(None)

    # ---------- horizon check ----------
    def horizon_report(self, st, days=365):
        """For each candidate horizon, from the bot's own Alpaca price data (last `days`):
        typical move, how much of it fees+spread eat, and how often a trade at a random time would have
        made money under the realistic grading rules. Recommends the shortest horizon where costs are at most a
        quarter of a typical move."""
        # keyed to the current hour too, so new candles (or a finished download) always give a fresh answer
        key = (label_signature({**st, "horizon_hours": 0}), tuple(st["symbols"]), days, int(now() // 3600))
        hit = self.status.get("_horizon_cache")
        if hit and hit[0] == key and time.time() - hit[1] < 3600:
            return hit[2]
        tfh = 4 if st["timeframe"] == "4h" else 1
        cands = [4, 8, 12, 24, 48, 72, 120, 168] if tfh == 4 else [1, 2, 4, 6, 12, 24, 48, 72]
        since = now() - days * 86400
        btc = load_candles(BENCH, st["timeframe"])
        sets = []
        for sym in st["symbols"]:
            df = load_candles(sym, st["timeframe"])
            hourly = load_candles(sym, "1h")
            if len(df) < 300 or hourly.empty:
                continue
            f = build_features(df, None if sym == BENCH else btc)
            f = f[f["ts"] >= since]
            sets.append((f, hourly))
        rt = 2 * (st["fee_rate"] + st["slippage"])
        rows = []
        for H in cands:
            nets, moves = [], []
            for f, hourly in sets:
                dec = f["ts"].to_numpy() + tfh * 3600
                net, _, ok = simulate_trades(dec, f["atr"].to_numpy(), hourly, H, {**st, "horizon_hours": H})
                nets.append(net[ok])
                close = dict(zip(hourly["ts"].astype(int), hourly["close"]))
                for t0, c0 in zip(dec, f["close"].to_numpy()):
                    c1 = close.get(int(t0 + (H - 1) * 3600))
                    if c1:
                        moves.append(abs(c1 / c0 - 1))
            if not moves:
                continue
            allnet = np.concatenate(nets) if nets else np.array([])
            med = float(np.median(moves))
            rows.append({"hours": H, "median_move": med, "cost": rt, "cost_share": rt / med if med else None,
                         "random_win_rate": float((allnet > 0).mean()) if len(allnet) else None,
                         "random_avg_net": float(allnet.mean()) if len(allnet) else None,
                         "samples": int(len(allnet))})
        rec = next((r["hours"] for r in rows if r["cost_share"] is not None and r["cost_share"] <= 0.25
                    and r["hours"] >= 2 * tfh), rows[-1]["hours"] if rows else None)
        out = {"rows": rows, "recommended": rec, "days": days, "timeframe": st["timeframe"],
               "current": st["horizon_hours"], "coins": len(sets), "coins_total": len(st["symbols"])}
        if rows and len(sets) == len(st["symbols"]):  # never cache an empty or mid-download answer
            self.status["_horizon_cache"] = (key, time.time(), out)
        return out

    # ---------- model management ----------
    @staticmethod
    def model_path(stored: str | None):
        """Model files are found by NAME inside the current models folder, so moving the data folder
        (Windows -> Docker volume, another server) never breaks or orphans them."""
        if not stored:
            return None
        return str(config.MODEL_DIR / os.path.basename(stored.replace("\\", "/")))

    @staticmethod
    def _file_size(path):
        try:
            return os.path.getsize(path) if path else 0
        except OSError:
            return 0

    def delete_model(self, vid: int) -> int:
        """Delete a retired/rejected model version (file + record). Returns bytes freed."""
        with session() as s:
            mv = s.get(ModelVersion, vid)
            if mv is None:
                raise ValueError(f"No model v{vid}")
            if mv.status == "champion" or vid == self.version:
                raise ValueError("The live (champion) model can't be deleted — activate another one first")
            path = self.model_path(mv.path)
            freed = self._file_size(path)
            if path and os.path.exists(path):
                os.remove(path)
            s.delete(mv)
        log(f"Deleted model v{vid} ({freed / 1e6:.1f} MB freed)")
        return freed

    def prune(self, keep: int = 0) -> dict:
        """Delete all retired/rejected models except the newest `keep`, plus model files no record points to."""
        with session() as s:
            old = s.scalars(select(ModelVersion).where(ModelVersion.status.in_(["retired", "rejected"]))
                            .order_by(ModelVersion.id.desc())).all()
            doomed = [m.id for m in old[max(0, keep):] if m.id != self.version]
        freed, n = 0, 0
        for vid in doomed:
            freed += self.delete_model(vid)
            n += 1
        with session() as s:  # orphaned files (e.g. from an interrupted run)
            known = {os.path.basename(self.model_path(m.path)) for m in s.scalars(select(ModelVersion)) if m.path}
        orphans = 0
        for f in config.MODEL_DIR.glob("*.joblib"):
            if f.name not in known:
                freed += self._file_size(str(f))
                f.unlink(missing_ok=True)
                orphans += 1
        if n or orphans:
            log(f"Model cleanup: removed {n} old model(s) and {orphans} orphaned file(s), {freed / 1e6:.1f} MB freed")
        return {"deleted": n, "orphans": orphans, "freed_bytes": freed}

    def activate(self, vid: int):
        """Roll back / forward: make a stored model the live champion."""
        if self.training:
            raise ValueError("Wait for the current training run to finish")
        st = get_settings()
        with session() as s:
            mv = s.get(ModelVersion, vid)
            path = self.model_path(mv.path) if mv else None
            if mv is None or not path or not os.path.exists(path):
                raise ValueError(f"Model v{vid} has no saved file (rejected challengers aren't kept)")
            if mv.timeframe != st["timeframe"] or mv.horizon != st["horizon_bars"]:
                raise ValueError(f"v{vid} was trained for {mv.timeframe} candles / {mv.horizon}-bar horizon; current "
                                 f"settings are {st['timeframe']} / {st['horizon_bars']}. Change those first.")
            model = joblib.load(path)
            for old in s.scalars(select(ModelVersion).where(ModelVersion.status == "champion")):
                old.status = "retired"
            mv.status = "champion"
            metrics, created = mv.metrics, mv.created_at
        with self.lock:
            self.model, self.version = model, vid
            self.feature_ranges = (metrics or {}).get("feature_ranges")
            self.edge_ok = self.has_edge(metrics)
        self.last_train_ts = max(self.last_train_ts, created)
        log(f"Model v{vid} activated as the live model", "warn")

    # ---------- inference ----------
    def predict_detail(self, X: pd.DataFrame) -> dict | None:
        """Probability plus each model's own opinion (for the disagreement check)."""
        with self.lock:
            if self.model is None:
                return None
            raw = float(self.model.predict_proba(model_X(self.model, X))[:, 1][0])
            comps = None
            if isinstance(self.model, Ensemble):
                comps = {"neural": float(self.model.nn.predict_proba(X)[:, 1][0]),
                         "gbm": float(self.model.gbm.predict_proba(X)[:, 1][0])}
            cal = float(self.calibrator.predict(np.array([raw]))[0]) if self.calibrator is not None else raw
        return {"raw": raw, "prob": float(np.clip(cal, 0.001, 0.999)), "components": comps}

    def predict(self, X: pd.DataFrame):
        with self.lock:
            if self.model is None:
                return None, None
            raw = self.model.predict_proba(X)[:, 1]
            cal = self.calibrator.predict(raw) if self.calibrator is not None else raw
        return raw, np.clip(cal, 0.001, 0.999)

    # ---------- loop 2: calibration from live prediction track record ----------
    def refit_calibrator(self, min_n=60):
        with session() as s:
            rows = s.execute(select(Prediction.prob_raw, Prediction.outcome)
                             .where(Prediction.resolved.is_(True), Prediction.outcome.is_not(None),
                                    Prediction.excluded.is_not(True), Prediction.abstain_reason.is_(None))
                             .order_by(Prediction.id.desc()).limit(3000)).all()
        if len(rows) < min_n:
            return
        p = np.array([r[0] for r in rows])
        y = np.array([r[1] for r in rows])
        if y.min() == y.max():
            return
        iso = IsotonicRegression(out_of_bounds="clip", y_min=0.01, y_max=0.99)
        # Blend toward identity when data is thin so we don't overfit a few hundred points
        w = min(1.0, len(rows) / 600)
        iso.fit(p, y)

        class Blended:
            def __init__(self, iso, w):
                self.iso, self.w = iso, w

            def predict(self, x):
                return self.w * self.iso.predict(x) + (1 - self.w) * np.asarray(x)

        with self.lock:
            self.calibrator = Blended(iso, w)

    # ---------- loop 3: adapt entry threshold from graded predictions ----------
    def tune_threshold(self):
        st = get_settings()
        if not st["auto_threshold"]:
            return
        with session() as s:
            rows = s.execute(select(Prediction.prob, Prediction.net_return)
                             .where(Prediction.resolved.is_(True), Prediction.net_return.is_not(None),
                                    Prediction.excluded.is_not(True), Prediction.abstain_reason.is_(None),
                                    Prediction.created_at > now() - 90 * 86400)).all()
        if len(rows) < 150:
            return
        p = np.array([r[0] for r in rows])
        fwd = np.array([r[1] for r in rows])
        cost = 0.0  # net_return already includes fees, spread, stops and targets
        best_t, best_s = None, -1e9
        for t in np.arange(0.52, 0.86, 0.01):
            m = p >= t
            if m.sum() < 20:
                continue
            sc = (fwd[m] - cost).mean() * np.sqrt(m.sum())
            if sc > best_s:
                best_t, best_s = float(t), sc
        if best_t is None:
            return
        old = st["entry_threshold"]
        new = float(np.clip(0.7 * old + 0.3 * best_t, 0.52, 0.85))
        if best_s <= 0:  # nothing is profitable lately -> get pickier
            new = float(min(0.85, old + 0.01))
        if abs(new - old) >= 0.005:
            set_setting("entry_threshold", round(new, 3))
            log(f"Auto-threshold: {old:.3f} -> {new:.3f} (live best {best_t:.2f}, score {best_s:.3f})")

    # ---------- loop 4: learn from own trades ----------
    def refit_meta(self):
        st = get_settings()
        with session() as s:
            trades = s.scalars(select(Trade).where(Trade.excluded.is_not(True))
                               .order_by(Trade.id.desc()).limit(1000)).all()
        rows, modes = [], []
        for t in trades:
            if t.prob is None:
                continue
            f = dict(t.features or {})
            f["prob"] = t.prob
            # win = made money after the fees Alpaca actually charged (re-fit again when end-of-day fees post)
            rows.append({**{k: f.get(k, np.nan) for k in META_FEATURES}, "win": int(t.pnl > 0)})
            modes.append(t.mode)
        self.status["trades_by_mode"] = {m: modes.count(m) for m in set(modes)}
        if len(rows) < st["min_trades_for_meta"] or not self.prediction_gate(st)["ok"]:
            with self.lock:
                self.meta = None
            return
        df = pd.DataFrame(rows).fillna(0)
        if df["win"].nunique() < 2:
            # all wins or all losses: nothing to separate, but the record itself is the lesson
            rate = (df["win"].sum() + 1) / (len(df) + 2)  # smoothed win rate

            class Constant:
                def predict_proba(self, X):
                    return np.column_stack([np.full(len(X), 1 - rate), np.full(len(X), rate)])

            with self.lock:
                self.meta = Constant()
            self.status["meta_trades"] = len(df)
            self.status["meta_win_rate"] = float(df["win"].mean())
            return
        n = len(df)
        w = 0.5 ** (np.arange(n) / 200)  # newest trades matter most (list is newest-first)
        w = w * np.where(np.array(modes) == "live", 2.0, 1.0)  # real-money fills count double
        clf = LogisticRegression(C=0.5, max_iter=500).fit(df[META_FEATURES], df["win"], sample_weight=w)
        with self.lock:
            self.meta = clf
        self.status["meta_trades"] = n
        self.status["meta_win_rate"] = float(df["win"].mean())

    def meta_prob(self, feats: dict, prob: float):
        with self.lock:
            if self.meta is None:
                return None
            x = pd.DataFrame([{**{k: feats.get(k, 0.0) for k in META_FEATURES}, "prob": prob}]).fillna(0)
            return float(self.meta.predict_proba(x[META_FEATURES])[:, 1][0])


brain = Brain()
